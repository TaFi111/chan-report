#!/usr/bin/env python3
"""
On-demand Telegram command bot for Channel Reporter.
Supports long-polling (default, for local/VPS) and lightweight webhook server (--webhook).
Strictly authorizes commands ONLY from TG_CHAT_ID in .env.

Commands:
  /report          - Chạy báo cáo tổng hợp 3 kênh (AI Gemini) ngay lập tức
  /stats [slug]    - Bảng số liệu thô (YouTube + TikTok CSV/API + ngày cập nhật)
  /yt [slug]       - Chỉ lấy số liệu YouTube mới nhất
  /tt [slug]       - Chỉ lấy số liệu TikTok + ngày cập nhật CSV
  /status          - Kiểm tra hạn token YT/TikTok, lần push CSV cuối & trạng thái workflow
  /help            - Hiển thị danh sách lệnh
"""

from __future__ import annotations

import argparse
import html
import http.server
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from main import build_report_text
from src.config import BASE_DIR, AppSettings, ChannelConfig, load_channels, load_settings
from src.telegram_sender import send_telegram_message
from src.tiktok_auto_export import get_profile_dir, has_saved_profile
from src.tiktok_csv_parser import (
    find_latest_tiktok_csv,
    format_last_updated_display,
    load_tiktok_last_updated,
)

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "<b>🤖 Channel Reporter — Lệnh On-Demand</b>\n"
    "• <code>/report</code> — Báo cáo tổng hợp 3 kênh (Gemini AI) ngay lập tức\n"
    "• <code>/stats</code> hoặc <code>/stats &lt;slug&gt;</code> — Số liệu thô YT + TikTok\n"
    "• <code>/yt</code> — Chỉ lấy số YouTube mới nhất\n"
    "• <code>/tt</code> — Chỉ lấy số TikTok + ngày cập nhật CSV\n"
    "• <code>/status</code> — Kiểm tra token YT/TT, lần sync CSV cuối &amp; workflow\n"
    "• Slug hợp lệ: <code>tram_an</code>, <code>me_phim</code>, <code>chien_than_beta</code>"
)


def _fmt_dt_vn(dt: datetime, tz_name: str = "Asia/Ho_Chi_Minh") -> str:
    try:
        local_dt = dt.astimezone(ZoneInfo(tz_name))
    except Exception:  # noqa: BLE001
        local_dt = dt
    return local_dt.strftime("%d/%m/%Y %H:%M")


def _inspect_youtube_token(token_path: Path, tz_name: str) -> str:
    if not token_path.exists():
        return "Chưa có token"
    try:
        data = json.loads(token_path.read_text(encoding="utf-8"))
        has_refresh = bool(data.get("refresh_token"))
        expiry_raw = data.get("expiry")
        exp_str = ""
        if expiry_raw:
            dt = datetime.fromisoformat(str(expiry_raw).replace("Z", "+00:00"))
            exp_str = f" (hạn access: {_fmt_dt_vn(dt, tz_name)})"
        refresh_str = "auto-refresh OK" if has_refresh else "THIẾU refresh_token"
        return f"OK [{refresh_str}]{exp_str}"
    except Exception as exc:  # noqa: BLE001
        return f"Lỗi đọc token ({exc})"


def _inspect_tiktok_token(token_path: Path, tz_name: str) -> str:
    if not token_path.exists():
        return "Chưa có token API"
    try:
        raw = json.loads(token_path.read_text(encoding="utf-8"))
        data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        has_refresh = bool(data.get("refresh_token"))
        exp_at = data.get("expires_at")
        ref_exp_at = data.get("refresh_expires_at")
        now = time.time()

        parts: list[str] = []
        if exp_at:
            dt = datetime.fromtimestamp(int(exp_at), tz=timezone.utc)
            state = "còn hạn" if int(exp_at) > now else "hết access (tự refresh)"
            parts.append(f"{state}: {_fmt_dt_vn(dt, tz_name)}")
        if ref_exp_at:
            rdt = datetime.fromtimestamp(int(ref_exp_at), tz=timezone.utc)
            parts.append(f"refresh tới {_fmt_dt_vn(rdt, tz_name)}")
        elif not has_refresh:
            parts.append("THIẾU refresh_token")
        return "OK (" + ", ".join(parts) + ")" if parts else "OK"
    except Exception as exc:  # noqa: BLE001
        return f"Lỗi đọc token ({exc})"


