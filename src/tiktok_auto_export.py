#!/usr/bin/env python3
"""Playwright-based TikTok Studio Analytics CSV auto-exporter with per-channel persistent sessions."""

from __future__ import annotations

import argparse
import logging
import random
import sys
import time
from pathlib import Path
from typing import Any

# Support running both as `python -m src.tiktok_auto_export` and `python src/tiktok_auto_export.py`
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import BASE_DIR, ChannelConfig, load_channels, load_settings

logger = logging.getLogger(__name__)

TIKTOK_STUDIO_ANALYTICS_URL = "https://www.tiktok.com/tiktokstudio/analytics/content"
TIKTOK_STUDIO_LOGIN_URL = (
    "https://www.tiktok.com/login/qrcode?redirect_url=https%3A%2F%2Fwww.tiktok.com%2Ftiktokstudio%2Fanalytics%2Fcontent"
)
EXPORT_FILENAME = "latest_tiktok_studio.csv"

DOWNLOAD_TRIGGER_SELECTORS = [
    'button:has-text("Download data")',
    'button:has-text("Tải dữ liệu")',
    'button:has-text("Tải xuống dữ liệu")',
    'button:has-text("Export")',
    'button:has-text("Xuất dữ liệu")',
    '[data-e2e*="download"]',
    'text=/Download data|Tải dữ liệu/i',
]

CSV_OPTION_SELECTORS = [
    'label:has-text("CSV")',
    'div[role="radio"]:has-text("CSV")',
    'input[value="csv"]',
    'text=/^CSV$/i',
]

MODAL_CONFIRM_SELECTORS = [
    'div[role="dialog"] button:has-text("Download")',
    'div[role="dialog"] button:has-text("Tải xuống")',
    'div[role="dialog"] button:has-text("Export")',
    'div[role="dialog"] button:has-text("Xác nhận")',
    'button:has-text("Download")',
    'button:has-text("Tải xuống")',
]

CAPTCHA_SELECTORS = [
    "#captcha-verify-container-main-page",
    ".captcha_verify_container",
    'iframe[src*="captcha"]',
    '[id*="captcha-verify"]',
]

RATE_LIMIT_SELECTORS = [
    'text=/Maximum number of attempts reached/i',
    'text=/Too many requests/i',
    'text=/Try again later/i',
    'text=/Quá nhiều yêu cầu|Thử lại sau/i',
]

JITTER_MIN_SEC = 3.0
JITTER_MAX_SEC = 8.0


def _jitter_sleep(page: Any | None = None, min_sec: float = JITTER_MIN_SEC, max_sec: float = JITTER_MAX_SEC) -> float:
    """Sleep a random 3-8s jitter delay to keep Playwright interactions gentle."""
    delay = round(random.uniform(min_sec, max_sec), 2)
    if page is not None:
        page.wait_for_timeout(int(delay * 1000))
    else:
        time.sleep(delay)
    return delay


def _is_rate_limited(page: Any, response: Any | None = None) -> bool:
    """Detect HTTP 429 or TikTok rate-limit messages on screen."""
    if response is not None and getattr(response, "status", None) == 429:
        return True
    for sel in RATE_LIMIT_SELECTORS:
        try:
            if page.locator(sel).first.is_visible(timeout=500):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def get_profile_dir(channel: ChannelConfig, tokens_dir: Path | None = None) -> Path:
    """Return persistent Playwright profile directory: tokens/tiktok_profile_<slug>/."""
    base_tokens = tokens_dir or (BASE_DIR / "tokens")
    return (base_tokens / f"tiktok_profile_{channel.slug}").resolve()


def has_saved_profile(profile_dir: Path) -> bool:
    """Check whether a persistent browser profile folder has already been initialized."""
    return profile_dir.exists() and profile_dir.is_dir() and any(profile_dir.iterdir())


