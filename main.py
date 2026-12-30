#!/usr/bin/env python3
"""Main daily & on-demand pipeline: collect YouTube + TikTok stats, store in SQLite, analyze with Gemini, send to Telegram."""

from __future__ import annotations

import argparse
import html
import logging
import sys
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from src.config import AppSettings, ChannelConfig, load_channels, load_settings
from src.gemini_analyzer import build_fallback_report, generate_daily_report
from src.storage import HistoryStore
from src.telegram_sender import send_telegram_message, send_test_message
from src.tiktok_api_fetcher import fetch_tiktok_api_stats
from src.tiktok_csv_parser import fetch_tiktok_channel_stats
from src.yt_fetcher import fetch_youtube_channel_stats

ReportMode = Literal["full", "yt", "tt", "stats"]


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def get_today_str(tz_name: str) -> str:
    try:
        return datetime.now(ZoneInfo(tz_name)).date().isoformat()
    except Exception:  # noqa: BLE001
        return datetime.now().date().isoformat()


def _fmt_num(val: Any) -> str:
    try:
        return f"{int(val):,}"
    except (TypeError, ValueError):
        return "0"


def _fmt_delta_short(delta: dict[str, Any] | None) -> str:
    if not delta:
        return "N/A"
    diff = int(delta.get("views_diff", 0) or 0)
    sign = "+" if diff >= 0 else ""
    pct = delta.get("views_pct")
    pct_str = f" ({sign}{pct}%)" if pct is not None else ""
    return f"{sign}{_fmt_num(diff)}{pct_str}"


def fetch_tiktok_with_csv_fallback(channel: ChannelConfig, settings: AppSettings) -> dict[str, Any]:
    """
    Fetch TikTok metrics cleanly:
    - Try official TikTok Display API v2 first.
    - If API lacks stats, silently use a local CSV only if one already exists.
    - Otherwise return a clean status (auth_ok note or silent skip) without CSV clutter.
    """
    api_res = fetch_tiktok_api_stats(channel, settings)
    if api_res.get("status") == "ok":
        return api_res

    csv_res = fetch_tiktok_channel_stats(channel)
    if csv_res.get("status") == "ok":
        if api_res.get("reason"):
            csv_res["api_note"] = api_res["reason"]
        return csv_res

    if api_res.get("auth_ok"):
        acc = api_res.get("account_name") or channel.name
        return {
            "status": "skipped",
            "platform": "tiktok",
            "auth_ok": True,
            "account_name": acc,
            "reason": f"Auth OK ({acc}) — chưa có stats API",
        }

    # Explicit TikTok slot (e.g. thich_su_viet_tiktok): preserve not_connected / pending_auth with null metrics
    if channel.tiktok_slot or channel.tiktok_status in {"not_connected", "pending_auth"}:
        slot_status = channel.tiktok_status or "not_connected"
        handle = channel.tiktok_handle or channel.slug
        return {
            "status": slot_status,
            "platform": "tiktok",
            "slot": channel.tiktok_slot or f"{channel.slug}_tiktok",
            "display_name": channel.tiktok_display_name or channel.name,
            "handle": handle,
            "caption_suffix": channel.tiktok_caption_suffix,
            "metrics": {
                "views": None,
                "likes": None,
                "comments": None,
                "shares": None,
                "subscribers": None,
                "avg_retention_pct": None,
            },
            "reason": f"{slot_status} (@{handle} — chưa kết nối API/token)",
        }

    return {
        "status": "skipped",
        "platform": "tiktok",
        "silent": True,
        "reason": "Chưa có stats từ TikTok API",
    }


