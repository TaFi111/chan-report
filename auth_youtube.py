#!/usr/bin/env python3
"""One-time OAuth 2.0 CLI to authorize YouTube channels and save tokens/token_<slug>.json."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from src.config import ChannelConfig, load_channels, load_settings
from src.yt_fetcher import YOUTUBE_SCOPES


def authorize_channel(channel: ChannelConfig, client_secret_path: Path, port: int = 0) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    if not client_secret_path.exists():
        raise FileNotFoundError(
            f"Không tìm thấy file OAuth client secret tại: {client_secret_path}\n"
            "Hãy tải file OAuth 2.0 Client ID (Desktop App) từ Google Cloud Console "
            "và lưu vào config/client_secret.json (hoặc đặt YT_CLIENT_SECRET_PATH trong .env)."
        )

    print(f"\n=== Đang xác thực YouTube cho kênh: {channel.name} ({channel.slug}) ===")
    print("Trình duyệt sẽ mở trang đăng nhập Google. Hãy chọn đúng tài khoản/Brand Account của kênh này.")

    flow = InstalledAppFlow.from_client_secrets_file(
        str(client_secret_path),
        scopes=YOUTUBE_SCOPES,
    )
    creds = flow.run_local_server(
        port=port,
        access_type="offline",
        prompt="consent",
    )

    channel.youtube_token_path.parent.mkdir(parents=True, exist_ok=True)
    channel.youtube_token_path.write_text(creds.to_json(), encoding="utf-8")

    # Verify which YouTube channel was actually authorized
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    resp = yt.channels().list(part="snippet", mine=True).execute()
    items = resp.get("items", [])
    if items:
        yt_title = items[0].get("snippet", {}).get("title", "Unknown")
        yt_id = items[0].get("id", "Unknown")
        print(f"Đã lưu token -> {channel.youtube_token_path}")
        print(f"Kênh YouTube xác thực thành công: {yt_title} (ID: {yt_id})")
    else:
        print(f"Đã lưu token -> {channel.youtube_token_path} (nhưng tài khoản này chưa có kênh YouTube).")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Chạy OAuth YouTube 1 lần cho từng kênh để sinh tokens/token_<slug>.json"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--channel",
        help="Slug của kênh cần xác thực (vd: tram_an, me_phim, chien_than_beta)",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="Chạy xác thực lần lượt cho tất cả các kênh trong config/channels.json",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Local port cho OAuth callback (mặc định: 0 = tự chọn port trống)",
    )
    args = parser.parse_args()

    settings = load_settings()
    channels = load_channels()
    by_slug = {c.slug: c for c in channels}

    if args.all:
        targets = [c for c in channels if c.enabled]
    else:
        if args.channel not in by_slug:
            print(
                f"Lỗi: không tìm thấy slug '{args.channel}'. Các slug hợp lệ: {', '.join(by_slug.keys())}",
                file=sys.stderr,
            )
            return 1
        targets = [by_slug[args.channel]]

    for ch in targets:
        try:
            authorize_channel(ch, settings.yt_client_secret_path, port=args.port)
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] Xác thực thất bại cho {ch.slug}: {exc}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