def _is_login_required(page: Any) -> bool:
    """Detect whether TikTok redirected to login or displayed a login wall (expired session)."""
    current_url = (page.url or "").lower()
    if "/login" in current_url or "login?" in current_url:
        return True

    login_indicators = [
        'text=/Log in to TikTok|Đăng nhập vào TikTok/i',
        'text=/Use QR code|Sử dụng mã QR/i',
        'button:has-text("Log in")',
        'button:has-text("Đăng nhập")',
    ]
    for sel in login_indicators:
        try:
            if page.locator(sel).first.is_visible(timeout=500):
                # Avoid false positives if already inside TikTok Studio dashboard
                if "tiktokstudio/analytics" not in current_url:
                    return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _is_captcha_present(page: Any) -> bool:
    """Detect anti-bot / CAPTCHA challenge without attempting to bypass it."""
    for sel in CAPTCHA_SELECTORS:
        try:
            if page.locator(sel).first.is_visible(timeout=500):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _launch_persistent_browser(playwright: Any, profile_dir: Path, headless: bool) -> Any:
    """
    Launch Playwright persistent context, preferring the locally installed Chrome/Edge
    (official Playwright `channel` option) so interactive OAuth popups render cleanly.
    """
    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "accept_downloads": True,
    }
    if headless:
        launch_kwargs["viewport"] = {"width": 1280, "height": 860}
    else:
        launch_kwargs["no_viewport"] = True

    for browser_channel in ("chrome", "msedge", None):
        try:
            if browser_channel:
                return playwright.chromium.launch_persistent_context(
                    channel=browser_channel,
                    **launch_kwargs,
                )
            return playwright.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as exc:  # noqa: BLE001
            if browser_channel is None:
                raise
            logger.debug("Không mở được channel=%s (%s), thử trình duyệt tiếp theo...", browser_channel, exc)
    raise RuntimeError("Không thể khởi chạy trình duyệt Playwright.")


def login_tiktok_channel(channel: ChannelConfig, tokens_dir: Path | None = None) -> int:
    """Open a visible persistent browser so the user can sign in (QR/Google/email) and save session."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.error(
            "Chưa cài Playwright. Chạy: pip install playwright && playwright install chromium"
        )
        return 1

    profile_dir = get_profile_dir(channel, tokens_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n=== Đăng nhập TikTok Studio cho kênh: {channel.name} ({channel.slug}) ===")
    print(f"Thư mục lưu session: {profile_dir}")
    print("1. Đăng nhập vào đúng tài khoản TikTok của kênh này (khuyên dùng Quét mã QR trên app TikTok cho nhanh, hoặc Google/Email).")
    print("2. Đợi trang chuyển vào TikTok Studio Analytics.")
    print("3. Quay lại terminal và nhấn ENTER để lưu session và đóng trình duyệt.\n")

    with sync_playwright() as p:
        context = _launch_persistent_browser(p, profile_dir=profile_dir, headless=False)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(TIKTOK_STUDIO_LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
            input("Nhấn ENTER sau khi bạn đã đăng nhập xong vào TikTok Studio... ")
        finally:
            context.close()

    print(f"Đã lưu session TikTok cho '{channel.name}' tại: {profile_dir}")
    return 0


def _trigger_csv_download(page: Any, download_timeout_ms: int = 30_000) -> Any | None:
    """Click TikTok Studio's Download Data -> CSV flow and return Playwright Download object."""
    trigger_btn = None
    for sel in DOWNLOAD_TRIGGER_SELECTORS:
        loc = page.locator(sel).first
        try:
            if loc.is_visible(timeout=2000):
                trigger_btn = loc
                break
        except Exception:  # noqa: BLE001
            continue

    if trigger_btn is None:
        return None

    # Case A: clicking the trigger starts the download immediately
    try:
        with page.expect_download(timeout=5_000) as dl_info:
            trigger_btn.click()
        return dl_info.value
    except Exception:  # noqa: BLE001
        pass

    # Case B: clicking the trigger opened a format selection dialog (CSV / XLSX)
    _jitter_sleep(page)
    for sel in CSV_OPTION_SELECTORS:
        loc = page.locator(sel).first
        try:
            if loc.is_visible(timeout=1500):
                loc.click()
                _jitter_sleep(page, 2.0, 4.0)
                break
        except Exception:  # noqa: BLE001
            continue

    for sel in MODAL_CONFIRM_SELECTORS:
        loc = page.locator(sel).first
        try:
            if loc.is_visible(timeout=1500):
                with page.expect_download(timeout=download_timeout_ms) as dl_info:
                    loc.click()
                return dl_info.value
        except Exception:  # noqa: BLE001
            continue

    return None


