#!/usr/bin/env python3
"""
Local Push TikTok Sync (Manual CSV + Controlled Playwright + Git push):
  - `--manual-csv` (or `--sync-local`): scan CSVs in inbox_stats/tiktok/, update last_updated.json,
    and git commit/pull --rebase --autostash/push WITHOUT opening Playwright.
  - `--login --channel <slug>`: open browser to scan QR once and save profile to tokens/tiktok_profile_<slug>/.
  - Default (no flags):
      * Detects any newly dropped CSVs in inbox_stats/tiktok/ first.
      * Runs Playwright with 3-8s jitter delays, 60-120s cooldown between channels,
        exponential backoff on HTTP 429, and stops a channel for the rest of the day if blocked.
      * Updates inbox_stats/tiktok/last_updated.json and pushes to private GitHub repo.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import BASE_DIR, ChannelConfig, load_channels, load_settings
from src.tiktok_auto_export import (
    export_channel_tiktok_csv,
    get_profile_dir,
    login_tiktok_channel,
)
from src.tiktok_csv_parser import find_latest_tiktok_csv

logger = logging.getLogger(__name__)

TIKTOK_INBOX_DIR = BASE_DIR / "inbox_stats" / "tiktok"
LAST_UPDATED_PATH = TIKTOK_INBOX_DIR / "last_updated.json"
RATE_LIMIT_STATE_PATH = BASE_DIR / "data" / "tiktok_rate_limit_state.json"
DEFAULT_COMMIT_MSG = "chore: update tiktok insights"

INTER_CHANNEL_MIN_SEC = 60.0
INTER_CHANNEL_MAX_SEC = 120.0


def _now_dt(tz_name: str) -> datetime:
    try:
        return datetime.now(ZoneInfo(tz_name))
    except Exception:  # noqa: BLE001
        return datetime.now()


def _now_str(tz_name: str) -> str:
    return _now_dt(tz_name).strftime("%Y-%m-%d %H:%M")


def _today_str(tz_name: str) -> str:
    return _now_dt(tz_name).strftime("%Y-%m-%d")


def _file_mtime_str(path: Path, tz_name: str) -> str:
    try:
        dt = datetime.fromtimestamp(path.stat().st_mtime, tz=ZoneInfo(tz_name))
    except Exception:  # noqa: BLE001
        dt = datetime.fromtimestamp(path.stat().st_mtime)
    return dt.strftime("%Y-%m-%d %H:%M")


def load_last_updated_metadata(path: Path | None = None) -> dict[str, str]:
    """Read inbox_stats/tiktok/last_updated.json safely."""
    target = path or LAST_UPDATED_PATH
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if v}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Không đọc được %s (%s), sẽ tạo mới.", target, exc)
    return {}


def save_last_updated_metadata(updates: dict[str, str], path: Path | None = None) -> dict[str, str]:
    """Merge channel timestamps into inbox_stats/tiktok/last_updated.json and write to disk."""
    target = path or LAST_UPDATED_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    current = load_last_updated_metadata(target)
    current.update(updates)
    target.write_text(
        json.dumps(current, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return current


def _load_rate_limit_state(state_path: Path | None = None) -> dict[str, dict[str, str]]:
    path = state_path or RATE_LIMIT_STATE_PATH
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {}


def is_channel_rate_limited_today(
    channel_slug: str,
    today_str: str,
    state_path: Path | None = None,
) -> dict[str, str] | None:
    """Return block record if this channel was already rate-limited today; otherwise None."""
    state = _load_rate_limit_state(state_path)
    rec = state.get(channel_slug)
    if isinstance(rec, dict) and rec.get("date") == today_str:
        return rec
    return None


def mark_channel_rate_limited_today(
    channel_slug: str,
    today_str: str,
    reason: str,
    tz_name: str = "Asia/Ho_Chi_Minh",
    state_path: Path | None = None,
) -> None:
    """Persist daily block so the channel stops retrying for the rest of today."""
    path = state_path or RATE_LIMIT_STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    state = _load_rate_limit_state(path)
    state[channel_slug] = {
        "date": today_str,
        "blocked_at": _now_str(tz_name),
        "reason": reason,
    }
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def git_sync_tiktok_inbox(
    inbox_dir: Path | None = None,
    commit_message: str = DEFAULT_COMMIT_MSG,
) -> dict[str, Any]:
    """
    Stage inbox_stats/tiktok/, commit if there are changes, pull --rebase --autostash, and push.
    Never raises — logs clearly on missing repo, no changes, or network/push errors.
    """
    target_inbox = (inbox_dir or TIKTOK_INBOX_DIR).resolve()

    top = _run_git(["rev-parse", "--show-toplevel"], cwd=BASE_DIR)
    if top.returncode != 0 or not top.stdout.strip():
        msg = "Thư mục hiện tại chưa được khởi tạo Git repo — bỏ qua git add/commit/push."
        logger.warning("[Git Sync] %s", msg)
        return {"status": "skipped", "reason": msg}

    repo_root = Path(top.stdout.strip()).resolve()
    try:
        rel_inbox = target_inbox.relative_to(repo_root).as_posix()
    except ValueError:
        rel_inbox = str(target_inbox)

    add_res = _run_git(["add", rel_inbox], cwd=repo_root)
    if add_res.returncode != 0:
        msg = f"git add thất bại: {add_res.stderr.strip() or add_res.stdout.strip()}"
        logger.error("[Git Sync] %s", msg)
        return {"status": "error", "reason": msg}

    diff_res = _run_git(["diff", "--cached", "--quiet", "--", rel_inbox], cwd=repo_root)
    if diff_res.returncode == 0:
        msg = f"Không có thay đổi mới trong {rel_inbox}, bỏ qua commit & push."
        logger.info("[Git Sync] %s", msg)
        return {"status": "no_changes", "reason": msg}

    commit_res = _run_git(["commit", "-m", commit_message], cwd=repo_root)
    if commit_res.returncode != 0:
        msg = f"git commit thất bại: {commit_res.stderr.strip() or commit_res.stdout.strip()}"
        logger.error("[Git Sync] %s", msg)
        return {"status": "error", "reason": msg}

    pull_res = _run_git(["pull", "--rebase", "--autostash"], cwd=repo_root)
    if pull_res.returncode != 0:
        _run_git(["rebase", "--abort"], cwd=repo_root)
        msg = f"git pull --rebase --autostash thất bại: {pull_res.stderr.strip() or pull_res.stdout.strip()}"
        logger.error("[Git Sync] %s", msg)
        return {"status": "pull_error", "reason": msg}

    push_res = _run_git(["push"], cwd=repo_root)
    if push_res.returncode != 0:
        msg = f"git push thất bại (kiểm tra mạng/remote/quyền push): {push_res.stderr.strip() or push_res.stdout.strip()}"
        logger.error("[Git Sync] %s", msg)
        return {"status": "push_error", "reason": msg}

    logger.info("[Git Sync] Đã pull --rebase, commit & push thành công %s lên GitHub!", rel_inbox)
    return {"status": "pushed", "path": rel_inbox}


def sync_manual_csvs(
    channels: list[ChannelConfig] | None = None,
    push_git: bool = True,
    metadata_path: Path | None = None,
) -> dict[str, Any]:
    """
    Scan inbox_stats/tiktok/ for manually downloaded CSVs, update last_updated.json,
    and git commit/push WITHOUT opening Playwright.
    """
    settings = load_settings()
    targets = channels if channels is not None else [c for c in load_channels() if c.enabled]
    existing_meta = load_last_updated_metadata(metadata_path)
    updated_timestamps: dict[str, str] = {}

    for ch in targets:
        latest_csv = find_latest_tiktok_csv(ch)
        if latest_csv is None:
            logger.info("[Manual CSV] '%s' (%s): chưa có file CSV nào.", ch.name, ch.slug)
            continue
        mtime_str = _file_mtime_str(latest_csv, settings.timezone)
        if existing_meta.get(ch.slug) != mtime_str:
            updated_timestamps[ch.slug] = mtime_str
            logger.info(
                "[Manual CSV] Phát hiện CSV mới cho '%s' (%s): %s (%s)",
                ch.name,
                ch.slug,
                latest_csv.name,
                mtime_str,
            )
        else:
            logger.info(
                "[Manual CSV] '%s' (%s): CSV không đổi (%s — %s).",
                ch.name,
                ch.slug,
                latest_csv.name,
                mtime_str,
            )

    if updated_timestamps:
        save_last_updated_metadata(updated_timestamps, path=metadata_path)

    git_res: dict[str, Any] = {"status": "skipped", "reason": "--no-push"}
    if push_git:
        git_res = git_sync_tiktok_inbox()

    return {"updated": updated_timestamps, "git": git_res}


def sync_all_channels(
    channels: list[ChannelConfig] | None = None,
    headless: bool = True,
    push_git: bool = True,
    state_path: Path | None = None,
    metadata_path: Path | None = None,
) -> dict[str, Any]:
    """
    Controlled TikTok CSV sync:
    - Auto-detects any newly dropped local CSVs in inbox_stats/tiktok/ (skips Playwright for them).
    - Checks daily rate-limit circuit breaker (stops blocked channel for the rest of today).
    - Sleeps 60-120s between active Playwright channels.
    - Updates last_updated.json and pushes via Git.
    """
    settings = load_settings()
    targets = channels if channels is not None else [c for c in load_channels() if c.enabled]
    today = _today_str(settings.timezone)
    existing_meta = load_last_updated_metadata(metadata_path)

    export_results: list[dict[str, Any]] = []
    updated_timestamps: dict[str, str] = {}
    playwright_ran_prev = False

    for ch in targets:
        # 1. Auto-detect newly dropped manual CSV (newer than last_updated.json)
        latest_csv = find_latest_tiktok_csv(ch)
        if latest_csv is not None:
            csv_mtime = _file_mtime_str(latest_csv, settings.timezone)
            prev_ts = existing_meta.get(ch.slug, "")
            if csv_mtime > prev_ts and csv_mtime.startswith(today):
                updated_timestamps[ch.slug] = csv_mtime
                logger.info(
                    "[TikTok Sync] Phát hiện CSV mới hôm nay trong inbox cho '%s' (%s) — dùng luôn, bỏ qua Playwright.",
                    ch.name,
                    csv_mtime,
                )
                export_results.append(
                    {"status": "manual_csv", "channel": ch.slug, "file": str(latest_csv)}
                )
                continue

        # 2. Check daily rate-limit circuit breaker
        blocked = is_channel_rate_limited_today(ch.slug, today, state_path=state_path)
        if blocked is not None:
            msg = (
                f"Kênh '{ch.name}' ({ch.slug}) đã bị rate-limit hôm nay lúc {blocked.get('blocked_at')} — "
                "dừng hẳn trong ngày, không retry Playwright (dùng --manual-csv để push CSV tải tay)."
            )
            logger.warning("[TikTok Sync] %s", msg)
            export_results.append({"status": "rate_limited_today", "channel": ch.slug, "reason": msg})
            continue

        # 3. Cooldown 60-120s between active Playwright channels
        if playwright_ran_prev:
            cooldown = round(random.uniform(INTER_CHANNEL_MIN_SEC, INTER_CHANNEL_MAX_SEC), 1)
            logger.info("[TikTok Sync] Nghỉ %.1fs trước khi mở kênh tiếp theo ('%s')...", cooldown, ch.name)
            time.sleep(cooldown)

        res = export_channel_tiktok_csv(ch, tokens_dir=settings.tokens_dir, headless=headless)
        export_results.append(res)

        status = res.get("status")
        if status not in {"skipped"}:
            playwright_ran_prev = True

        if status == "ok":
            ts = _now_str(settings.timezone)
            updated_timestamps[ch.slug] = ts
            logger.info("[TikTok Sync] '%s' (%s) cập nhật thành công lúc %s", ch.name, ch.slug, ts)
        elif status in {"rate_limited", "blocked"}:
            mark_channel_rate_limited_today(
                channel_slug=ch.slug,
                today_str=today,
                reason=str(res.get("reason", "rate_limited")),
                tz_name=settings.timezone,
                state_path=state_path,
            )
            logger.warning(
                "[TikTok Sync] Đã khóa retry trong ngày cho '%s' (%s): %s",
                ch.name,
                ch.slug,
                res.get("reason", ""),
            )
        elif status == "expired":
            logger.warning(
                "[TikTok Sync] Session HẾT HẠN cho '%s' (%s). Chạy lại: "
                "python src/tiktok_auto_sync.py --login --channel %s",
                ch.name,
                ch.slug,
                ch.slug,
            )
        else:
            logger.info(
                "[TikTok Sync] '%s' (%s): status=%s (%s)",
                ch.name,
                ch.slug,
                status,
                res.get("reason", ""),
            )

    if updated_timestamps:
        save_last_updated_metadata(updated_timestamps, path=metadata_path)
        logger.info("[TikTok Sync] Đã cập nhật metadata tại %s", metadata_path or LAST_UPDATED_PATH)
    else:
        discovered: dict[str, str] = {}
        for ch in targets:
            latest_csv = find_latest_tiktok_csv(ch)
            if latest_csv is not None and ch.slug not in existing_meta:
                discovered[ch.slug] = _file_mtime_str(latest_csv, settings.timezone)
        if discovered:
            save_last_updated_metadata(discovered, path=metadata_path)
            updated_timestamps.update(discovered)
            logger.info("[TikTok Sync] Ghi nhận metadata cho CSV sẵn có: %s", discovered)
        else:
            logger.info("[TikTok Sync] Không có kênh nào tải được CSV mới; giữ nguyên last_updated.json.")

    git_result: dict[str, Any] = {"status": "skipped", "reason": "--no-push"}
    if push_git:
        git_result = git_sync_tiktok_inbox()

    return {
        "exports": export_results,
        "updated": updated_timestamps,
        "git": git_result,
    }


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    parser = argparse.ArgumentParser(
        description="Local Push TikTok Sync: --manual-csv (không mở Playwright) hoặc Playwright có kiểm soát + git push."
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Mở trình duyệt hiển thị để đăng nhập/quét QR 1 lần cho kênh được chỉ định.",
    )
    parser.add_argument(
        "--channel",
        help="Slug kênh (tram_an, me_phim, chien_than_beta). Bắt buộc khi dùng --login.",
    )
    parser.add_argument(
        "--manual-csv",
        "--sync-local",
        dest="manual_csv",
        action="store_true",
        help="Không mở Playwright: tự nhận diện CSV trong inbox_stats/tiktok/, cập nhật last_updated.json và git push.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Hiển thị cửa sổ trình duyệt khi đồng bộ để dễ debug.",
    )
    parser.add_argument(
        "--no-push",
        action="store_true",
        help="Chỉ tải/quét CSV và cập nhật last_updated.json, không chạy git commit/push.",
    )
    args = parser.parse_args()

    settings = load_settings()
    channels = [c for c in load_channels() if c.enabled]
    by_slug = {c.slug: c for c in channels}

    if args.login:
        if not args.channel or args.channel not in by_slug:
            print(
                f"Lỗi: --login cần --channel hợp lệ ({', '.join(by_slug.keys())}).",
                file=sys.stderr,
            )
            return 1
        ch = by_slug[args.channel]
        logger.info("Profile sẽ lưu tại: %s", get_profile_dir(ch, settings.tokens_dir))
        return login_tiktok_channel(ch, tokens_dir=settings.tokens_dir)

    if args.channel:
        if args.channel not in by_slug:
            print(
                f"Lỗi: không tìm thấy slug '{args.channel}'. Hợp lệ: {', '.join(by_slug.keys())}",
                file=sys.stderr,
            )
            return 1
        targets = [by_slug[args.channel]]
    else:
        targets = channels

    try:
        if args.manual_csv:
            sync_manual_csvs(channels=targets, push_git=not args.no_push)
            return 0

        sync_all_channels(
            channels=targets,
            headless=not args.headed,
            push_git=not args.no_push,
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.exception("[TikTok Sync] Lỗi ngoài ý muốn: %s", exc)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
