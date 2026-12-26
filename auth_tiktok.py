#!/usr/bin/env python3
"""
One-time OAuth 2.0 CLI for TikTok Display API v2.
Opens the user's normal default web browser (NO Playwright) to authorize each channel
and saves tokens to tokens/tiktok_token_<slug>.json.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import secrets
import string
import sys
import time
import urllib.parse
import webbrowser
from typing import Any

from src.config import AppSettings, ChannelConfig, load_channels, load_settings
from src.tiktok_api_fetcher import (
    TIKTOK_TOKEN_URL,
    TIKTOK_USER_INFO_URL,
    USER_INFO_FIELDS,
    _save_token_data,
)

TIKTOK_AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_SCOPES = "user.info.basic,user.info.stats,video.list"


PKCE_ALPHABET = string.ascii_letters + string.digits + "-._~"


def _make_pkce_pair(length: int = 64) -> tuple[str, str]:
    """Generate TikTok v2 Desktop PKCE pair: verifier in [A-Za-z0-9-._~] (43-128) and lowercase hex SHA-256."""
    verifier = "".join(secrets.choice(PKCE_ALPHABET) for _ in range(length))
    challenge = hashlib.sha256(verifier.encode("utf-8")).hexdigest()
    return verifier, challenge


def _capture_oauth_code(redirect_uri: str, expected_state: str, timeout_sec: int = 180) -> str:
    parsed = urllib.parse.urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8765
    expected_path = parsed.path or "/callback"

    result: dict[str, str | None] = {"code": None, "error": None}

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            req = urllib.parse.urlparse(self.path)
            if req.path != expected_path:
                self.send_response(404)
                self.end_headers()
                return

            qs = urllib.parse.parse_qs(req.query)
            err = (qs.get("error") or [None])[0]
            err_desc = (qs.get("error_description") or [""])[0]
            state = (qs.get("state") or [None])[0]
            code = (qs.get("code") or [None])[0]

            if err:
                result["error"] = f"{err}: {err_desc}"
                body = f"<h3>Xác thực TikTok thất bại</h3><p>{err}: {err_desc}</p>"
            elif state != expected_state:
                result["error"] = "OAuth state mismatch"
                body = "<h3>Lỗi bảo mật: OAuth state không khớp.</h3>"
            elif not code:
                result["error"] = "Không nhận được authorization code từ TikTok."
                body = "<h3>Thiếu authorization code từ TikTok.</h3>"
            else:
                result["code"] = code
                body = "<h3>Đăng nhập TikTok Display API thành công!</h3><p>Bạn có thể đóng tab này và quay lại terminal.</p>"

            encoded = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer((host, port), CallbackHandler)
    server.timeout = 1.0
    deadline = time.time() + timeout_sec
    try:
        while time.time() < deadline and result["code"] is None and result["error"] is None:
            server.handle_request()
    finally:
        server.server_close()

    if result["error"]:
        raise RuntimeError(result["error"])
    if not result["code"]:
        raise TimeoutError(f"Quá thời gian chờ ({timeout_sec}s) xác thực TikTok OAuth.")
    return result["code"]


def authorize_tiktok_channel(channel: ChannelConfig, settings: AppSettings) -> None:
    import requests

    if not settings.tiktok_client_key or not settings.tiktok_client_secret:
        raise RuntimeError(
            "Thiếu TIKTOK_CLIENT_KEY hoặc TIKTOK_CLIENT_SECRET trong file .env.\n"
            "Hãy tạo app trên https://developers.tiktok.com/, bật sản phẩm 'Display API' "
            "và điền Client Key + Client Secret vào .env."
        )

    state = secrets.token_urlsafe(24)
    verifier, challenge = _make_pkce_pair()

    params = {
        "client_key": settings.tiktok_client_key,
        "scope": TIKTOK_SCOPES,
        "response_type": "code",
        "redirect_uri": settings.tiktok_redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    auth_url = f"{TIKTOK_AUTH_URL}?{urllib.parse.urlencode(params)}"

    print(f"\n=== Xác thực TikTok Display API cho kênh: {channel.name} ({channel.slug}) ===")
    print(f"Redirect URI đang lắng nghe: {settings.tiktok_redirect_uri}")
    print("Đang mở trình duyệt mặc định của bạn để cấp quyền TikTok...")
    print(f"Nếu trình duyệt không tự mở, hãy copy link sau:\n{auth_url}\n")
    webbrowser.open(auth_url)

    code = _capture_oauth_code(settings.tiktok_redirect_uri, expected_state=state)

    resp = requests.post(
        TIKTOK_TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": settings.tiktok_client_key,
            "client_secret": settings.tiktok_client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": settings.tiktok_redirect_uri,
            "code_verifier": verifier,
        },
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json()
    if "access_token" not in payload:
        raise RuntimeError(f"Đổi token TikTok thất bại: {payload}")

    now = int(time.time())
    token_data = {
        **payload,
        "obtained_at": now,
        "expires_at": now + int(payload.get("expires_in", 86400)),
        "refresh_expires_at": now + int(payload.get("refresh_expires_in", 31536000)),
    }
    _save_token_data(channel.tiktok_token_path, token_data)

    # Verify authenticated TikTok account
    u_resp = requests.get(
        TIKTOK_USER_INFO_URL,
        params={"fields": USER_INFO_FIELDS},
        headers={"Authorization": f"Bearer {token_data['access_token']}"},
        timeout=20,
    )
    if u_resp.ok:
        user = u_resp.json().get("data", {}).get("user", {})
        name = user.get("display_name") or user.get("username") or "Unknown"
        followers = user.get("follower_count", 0)
        print(f"Đã lưu token -> {channel.tiktok_token_path}")
        print(f"Tài khoản TikTok xác thực thành công: {name} ({followers:,} followers)")
    else:
        print(f"Đã lưu token -> {channel.tiktok_token_path}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Chạy OAuth TikTok Display API v2 1 lần cho từng kênh để sinh tokens/tiktok_token_<slug>.json"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--channel",
        help="Slug kênh cần xác thực (tram_an, me_phim, chien_than_beta)",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="Chạy xác thực lần lượt cho cả 3 kênh trong config/channels.json",
    )
    args = parser.parse_args()

    settings = load_settings()
    channels = [c for c in load_channels() if c.enabled]
    by_slug = {c.slug: c for c in channels}

    if args.all:
        targets = channels
    else:
        if args.channel not in by_slug:
            print(
                f"Lỗi: không tìm thấy slug '{args.channel}'. Hợp lệ: {', '.join(by_slug.keys())}",
                file=sys.stderr,
            )
            return 1
        targets = [by_slug[args.channel]]

    for ch in targets:
        try:
            authorize_tiktok_channel(ch, settings)
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] Xác thực TikTok thất bại cho {ch.slug}: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