def _get_last_csv_git_commit() -> str | None:
    try:
        res = subprocess.run(
            ["git", "log", "-1", "--format=%ci | %s", "--", "inbox_stats/tiktok"],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def _fetch_github_workflow_status(tz_name: str) -> list[str]:
    """Query GitHub Actions latest runs if GITHUB_REPO (owner/repo) and GITHUB_TOKEN are configured."""
    repo = os.getenv("GITHUB_REPO", "").strip()
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not repo:
        return ["<i>Chưa cấu hình GITHUB_REPO trong .env để tra trạng thái GitHub Actions</i>"]

    import requests

    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    lines: list[str] = []
    for wf_file in ("daily_report.yml", "on_demand_report.yml"):
        url = f"https://api.github.com/repos/{repo}/actions/workflows/{wf_file}/runs"
        try:
            resp = requests.get(url, params={"per_page": 1}, headers=headers, timeout=10)
            if not resp.ok:
                lines.append(f"  - <code>{wf_file}</code>: HTTP {resp.status_code}")
                continue
            runs = resp.json().get("workflow_runs", [])
            if not runs:
                lines.append(f"  - <code>{wf_file}</code>: chưa có lượt chạy nào")
                continue
            r = runs[0]
            status = r.get("status", "?")
            conclusion = r.get("conclusion") or "running"
            updated_raw = r.get("updated_at") or r.get("created_at")
            when = ""
            if updated_raw:
                dt = datetime.fromisoformat(str(updated_raw).replace("Z", "+00:00"))
                when = f" lúc {_fmt_dt_vn(dt, tz_name)}"
            lines.append(f"  - <code>{wf_file}</code>: <b>{html.escape(str(conclusion))}</b> ({html.escape(str(status))}){when}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"  - <code>{wf_file}</code>: lỗi kiểm tra ({html.escape(str(exc))})")
    return lines


def build_status_message(settings: AppSettings, channels: list[ChannelConfig]) -> str:
    """Build `/status` diagnostic report for tokens, TikTok CSV sync, and workflow status."""
    tz = settings.timezone
    last_updated_map = load_tiktok_last_updated()

    lines: list[str] = ["<b>🩺 TRẠNG THÁI HỆ THỐNG CHANNEL REPORTER</b>", ""]
    lines.append("<b>1. Token &amp; Dữ liệu 3 kênh</b>")
    for ch in channels:
        yt_st = _inspect_youtube_token(ch.youtube_token_path, tz)
        tt_api_st = _inspect_tiktok_token(ch.tiktok_token_path, tz)
        profile_dir = get_profile_dir(ch, settings.tokens_dir)
        pw_st = "có session" if has_saved_profile(profile_dir) else "chưa login"

        latest_csv = find_latest_tiktok_csv(ch)
        raw_ts = last_updated_map.get(ch.slug)
        disp_ts = format_last_updated_display(raw_ts, fallback_file=latest_csv)
        csv_st = f"{latest_csv.name} ({disp_ts})" if latest_csv else "chưa có CSV"

        lines.append(f"• <b>{html.escape(ch.name)}</b> (<code>{html.escape(ch.slug)}</code>)")
        lines.append(f"  - YT Token: {html.escape(yt_st)}")
        lines.append(f"  - TT API Token: {html.escape(tt_api_st)}")
        lines.append(f"  - TT CSV: {html.escape(csv_st)} | Playwright: {pw_st}")

    lines.append("")
    lines.append("<b>2. Lần push CSV TikTok gần nhất (Git)</b>")
    last_commit = _get_last_csv_git_commit()
    lines.append(f"• {html.escape(last_commit) if last_commit else '<i>Chưa có commit nào cho inbox_stats/tiktok/</i>'}")

    lines.append("")
    lines.append("<b>3. Trạng thái GitHub Actions Workflow</b>")
    lines.extend(_fetch_github_workflow_status(tz))

    return "\n".join(lines)


def parse_command(text: str) -> tuple[str, list[str]]:
    """Parse '/stats@MyBot tram_an' -> ('/stats', ['tram_an'])."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return "", []
    parts = stripped.split()
    cmd = parts[0].split("@", 1)[0].lower()
    args = [p.strip() for p in parts[1:] if p.strip()]
    return cmd, args


def handle_command(
    text: str,
    chat_id: str | int,
    settings: AppSettings,
    channels: list[ChannelConfig] | None = None,
) -> str | None:
    """
    Validate sender chat_id against settings.tg_chat_id and dispatch the command.
    Returns HTML reply text, or None if unauthorized / not a command.
    """
    allowed_chat_id = str(settings.tg_chat_id).strip()
    incoming_chat_id = str(chat_id).strip()
    if not allowed_chat_id or incoming_chat_id != allowed_chat_id:
        logger.warning(
            "[Telegram Bot] Từ chối lệnh từ chat_id không hợp lệ: %s",
            incoming_chat_id,
        )
        return None

    cmd, args = parse_command(text)
    if not cmd:
        return None

    all_channels = channels if channels is not None else [c for c in load_channels() if c.enabled]
    by_slug = {c.slug: c for c in all_channels}

    if cmd in {"/start", "/help"}:
        return HELP_TEXT

    if cmd == "/status":
        return build_status_message(settings, all_channels)

    target_channels = all_channels
    if args:
        slug = args[0].lower()
        if slug not in by_slug:
            valid = ", ".join(f"<code>{s}</code>" for s in by_slug.keys())
            return f"⚠️ Không tìm thấy slug <code>{html.escape(slug)}</code>. Hợp lệ: {valid}"
        target_channels = [by_slug[slug]]

    if cmd == "/report":
        return build_report_text(
            settings=settings,
            channels=target_channels,
            mode="full",
            persist_db=True,
        )
    if cmd == "/stats":
        return build_report_text(
            settings=settings,
            channels=target_channels,
            mode="stats",
            persist_db=False,
        )
    if cmd == "/yt":
        return build_report_text(
            settings=settings,
            channels=target_channels,
            mode="yt",
            persist_db=False,
        )
    if cmd == "/tt":
        return build_report_text(
            settings=settings,
            channels=target_channels,
            mode="tt",
            persist_db=False,
        )

    return f"❓ Lệnh không hỗ trợ: <code>{html.escape(cmd)}</code>\n\n{HELP_TEXT}"


def _process_update(update: dict[str, Any], settings: AppSettings) -> None:
    msg = update.get("message") or update.get("edited_message") or update.get("channel_post")
    if not isinstance(msg, dict):
        return
    text = str(msg.get("text") or "").strip()
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not text or chat_id is None:
        return

    cmd, _ = parse_command(text)
    if not cmd:
        return

    # Strictly check authorization before sending any acknowledgement
    if str(chat_id).strip() != str(settings.tg_chat_id).strip():
        logger.warning("[Telegram Bot] Bỏ qua lệnh '%s' từ chat_id=%s", cmd, chat_id)
        return

    logger.info("[Telegram Bot] Nhận lệnh '%s' từ chat_id=%s", text, chat_id)
    if cmd in {"/report", "/stats", "/yt", "/tt"}:
        try:
            send_telegram_message(
                bot_token=settings.tg_bot_token,
                chat_id=settings.tg_chat_id,
                text=f"⏳ Đang xử lý lệnh <code>{html.escape(text)}</code>...",
                parse_mode="HTML",
            )
        except Exception:  # noqa: BLE001
            pass

    try:
        reply = handle_command(text=text, chat_id=chat_id, settings=settings)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[Telegram Bot] Lỗi khi xử lý lệnh '%s'", text)
        reply = f"❌ Lỗi khi chạy <code>{html.escape(text)}</code>: <code>{html.escape(str(exc))}</code>"

    if reply:
        send_telegram_message(
            bot_token=settings.tg_bot_token,
            chat_id=settings.tg_chat_id,
            text=reply,
            parse_mode="HTML",
        )


def run_polling(settings: AppSettings, poll_timeout: int = 30) -> None:
    """Run resilient Telegram long-polling loop."""
    import requests

    if not settings.tg_bot_token or not settings.tg_chat_id:
        raise ValueError("Thiếu TG_BOT_TOKEN hoặc TG_CHAT_ID trong file .env")

    base_url = f"https://api.telegram.org/bot{settings.tg_bot_token}"
    offset: int | None = None
    logger.info(
        "[Telegram Bot] Bắt đầu polling (chỉ nhận lệnh từ TG_CHAT_ID=%s). Nhấn Ctrl+C để dừng.",
        settings.tg_chat_id,
    )

    while True:
        try:
            params: dict[str, Any] = {"timeout": poll_timeout, "allowed_updates": ["message", "channel_post"]}
            if offset is not None:
                params["offset"] = offset
            resp = requests.get(f"{base_url}/getUpdates", params=params, timeout=poll_timeout + 10)
            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                logger.warning("[Telegram Bot] getUpdates trả lỗi: %s", data)
                time.sleep(5)
                continue

            for upd in data.get("result", []):
                upd_id = upd.get("update_id")
                if isinstance(upd_id, int):
                    offset = upd_id + 1
                _process_update(upd, settings)
        except KeyboardInterrupt:
            logger.info("[Telegram Bot] Đã dừng theo yêu cầu (Ctrl+C).")
            break
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Telegram Bot] Lỗi kết nối polling (%s), thử lại sau 5s...", exc)
            time.sleep(5)


def run_webhook(settings: AppSettings, host: str = "0.0.0.0", port: int = 8080, path: str = "/telegram/webhook") -> None:
    """Run a lightweight HTTP webhook receiver for Telegram updates."""
    if not settings.tg_bot_token or not settings.tg_chat_id:
        raise ValueError("Thiếu TG_BOT_TOKEN hoặc TG_CHAT_ID trong file .env")

    webhook_secret = os.getenv("TG_WEBHOOK_SECRET", "").strip()

    class WebhookHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path != path:
                self.send_response(404)
                self.end_headers()
                return
            if webhook_secret:
                hdr = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                if hdr != webhook_secret:
                    self.send_response(403)
                    self.end_headers()
                    return

            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length)
            try:
                update = json.loads(raw.decode("utf-8"))
                _process_update(update, settings)
            except Exception as exc:  # noqa: BLE001
                logger.exception("[Telegram Webhook] Lỗi xử lý payload: %s", exc)

            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer((host, port), WebhookHandler)
    logger.info("[Telegram Webhook] Đang lắng nghe tại http://%s:%d%s", host, port, path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("[Telegram Webhook] Đã dừng.")
    finally:
        server.server_close()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = argparse.ArgumentParser(
        description="Bot lệnh Telegram on-demand cho Channel Reporter (/report, /stats, /yt, /tt, /status)."
    )
    parser.add_argument(
        "--webhook",
        action="store_true",
        help="Chạy chế độ HTTP webhook thay vì long-polling.",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Host cho chế độ --webhook (mặc định 0.0.0.0).")
    parser.add_argument("--port", type=int, default=8080, help="Port cho chế độ --webhook (mặc định 8080).")
    parser.add_argument(
        "--path",
        default="/telegram/webhook",
        help="Đường dẫn URL cho chế độ --webhook (mặc định /telegram/webhook).",
    )
    args = parser.parse_args()

    settings = load_settings()
    if args.webhook:
        run_webhook(settings, host=args.host, port=args.port, path=args.path)
    else:
        run_polling(settings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