def export_channel_tiktok_csv(
    channel: ChannelConfig,
    tokens_dir: Path | None = None,
    headless: bool = True,
    timeout_ms: int = 45_000,
    max_retries: int = 2,
) -> dict[str, Any]:
    """
    Open TikTok Studio Analytics for one channel using its saved persistent session,
    download the CSV, and overwrite channel.tiktok_csv_dir / latest_tiktok_studio.csv.
    Uses 3-8s jitter delays and exponential backoff on HTTP 429; stops cleanly on rate-limit.
    Never raises — always returns a structured status dict so main.py cannot crash.
    """
    profile_dir = get_profile_dir(channel, tokens_dir)
    if not has_saved_profile(profile_dir):
        msg = (
            f"Chưa có session TikTok tại {profile_dir.name}/ — "
            f"chạy `python src/tiktok_auto_sync.py --login --channel {channel.slug}` để đăng nhập 1 lần."
        )
        logger.info("[TikTok Export] Skipping '%s': %s", channel.name, msg)
        return {"status": "skipped", "channel": channel.slug, "reason": msg}

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        msg = "Chưa cài Playwright (pip install playwright && playwright install chromium)"
        logger.warning("[TikTok Export] Skipping '%s': %s", channel.name, msg)
        return {"status": "skipped", "channel": channel.slug, "reason": msg}

    target_dir = channel.tiktok_csv_dir
    target_path = target_dir / EXPORT_FILENAME

    for attempt in range(max_retries + 1):
        try:
            with sync_playwright() as p:
                context = _launch_persistent_browser(p, profile_dir=profile_dir, headless=headless)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    hit_429 = {"flag": False}

                    def _on_response(resp: Any) -> None:
                        if getattr(resp, "status", None) == 429:
                            hit_429["flag"] = True

                    page.on("response", _on_response)
                    logger.info(
                        "[TikTok Export] Mở TikTok Studio Analytics cho '%s' (%s) [lần %d/%d]...",
                        channel.name,
                        channel.slug,
                        attempt + 1,
                        max_retries + 1,
                    )
                    nav_resp = page.goto(
                        TIKTOK_STUDIO_ANALYTICS_URL,
                        wait_until="domcontentloaded",
                        timeout=timeout_ms,
                    )
                    _jitter_sleep(page)

                    if hit_429["flag"] or _is_rate_limited(page, nav_resp):
                        if attempt < max_retries:
                            backoff = (15 * (2**attempt)) + random.uniform(JITTER_MIN_SEC, JITTER_MAX_SEC)
                            logger.warning(
                                "[TikTok Export] Gặp HTTP 429/rate-limit cho '%s' — backoff %.1fs trước khi thử lại...",
                                channel.name,
                                backoff,
                            )
                            time.sleep(backoff)
                            continue
                        msg = (
                            f"Kênh '{channel.name}' ({channel.slug}) bị HTTP 429 / rate-limit từ TikTok — "
                            "dừng hẳn trong ngày (dùng --manual-csv để push CSV tải tay)."
                        )
                        logger.warning("[TikTok Export] %s", msg)
                        return {"status": "rate_limited", "channel": channel.slug, "reason": msg}

                    if _is_login_required(page):
                        msg = (
                            f"Session TikTok của kênh '{channel.name}' ({channel.slug}) ĐÃ HẾT HẠN! "
                            f"Hãy login lại bằng lệnh: python src/tiktok_auto_sync.py --login --channel {channel.slug}"
                        )
                        logger.warning("[TikTok Export] %s", msg)
                        return {"status": "expired", "channel": channel.slug, "reason": msg}

                    if _is_captcha_present(page):
                        msg = (
                            f"TikTok yêu cầu xác minh thủ công (CAPTCHA) cho kênh '{channel.name}' — "
                            "dừng hẳn kênh này trong ngày."
                        )
                        logger.warning("[TikTok Export] %s", msg)
                        return {"status": "rate_limited", "channel": channel.slug, "reason": msg}

                    download = _trigger_csv_download(page, download_timeout_ms=30_000)
                    if hit_429["flag"] or _is_rate_limited(page):
                        msg = (
                            f"Kênh '{channel.name}' ({channel.slug}) gặp rate-limit khi tải CSV — "
                            "dừng hẳn trong ngày."
                        )
                        logger.warning("[TikTok Export] %s", msg)
                        return {"status": "rate_limited", "channel": channel.slug, "reason": msg}

                    if download is None:
                        msg = (
                            f"Không tìm thấy nút tải CSV trên TikTok Studio của kênh '{channel.name}' "
                            "(có thể UI đổi hoặc session cần làm mới)."
                        )
                        logger.warning("[TikTok Export] %s", msg)
                        return {"status": "error", "channel": channel.slug, "reason": msg}

                    target_dir.mkdir(parents=True, exist_ok=True)
                    download.save_as(str(target_path))
                    logger.info(
                        "[TikTok Export] Đã tải và lưu đè CSV cho '%s' -> %s",
                        channel.name,
                        target_path,
                    )
                    return {
                        "status": "ok",
                        "channel": channel.slug,
                        "file": str(target_path),
                    }
                finally:
                    context.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[TikTok Export] Lỗi khi xuất CSV cho '%s' (%s): %s",
                channel.name,
                channel.slug,
                exc,
            )
            return {"status": "error", "channel": channel.slug, "reason": str(exc)}

    return {
        "status": "rate_limited",
        "channel": channel.slug,
        "reason": f"Kênh '{channel.name}' bị rate-limit sau {max_retries + 1} lần thử.",
    }