def collect_report_payload(
    settings: AppSettings,
    channels: list[ChannelConfig],
    mode: ReportMode = "full",
    persist_db: bool = True,
) -> dict[str, Any]:
    """Collect YouTube and/or TikTok data according to `mode`, compute 24h/7d deltas, and optionally persist."""
    logger = logging.getLogger("channel_reporter")
    today_str = get_today_str(settings.timezone)
    store = HistoryStore(settings.db_path)

    include_yt = mode in {"full", "stats", "yt"}
    include_tt = mode in {"full", "stats", "tt"}

    logger.info("Thu thập dữ liệu ngày %s (mode=%s) cho %d kênh...", today_str, mode, len(channels))
    channel_reports: list[dict[str, Any]] = []

    for ch in channels:
        logger.info("Đang xử lý kênh: %s (%s)", ch.name, ch.slug)
        yt_res = (
            fetch_youtube_channel_stats(ch)
            if include_yt
            else {"status": "skipped", "platform": "youtube", "reason": "Bỏ qua theo mode"}
        )
        tt_res = (
            fetch_tiktok_with_csv_fallback(ch, settings)
            if include_tt
            else {"status": "skipped", "platform": "tiktok", "reason": "Bỏ qua theo mode"}
        )

        for plat_res in (yt_res, tt_res):
            if plat_res.get("status") == "ok":
                plat = plat_res["platform"]
                metrics = plat_res["metrics"]
                videos = plat_res.get("videos", [])
                growth = store.get_growth_comparison(
                    channel_slug=ch.slug,
                    platform=plat,
                    current_metrics=metrics,
                    reference_date=today_str,
                )
                plat_res["growth"] = growth
                if persist_db:
                    store.save_snapshot(
                        snapshot_date=today_str,
                        channel_slug=ch.slug,
                        platform=plat,
                        metrics=metrics,
                        videos=videos,
                    )

        channel_reports.append(
            {
                "slug": ch.slug,
                "name": ch.name,
                "niche": ch.niche,
                "youtube": yt_res,
                "tiktok": tt_res,
            }
        )

    return {
        "date": today_str,
        "timezone": settings.timezone,
        "mode": mode,
        "channels": channel_reports,
    }


