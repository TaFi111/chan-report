"""Gemini API report generator with strict <3500-char Telegram HTML formatting."""

from __future__ import annotations

import html
import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

MAX_REPORT_CHARS = 3500
ALLOWED_TAGS = {"b", "i", "code", "u", "s"}

SYSTEM_PROMPT = """Bạn là chuyên gia phân tích tăng trưởng YouTube & TikTok cho hệ thống các kênh:
- Trạm Ăn (Food Review)
- Mê Phim (AI Short Films)
- Chiến Thần Beta (Gaming / FPS - Delta Force)
- Thích Sử Việt (History / Lịch Sử Việt Nam — có tách Long-form 16:9 và Shorts 9:16 nếu có dữ liệu)

Nhiệm vụ: Viết báo cáo tổng hợp hằng ngày bằng tiếng Việt, ngắn gọn, đi thẳng vào số liệu và hành động, TỔNG ĐỘ DÀI BẮT BUỘC DƯỚI 3200 KÝ TỰ.

Quy tắc định dạng Telegram HTML:
- Chỉ dùng các thẻ HTML hợp lệ của Telegram: <b>, <i>, <code>. KHÔNG dùng Markdown (** hoặc ## hoặc ```).
- Escape các ký tự đặc biệt nếu cần (&amp;, &lt;, &gt;).
- KHÔNG bao giờ bịa số liệu cho kênh/slot có trạng thái <code>pending_auth</code> hoặc <code>not_connected</code> (giá trị <code>null</code>).
- Bắt buộc có đúng 4 mục rõ ràng:
  1. <b>📊 Tổng quan các kênh (24h &amp; 7d)</b>: tập trung vào dữ liệu YouTube (view, sub/tương tác, tăng trưởng 24h &amp; 7d, tách Long-form 16:9 vs Shorts 9:16 nếu có <code>format_breakdown</code>); nếu TikTok có số liệu API/CSV thì ghi kèm <code>TikTok (cập nhật gần nhất: DD/MM/YYYY HH:MM)</code>, nếu TikTok ở trạng thái <code>pending_auth</code> / <code>not_connected</code> / <code>auth_only</code> / <code>no_stats</code> thì chỉ ghi 1 cụm ngắn hoặc bỏ qua gọn, KHÔNG nhắc hay cảnh báo thiếu file CSV TikTok.
  2. <b>🚀 Kênh kéo view tốt nhất</b>: chỉ rõ kênh, nền tảng, video dẫn đầu và lý do ngắn gọn.
  3. <b>⚠️ Video giữ chân kém nhất &amp; cảnh báo drop-off</b>: nêu video retention thấp nhất, mức retention (%) nếu có, và cảnh báo drop-off cụ thể theo ngách (Food / AI Short / FPS / Lịch sử).
  4. <b>🎯 3 việc cần sửa cho ngày mai</b>: đúng 3 gạch đầu dòng hành động cụ thể về nội dung/SEO/hook gắn với tên kênh (KHÔNG nhắc cập nhật CSV TikTok).
"""