def export_all_channels(
    channels: list[ChannelConfig] | None = None,
    tokens_dir: Path | None = None,
    headless: bool = True,
) -> list[dict[str, Any]]:
    """Run TikTok CSV auto-export for all enabled channels without raising."""
    settings = load_settings()
    t_dir = tokens_dir or settings.tokens_dir
    targets = channels if channels is not None else [c for c in load_channels() if c.enabled]
    results: list[dict[str, Any]] = []
    for ch in targets:
        results.append(export_channel_tiktok_csv(ch, tokens_dir=t_dir, headless=headless))
    return results


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    parser = argparse.ArgumentParser(
        description="Tự động đăng nhập (QR) và tải CSV TikTok Studio Analytics bằng Playwright."
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Mở trình duyệt hiển thị để quét QR đăng nhập 1 lần và lưu session.",
    )
    parser.add_argument(
        "--channel",
        help="Slug kênh (vd: tram_an, me_phim, chien_than_beta). Bắt buộc khi dùng --login.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Chạy chế độ xuất CSV có hiển thị cửa sổ trình duyệt để dễ quan sát/debug.",
    )
    args = parser.parse_args()

    settings = load_settings()
    channels = [c for c in load_channels() if c.enabled]
    by_slug = {c.slug: c for c in channels}

    if args.login:
        if not args.channel:
            print(
                f"Lỗi: --login yêu cầu truyền --channel <slug>. Các slug hợp lệ: {', '.join(by_slug.keys())}",
                file=sys.stderr,
            )
            return 1
        if args.channel not in by_slug:
            print(
                f"Lỗi: không tìm thấy slug '{args.channel}'. Các slug hợp lệ: {', '.join(by_slug.keys())}",
                file=sys.stderr,
            )
            return 1
        return login_tiktok_channel(by_slug[args.channel], tokens_dir=settings.tokens_dir)

    if args.channel:
        if args.channel not in by_slug:
            print(
                f"Lỗi: không tìm thấy slug '{args.channel}'. Các slug hợp lệ: {', '.join(by_slug.keys())}",
                file=sys.stderr,
            )
            return 1
        targets = [by_slug[args.channel]]
    else:
        targets = channels

    results = export_all_channels(
        channels=targets,
        tokens_dir=settings.tokens_dir,
        headless=not args.headed,
    )
    for res in results:
        logger.info("Kết quả [%s]: status=%s %s", res["channel"], res["status"], res.get("file") or res.get("reason", ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