def format_raw_stats_message(payload: dict[str, Any], mode: ReportMode = "stats") -> str:
    """Format concise raw Telegram HTML metrics for /stats, /yt, or /tt modes."""
    title_map = {
        "stats": "📊 THỐNG KÊ THÔ (YT + TIKTOK)",
        "yt": "▶️ THỐNG KÊ YOUTUBE MỚI NHẤT",
        "tt": "🎵 THỐNG KÊ TIKTOK MỚI NHẤT",
        "full": "📋 THỐNG KÊ TỔNG HỢP",
    }
    report_date = html.escape(str(payload.get("date", "")))
    lines: list[str] = [f"<b>{title_map.get(mode, '📊 THỐNG KÊ')} — {report_date}</b>", ""]

    show_yt = mode in {"stats", "yt", "full"}
    show_tt = mode in {"stats", "tt", "full"}

    for ch in payload.get("channels", []):
        ch_name = html.escape(ch["name"])
        slug = html.escape(ch["slug"])
        niche = html.escape(ch.get("niche", ""))
        lines.append(f"<b>• {ch_name}</b> (<code>{slug}</code> | {niche})")

        if show_yt:
            yt = ch.get("youtube", {})
            if yt.get("status") == "ok":
                m = yt.get("metrics", {})
                g = yt.get("growth", {})
                videos_list = yt.get("videos", [])
                video_sum = sum(int(v.get("views", 0) or 0) for v in videos_list)
                recent_views = int(m.get("recent_videos_views", video_sum) or video_sum)
                channel_total = int(m.get("channel_views_total", m.get("views", 0)) or 0)
                display_total = max(int(m.get("views", 0) or 0), channel_total, recent_views)

                if channel_total > 0 and recent_views > 0 and channel_total > recent_views:
                    views_label = (
                        f"Tổng tích lũy: <code>{_fmt_num(display_total)}</code> views "
                        f"(video gần nhất: <code>{_fmt_num(recent_views)}</code>)"
                    )
                elif channel_total < recent_views and recent_views > 0:
                    views_label = f"Tổng video: <code>{_fmt_num(display_total)}</code> views"
                else:
                    views_label = f"Tổng: <code>{_fmt_num(display_total)}</code> views"

                ret = m.get("avg_retention_pct")
                ret_str = f" | Ret: <code>{ret}%</code>" if ret is not None else ""
                v7d = int(m.get("views_7d_analytics", 0) or 0)
                v7d_str = f" | 7d YT Analytics: <code>{_fmt_num(v7d)}</code>" if v7d > 0 else ""
                lines.append(
                    f"  - <b>YouTube</b>: {views_label} | "
                    f"Subs: <code>{_fmt_num(m.get('subscribers'))}</code>{ret_str}{v7d_str}"
                )
                lines.append(
                    f"    24h: <code>{_fmt_delta_short(g.get('delta_24h'))}</code> | "
                    f"7d: <code>{_fmt_delta_short(g.get('delta_7d'))}</code>"
                )
                fb = m.get("format_breakdown")
                if isinstance(fb, dict):
                    lf = fb.get("long_form") or {}
                    sh = fb.get("shorts") or {}
                    if (lf.get("video_count", 0) or 0) > 0 or (sh.get("video_count", 0) or 0) > 0:
                        lines.append(
                            f"    16:9 Long-form: <code>{int(lf.get('video_count', 0))}</code> video "
                            f"(<code>{_fmt_num(lf.get('views'))}</code> views) | "
                            f"9:16 Shorts: <code>{int(sh.get('video_count', 0))}</code> video "
                            f"(<code>{_fmt_num(sh.get('views'))}</code> views)"
                        )
                if m.get("top_video_title"):
                    lines.append(
                        f"    Top: <i>{html.escape(str(m['top_video_title'])[:70])}</i> "
                        f"(<code>{_fmt_num(m.get('top_video_views'))}</code> views)"
                    )
            else:
                lines.append(f"  - <b>YouTube</b>: <i>{html.escape(str(yt.get('reason', 'chưa có dữ liệu')))}</i>")

        if show_tt:
            tt = ch.get("tiktok", {})
            updated_disp = tt.get("last_updated_display") or (tt.get("metrics") or {}).get("last_updated_display")
            ts_label = f" (cập nhật gần nhất: {html.escape(str(updated_disp))})" if updated_disp else ""
            if tt.get("status") == "ok":
                m = tt.get("metrics", {})
                g = tt.get("growth", {})
                ret = m.get("avg_retention_pct")
                ret_str = f" | Ret: <code>{ret}%</code>" if ret is not None else ""
                lines.append(
                    f"  - <b>TikTok{ts_label}</b>: <code>{_fmt_num(m.get('views'))}</code> views | "
                    f"Likes: <code>{_fmt_num(m.get('likes'))}</code>{ret_str}"
                )
                lines.append(
                    f"    Comments: <code>{_fmt_num(m.get('comments'))}</code> | "
                    f"Shares: <code>{_fmt_num(m.get('shares'))}</code> | "
                    f"24h: <code>{_fmt_delta_short(g.get('delta_24h'))}</code> | "
                    f"7d: <code>{_fmt_delta_short(g.get('delta_7d'))}</code>"
                )
                if m.get("top_video_title"):
                    lines.append(
                        f"    Top: <i>{html.escape(str(m['top_video_title'])[:70])}</i> "
                        f"(<code>{_fmt_num(m.get('top_video_views'))}</code> views)"
                    )
            elif tt.get("auth_ok"):
                acc = html.escape(str(tt.get("account_name") or ch["name"]))
                lines.append(f"  - <b>TikTok</b>: Auth OK (<i>{acc}</i>) — chưa có stats API")
            elif tt.get("status") in {"not_connected", "pending_auth"}:
                handle = html.escape(str(tt.get("handle") or ""))
                slot_st = html.escape(str(tt.get("status")))
                handle_str = f" (<code>@{handle}</code>)" if handle else ""
                lines.append(f"  - <b>TikTok{handle_str}</b>: <i>{slot_st} (chưa kết nối — số liệu: null)</i>")
            elif mode == "tt":
                lines.append("  - <b>TikTok</b>: <i>Chưa có stats từ TikTok API</i>")
        lines.append("")

    return "\n".join(lines).strip()