def _sanitize_telegram_html(text: str) -> str:
    """Keep only safe Telegram HTML tags and enforce the 3500-char ceiling."""
    cleaned = text.strip()
    # Strip markdown code fences if model accidentally wrapped output
    cleaned = re.sub(r"^```(?:html)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    # Remove unsupported HTML tags while keeping text inside
    def _filter_tag(match: re.Match[str]) -> str:
        slash = match.group(1) or ""
        tag = match.group(2).lower()
        if tag in ALLOWED_TAGS:
            return f"<{slash}{tag}>"
        return ""

    cleaned = re.sub(r"<(/?)([a-zA-Z0-9]+)(?:\s[^>]*)?>", _filter_tag, cleaned)

    if len(cleaned) > MAX_REPORT_CHARS:
        cleaned = cleaned[: MAX_REPORT_CHARS - 25].rstrip() + "\n<i>...(đã rút gọn)</i>"
    return cleaned


def _fmt_num(val: Any) -> str:
    try:
        return f"{int(val):,}"
    except (TypeError, ValueError):
        return "0"


def _fmt_delta(delta: dict[str, Any] | None) -> str:
    if not delta:
        return "chưa có mốc so sánh"
    diff = delta.get("views_diff", 0)
    sign = "+" if diff >= 0 else ""
    pct = delta.get("views_pct")
    pct_str = f" ({sign}{pct}%)" if pct is not None else ""
    return f"{sign}{_fmt_num(diff)} views{pct_str}"


def build_fallback_report(report_payload: dict[str, Any], note: str | None = None) -> str:
    """Deterministic fallback report when Gemini API key is absent or API call fails."""
    report_date = html.escape(str(report_payload.get("date", "")))
    channels: list[dict[str, Any]] = report_payload.get("channels", [])

    lines: list[str] = [f"<b>📋 BÁO CÁO KÊNH NGÀY {report_date}</b>"]
    if note:
        lines.append(f"<i>({html.escape(note)})</i>")
    lines.append("")
    lines.append("<b>📊 1. Tổng quan 3 kênh (24h &amp; 7d)</b>")

    best_channel_name = "Chưa có dữ liệu"
    best_views = -1
    worst_ret_info: tuple[str, str, float] | None = None

    for ch in channels:
        ch_name = html.escape(ch["name"])
        niche = html.escape(ch.get("niche", ""))
        lines.append(f"• <b>{ch_name}</b> ({niche})")
        ch_total_views = 0

        for plat_key, plat_label in (("youtube", "YT"), ("tiktok", "TT")):
            pdata = ch.get(plat_key, {})
            status = pdata.get("status")
            if status != "ok":
                if plat_key == "tiktok":
                    if pdata.get("auth_ok"):
                        acc = html.escape(str(pdata.get("account_name") or ch["name"]))
                        lines.append(f"  - TT: <i>Auth OK ({acc}) — chưa có stats API</i>")
                    elif status in {"not_connected", "pending_auth"}:
                        handle = html.escape(str(pdata.get("handle") or ""))
                        h_str = f" (@{handle})" if handle else ""
                        lines.append(f"  - TT{h_str}: <i>{html.escape(str(status))} (null)</i>")
                    # Silently omit TikTok when no stats to keep Telegram report clean
                    continue
                reason = html.escape(str(pdata.get("reason", "chưa có dữ liệu")))
                lines.append(f"  - {plat_label}: <i>{reason}</i>")
                continue

            m = pdata.get("metrics", {})
            views = int(m.get("views", 0) or 0)
            ch_total_views += views
            ret = m.get("avg_retention_pct")
            ret_str = f" | Ret: {ret}%" if ret is not None else ""
            d24 = _fmt_delta(pdata.get("growth", {}).get("delta_24h"))
            d7 = _fmt_delta(pdata.get("growth", {}).get("delta_7d"))
            if plat_key == "tiktok":
                updated_disp = pdata.get("last_updated_display") or m.get("last_updated_display")
                label_with_ts = (
                    f"TikTok (cập nhật gần nhất: {html.escape(str(updated_disp))})"
                    if updated_disp
                    else "TikTok"
                )
            else:
                label_with_ts = plat_label
            lines.append(
                f"  - {label_with_ts}: <code>{_fmt_num(views)}</code> views{ret_str} | 24h: {d24} | 7d: {d7}"
            )

            w_title = m.get("worst_retention_video_title")
            w_pct = m.get("worst_retention_pct")
            if w_title and w_pct is not None:
                w_val = float(w_pct)
                if worst_ret_info is None or w_val < worst_ret_info[2]:
                    worst_ret_info = (ch["name"], f"[{plat_label}] {w_title}", w_val)

        if ch_total_views > best_views and ch_total_views > 0:
            best_views = ch_total_views
            best_channel_name = f"{ch['name']} ({_fmt_num(ch_total_views)} views)"

    lines.append("")
    lines.append(f"<b>🚀 2. Kênh kéo view tốt nhất</b>\n• {html.escape(best_channel_name)}")

    lines.append("")
    lines.append("<b>⚠️ 3. Video giữ chân kém nhất &amp; cảnh báo drop-off</b>")
    if worst_ret_info:
        lines.append(
            f"• <b>{html.escape(worst_ret_info[0])}</b> — {html.escape(worst_ret_info[1])}: "
            f"<code>{worst_ret_info[2]}%</code> retention. Cần kiểm tra 3 giây đầu (hook) và nhịp cắt."
        )
    else:
        lines.append("• Chưa có dữ liệu retention để cảnh báo drop-off.")

    lines.append("")
    lines.append("<b>🎯 4. 3 việc cần sửa cho ngày mai</b>")
    lines.append("1. Tối ưu hook 3 giây đầu cho video có retention thấp nhất.")
    lines.append("2. Rà soát tiêu đề, thumbnail và nhịp dựng của các video đăng trong 7 ngày gần nhất.")
    lines.append("3. Kiểm tra lại token YouTube cho các kênh đang bị bỏ qua (nếu có).")

    return _sanitize_telegram_html("\n".join(lines))


def generate_daily_report(
    report_payload: dict[str, Any],
    api_key: str,
    model_name: str = "gemini-3.5-flash-lite",
) -> str:
    """Call Gemini API to synthesize the daily report (<3500 chars), with graceful fallback."""
    api_key = (api_key or "").strip()
    model_name = (model_name or "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

    if not api_key:
        logger.warning("GEMINI_API_KEY is not set — using offline fallback formatter.")
        return build_fallback_report(report_payload, note="Chế độ offline: chưa cấu hình GEMINI_API_KEY")

    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        logger.warning("google-genai package missing (%s) — using fallback report.", exc)
        return build_fallback_report(report_payload, note="Thiếu thư viện google-genai")

    # Compact payload to keep token usage lean while preserving key signals
    compact_channels: list[dict[str, Any]] = []
    for ch in report_payload.get("channels", []):
        entry: dict[str, Any] = {
            "name": ch["name"],
            "slug": ch["slug"],
            "niche": ch.get("niche", ""),
        }
        for plat in ("youtube", "tiktok"):
            pdata = ch.get(plat, {})
            if pdata.get("status") != "ok":
                if plat == "tiktok":
                    if pdata.get("auth_ok"):
                        entry[plat] = {
                            "status": "auth_only",
                            "account_name": pdata.get("account_name"),
                        }
                    elif pdata.get("status") in {"not_connected", "pending_auth"}:
                        entry[plat] = {
                            "status": pdata.get("status"),
                            "slot": pdata.get("slot"),
                            "handle": pdata.get("handle"),
                            "metrics": pdata.get("metrics"),
                        }
                    else:
                        entry[plat] = {"status": "no_stats"}
                else:
                    entry[plat] = {"status": pdata.get("status"), "reason": pdata.get("reason")}
            else:
                videos = pdata.get("videos", [])
                entry[plat] = {
                    "status": "ok",
                    "last_updated_display": pdata.get("last_updated_display"),
                    "metrics": pdata.get("metrics", {}),
                    "growth": pdata.get("growth", {}),
                    "top_videos": videos[:3],
                    "lowest_retention_videos": sorted(
                        [v for v in videos if v.get("avg_retention_pct") is not None],
                        key=lambda x: float(x["avg_retention_pct"]),
                    )[:2],
                }
        compact_channels.append(entry)

    user_prompt = (
        f"Ngày báo cáo: {report_payload.get('date')}\n"
        f"Dữ liệu JSON thu thập được:\n"
        f"{json.dumps(compact_channels, ensure_ascii=False, indent=2)}"
    )

    try:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model_name,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.4,
                max_output_tokens=1500,
            ),
        )
        text = (response.text or "").strip()
        if not text:
            raise RuntimeError("Gemini returned empty response.")
        return _sanitize_telegram_html(text)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Gemini API call failed; falling back to local formatter.")
        return build_fallback_report(report_payload, note=f"Fallback do lỗi Gemini API: {exc}")
