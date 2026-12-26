"""Safe Telegram message sender with HTML/Markdown support and automatic chunking."""

from __future__ import annotations

import logging
from typing import Literal

logger = logging.getLogger(__name__)

TELEGRAM_MAX_LEN = 4096
SAFE_CHUNK_LEN = 3900


def split_message(text: str, max_len: int = SAFE_CHUNK_LEN) -> list[str]:
    """Split a long message on clean line boundaries without exceeding Telegram's limit."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0

    for line in text.splitlines(keepends=True):
        if len(line) > max_len:
            if current_lines:
                chunks.append("".join(current_lines).rstrip())
                current_lines = []
                current_len = 0
            # Hard-split an oversized single line
            for i in range(0, len(line), max_len):
                chunks.append(line[i : i + max_len])
            continue

        if current_len + len(line) > max_len and current_lines:
            chunks.append("".join(current_lines).rstrip())
            current_lines = [line]
            current_len = len(line)
        else:
            current_lines.append(line)
            current_len += len(line)

    if current_lines:
        chunks.append("".join(current_lines).rstrip())

    return [c for c in chunks if c]


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    text: str,
    parse_mode: Literal["HTML", "MarkdownV2", "Markdown"] | None = "HTML",
    timeout_sec: int = 20,
) -> list[dict]:
    """
    Send a message via Telegram Bot API, auto-splitting if > SAFE_CHUNK_LEN.
    Falls back to plain text if HTML/Markdown parsing is rejected by Telegram.
    """
    bot_token = (bot_token or "").strip()
    chat_id = (chat_id or "").strip()
    if not bot_token or not chat_id:
        raise ValueError("Thiếu TG_BOT_TOKEN hoặc TG_CHAT_ID trong file .env")

    import requests

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    chunks = split_message(text)
    responses: list[dict] = []

    for idx, chunk in enumerate(chunks, start=1):
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "text": chunk,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode

        resp = requests.post(url, json=payload, timeout=timeout_sec)

        # Retry as plain text if Telegram rejects formatting entities
        if resp.status_code == 400 and parse_mode is not None:
            logger.warning(
                "Telegram rejected parse_mode=%s on chunk %d/%d (%s). Retrying as plain text.",
                parse_mode,
                idx,
                len(chunks),
                resp.text[:200],
            )
            payload.pop("parse_mode", None)
            resp = requests.post(url, json=payload, timeout=timeout_sec)

        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error: {data}")
        responses.append(data)

    return responses


def send_test_message(bot_token: str, chat_id: str) -> list[dict]:
    """Send a quick connectivity test message to Telegram."""
    bot_token = (bot_token or "").strip()
    chat_id = (chat_id or "").strip()
    msg = (
        "<b>✅ Channel Reporter — Test kết nối Telegram thành công!</b>\n"
        "• Trạng thái bot: <code>OK</code>\n"
        "• 3 kênh theo dõi: Trạm Ăn, Mê Phim, Chiến Thần Beta\n"
        "• Lịch gửi báo cáo: <b>20:00 hằng ngày</b>"
    )
    return send_telegram_message(bot_token=bot_token, chat_id=chat_id, text=msg, parse_mode="HTML")