def build_report_text(
    settings: AppSettings,
    channels: list[ChannelConfig],
    mode: ReportMode = "full",
    no_ai: bool = False,
    persist_db: bool = True,
) -> str:
    """Collect data and render either the Gemini full report or raw stats/yt/tt view."""
    payload = collect_report_payload(
        settings=settings,
        channels=channels,
        mode=mode,
        persist_db=persist_db,
    )
    if mode in {"stats", "yt", "tt"}:
        return format_raw_stats_message(payload, mode=mode)

    if no_ai:
        return build_fallback_report(payload, note="Bỏ qua Gemini (--no-ai)")
    return generate_daily_report(
        report_payload=payload,
        api_key=settings.gemini_api_key,
        model_name=settings.gemini_model,
    )


def run_pipeline(
    dry_run: bool = False,
    no_ai: bool = False,
    save_in_dry_run: bool = False,
    mode: ReportMode = "full",
    only_channel: str | None = None,
) -> int:
    logger = logging.getLogger("channel_reporter")
    settings = load_settings()
    channels = [c for c in load_channels() if c.enabled]

    if only_channel:
        channels = [c for c in channels if c.slug == only_channel]
        if not channels:
            logger.error("Không tìm thấy kênh với slug '%s' trong config/channels.json", only_channel)
            return 1

    should_persist = (not dry_run) or save_in_dry_run
    report_text = build_report_text(
        settings=settings,
        channels=channels,
        mode=mode,
        no_ai=no_ai,
        persist_db=should_persist,
    )

    if dry_run:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        print("\n" + "=" * 60)
        print(f"DRY-RUN REPORT PREVIEW (mode={mode}, KHÔNG GỬI TELEGRAM)")
        print(f"Độ dài: {len(report_text)} ký tự | Lưu DB: {'Có' if should_persist else 'Không'}")
        print("=" * 60)
        print(report_text)
        print("=" * 60 + "\n")
        return 0

    logger.info("Đang gửi báo cáo (%d ký tự, mode=%s) tới Telegram...", len(report_text), mode)
    send_telegram_message(
        bot_token=settings.tg_bot_token,
        chat_id=settings.tg_chat_id,
        text=report_text,
        parse_mode="HTML",
    )
    logger.info("Đã gửi báo cáo Telegram thành công!")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Thu thập thông số YouTube + TikTok (API/CSV), phân tích bằng Gemini và gửi Telegram."
    )
    parser.add_argument(
        "--mode",
        choices=["full", "yt", "tt", "stats"],
        default="full",
        help="Chế độ báo cáo: full (AI tổng hợp), stats (số liệu thô), yt (chỉ YouTube), tt (chỉ TikTok).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Chạy thu thập & tạo báo cáo, in ra terminal, KHÔNG gửi Telegram (mặc định không ghi đè DB).",
    )
    parser.add_argument(
        "--save-db",
        action="store_true",
        help="Kết hợp với --dry-run nếu vẫn muốn lưu snapshot vào data/history.db.",
    )
    parser.add_argument(
        "--test-tg",
        action="store_true",
        help="Gửi tin nhắn test tới Telegram để kiểm tra TG_BOT_TOKEN & TG_CHAT_ID.",
    )
    parser.add_argument(
        "--no-ai",
        action="store_true",
        help="Dùng bộ định dạng local thay vì gọi Gemini API.",
    )
    parser.add_argument(
        "--channel",
        help="Chỉ chạy cho 1 slug kênh cụ thể (vd: tram_an, me_phim, chien_than_beta).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Hiển thị log chi tiết (DEBUG).",
    )
    args = parser.parse_args()
    setup_logging(verbose=args.verbose)

    if args.test_tg:
        settings = load_settings()
        try:
            send_test_message(settings.tg_bot_token, settings.tg_chat_id)
            print("Đã gửi tin nhắn test Telegram thành công!")
            return 0
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] Gửi test Telegram thất bại: {exc}", file=sys.stderr)
            return 1

    try:
        return run_pipeline(
            dry_run=args.dry_run,
            no_ai=args.no_ai,
            save_in_dry_run=args.save_db,
            mode=args.mode,
            only_channel=args.channel,
        )
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("channel_reporter").exception("Pipeline lỗi: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
