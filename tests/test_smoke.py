"""Smoke tests for channel_reporter (CSV parser, SQLite 24h/7d growth, fallback report, Telegram chunking)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.config import AppSettings, ChannelConfig
from src.gemini_analyzer import MAX_REPORT_CHARS, build_fallback_report
from src.storage import HistoryStore
from src.telegram_sender import split_message
from src.tiktok_api_fetcher import fetch_tiktok_api_stats, normalize_tiktok_api_response
from src.tiktok_auto_export import export_channel_tiktok_csv, get_profile_dir
from src.tiktok_auto_sync import load_last_updated_metadata, save_last_updated_metadata
from src.tiktok_csv_parser import fetch_tiktok_channel_stats, parse_tiktok_csv_file


class ChannelReporterSmokeTests(unittest.TestCase):
    def test_tiktok_csv_parser_english_and_vietnamese(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "tram_an_2026.csv"
            csv_path.write_text(
                "Tiêu đề,Lượt xem,Lượt thích,Bình luận,Lượt chia sẻ,Tỷ lệ xem hết video,Thời gian xem trung bình\n"
                "Bún bò Huế 35k,12.5K,850,42,30,38.5%,14.2s\n"
                "Review bánh mì chảo,4200,210,12,5,19.2%,0:08\n",
                encoding="utf-8-sig",
            )
            res = parse_tiktok_csv_file(csv_path)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["metrics"]["views"], 16700)
            self.assertEqual(res["metrics"]["likes"], 1060)
            self.assertEqual(res["metrics"]["worst_retention_video_title"], "Review bánh mì chảo")
            self.assertEqual(res["metrics"]["worst_retention_pct"], 19.2)

    def test_storage_24h_and_7d_growth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(Path(tmp) / "history.db")
            store.save_snapshot("2026-12-19", "tram_an", "youtube", {"views": 10000, "subscribers": 500, "avg_retention_pct": 40.0})
            store.save_snapshot("2026-12-25", "tram_an", "youtube", {"views": 15000, "subscribers": 620, "avg_retention_pct": 42.5})

            growth = store.get_growth_comparison(
                channel_slug="tram_an",
                platform="youtube",
                current_metrics={"views": 16500, "subscribers": 650, "avg_retention_pct": 44.0},
                reference_date="2026-12-26",
            )
            self.assertEqual(growth["delta_24h"]["views_diff"], 1500)
            self.assertEqual(growth["delta_24h"]["subscribers_diff"], 30)
            self.assertEqual(growth["delta_7d"]["views_diff"], 6500)
            self.assertEqual(growth["delta_7d"]["retention_diff_pp"], 4.0)

    def test_telegram_chunking(self) -> None:
        long_text = "\n".join([f"Dòng dữ liệu số {i}: " + ("x" * 80) for i in range(80)])
        chunks = split_message(long_text, max_len=1000)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), 1000)

    def test_fallback_report_under_limit(self) -> None:
        payload = {
            "date": "2026-12-26",
            "channels": [
                {
                    "slug": "tram_an",
                    "name": "Trạm Ăn",
                    "niche": "Food Review",
                    "youtube": {"status": "skipped", "reason": "Chưa có token OAuth"},
                    "tiktok": {
                        "status": "ok",
                        "metrics": {
                            "views": 16700,
                            "avg_retention_pct": 28.85,
                            "worst_retention_video_title": "Review bánh mì chảo",
                            "worst_retention_pct": 19.2,
                        },
                        "growth": {"delta_24h": None, "delta_7d": None},
                    },
                }
            ],
        }
        report = build_fallback_report(payload)
        self.assertLessEqual(len(report), MAX_REPORT_CHARS)
        self.assertIn("Trạm Ăn", report)
        self.assertIn("19.2%", report)

    def test_tiktok_auto_export_skips_gracefully_without_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ch = ChannelConfig(
                slug="tram_an",
                name="Trạm Ăn",
                niche="Food Review",
                tiktok_csv_dir=tmp_path / "inbox",
            )
            profile_dir = get_profile_dir(ch, tokens_dir=tmp_path / "tokens")
            self.assertEqual(profile_dir.name, "tiktok_profile_tram_an")
            res = export_channel_tiktok_csv(ch, tokens_dir=tmp_path / "tokens")
            self.assertEqual(res["status"], "skipped")
            self.assertIn("--login --channel tram_an", res["reason"])

    def test_tiktok_last_updated_metadata_and_display(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inbox_dir = tmp_path / "tram_an"
            inbox_dir.mkdir(parents=True)
            (inbox_dir / "latest_tiktok_studio.csv").write_text(
                "Video title,Video views,Likes,Comments,Shares,Watched full video\n"
                "Pho bo,5000,300,15,10,32.5%\n",
                encoding="utf-8-sig",
            )
            meta_path = tmp_path / "last_updated.json"
            save_last_updated_metadata({"tram_an": "2026-12-26 10:15"}, path=meta_path)
            loaded = load_last_updated_metadata(meta_path)
            self.assertEqual(loaded["tram_an"], "2026-12-26 10:15")

            ch = ChannelConfig(
                slug="tram_an",
                name="Trạm Ăn",
                niche="Food Review",
                tiktok_csv_dir=inbox_dir,
            )
            tt_res = fetch_tiktok_channel_stats(ch, metadata_path=meta_path)
            self.assertEqual(tt_res["status"], "ok")
            self.assertEqual(tt_res["last_updated_display"], "26/12/2026 10:15")

            report = build_fallback_report(
                {
                    "date": "2026-12-26",
                    "channels": [
                        {
                            "slug": "tram_an",
                            "name": "Trạm Ăn",
                            "niche": "Food Review",
                            "youtube": {"status": "skipped", "reason": "no token"},
                            "tiktok": {**tt_res, "growth": {"delta_24h": None, "delta_7d": None}},
                        }
                    ],
                }
            )
            self.assertIn("TikTok (cập nhật gần nhất: 26/12/2026 10:15)", report)

    def test_tiktok_display_api_skip_and_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ch = ChannelConfig(
                slug="tram_an",
                name="Trạm Ăn",
                niche="Food Review",
                tiktok_token_path=tmp_path / "tiktok_token_tram_an.json",
                tiktok_csv_dir=tmp_path / "inbox",
            )
            dummy_settings = AppSettings(
                gemini_api_key="",
                gemini_model="gemini-3.5-flash-lite",
                tg_bot_token="",
                tg_chat_id="",
                tiktok_client_key="k",
                tiktok_client_secret="s",
                tiktok_redirect_uri="http://localhost:8765/callback",
                db_path=tmp_path / "history.db",
                tokens_dir=tmp_path,
                yt_client_secret_path=tmp_path / "client_secret.json",
                timezone="Asia/Ho_Chi_Minh",
            )
            skipped = fetch_tiktok_api_stats(ch, dummy_settings)
            self.assertEqual(skipped["status"], "skipped")

            normalized = normalize_tiktok_api_response(
                channel=ch,
                user_info={
                    "display_name": "Trạm Ăn",
                    "username": "tram.an404",
                    "follower_count": 12400,
                    "likes_count": 89000,
                    "video_count": 45,
                },
                raw_videos=[
                    {"id": "v1", "title": "Bún bò Huế", "view_count": 15000, "like_count": 1200, "comment_count": 40, "share_count": 25},
                    {"id": "v2", "title": "Cơm tấm", "view_count": 3200, "like_count": 180, "comment_count": 8, "share_count": 4},
                ],
            )
            self.assertEqual(normalized["status"], "ok")
            self.assertEqual(normalized["metrics"]["views"], 18200)
            self.assertEqual(normalized["metrics"]["subscribers"], 12400)
            self.assertEqual(normalized["metrics"]["top_video_title"], "Bún bò Huế")

    def test_tiktok_pkce_hex_digest(self) -> None:
        import hashlib
        import re
        from auth_tiktok import _make_pkce_pair

        verifier, challenge = _make_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertLessEqual(len(verifier), 128)
        self.assertRegex(verifier, r"^[A-Za-z0-9\-._~]+$")
        self.assertEqual(challenge, hashlib.sha256(verifier.encode("utf-8")).hexdigest())
        self.assertRegex(challenge, r"^[0-9a-f]{64}$")

    def test_tiktok_api_401_refresh_nested_data_and_basic_fallback(self) -> None:
        import json
        from unittest.mock import MagicMock, patch

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tok_path = tmp_path / "tiktok_token_tram_an.json"
            tok_path.write_text(
                json.dumps(
                    {
                        "data": {
                            "access_token": "old_token",
                            "refresh_token": "ref_123",
                            "expires_at": 9999999999,
                        }
                    }
                ),
                encoding="utf-8",
            )
            ch = ChannelConfig(
                slug="tram_an",
                name="Trạm Ăn",
                niche="Food Review",
                tiktok_token_path=tok_path,
                tiktok_csv_dir=tmp_path / "inbox",
            )
            settings = AppSettings(
                gemini_api_key="",
                gemini_model="gemini-3.5-flash-lite",
                tg_bot_token="",
                tg_chat_id="",
                tiktok_client_key="ck",
                tiktok_client_secret="cs",
                tiktok_redirect_uri="http://localhost:8765/callback",
                db_path=tmp_path / "history.db",
                tokens_dir=tmp_path,
                yt_client_secret_path=tmp_path / "client_secret.json",
                timezone="Asia/Ho_Chi_Minh",
            )

            resp_401 = MagicMock(status_code=401, ok=False)
            resp_401.json.return_value = {
                "error": {
                    "code": "scope_not_authorized",
                    "message": "The user did not authorize user.info.stats",
                    "log_id": "20261226ABC",
                }
            }

            resp_refresh = MagicMock(status_code=200, ok=True)
            resp_refresh.json.return_value = {
                "data": {
                    "access_token": "new_token_xyz",
                    "refresh_token": "ref_456",
                    "expires_in": 86400,
                }
            }

            resp_basic_ok = MagicMock(status_code=200, ok=True)
            resp_basic_ok.json.return_value = {
                "data": {"user": {"open_id": "oid_1", "display_name": "Trạm Ăn Official"}},
                "error": {"code": "ok", "message": ""},
            }

            seen_auth_headers: list[str] = []

            def fake_get(url, params=None, headers=None, timeout=20):
                seen_auth_headers.append(headers["Authorization"])
                if params and params.get("fields") == "open_id,display_name":
                    return resp_basic_ok
                return resp_401

            with patch("requests.get", side_effect=fake_get), patch("requests.post", return_value=resp_refresh):
                res = fetch_tiktok_api_stats(ch, settings)

            # First call used old_token, retry & basic fallback used refreshed new_token_xyz
            self.assertEqual(seen_auth_headers[0], "Bearer old_token")
            self.assertEqual(seen_auth_headers[1], "Bearer new_token_xyz")
            self.assertEqual(seen_auth_headers[2], "Bearer new_token_xyz")
            self.assertEqual(res["status"], "skipped")
            self.assertTrue(res["auth_ok"])
            self.assertIn("Trạm Ăn Official", res["reason"])
            self.assertIn("chưa có stats", res["reason"])

    def test_telegram_commands_auth_and_csv_fallback(self) -> None:
        from unittest.mock import patch
        from main import fetch_tiktok_with_csv_fallback
        from src.telegram_commands import handle_command, parse_command

        self.assertEqual(parse_command("/stats@MyBot tram_an"), ("/stats", ["tram_an"]))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inbox_dir = tmp_path / "tram_an"
            inbox_dir.mkdir(parents=True)
            (inbox_dir / "latest_tiktok_studio.csv").write_text(
                "Video title,Video views,Likes,Comments,Shares,Watched full video\n"
                "Bánh xèo miền Tây,9500,620,28,14,41.0%\n",
                encoding="utf-8-sig",
            )
            ch = ChannelConfig(
                slug="tram_an",
                name="Trạm Ăn",
                niche="Food Review",
                youtube_token_path=tmp_path / "missing_yt.json",
                tiktok_token_path=tmp_path / "missing_tt.json",
                tiktok_csv_dir=inbox_dir,
            )
            settings = AppSettings(
                gemini_api_key="",
                gemini_model="gemini-3.5-flash-lite",
                tg_bot_token="bot_tok",
                tg_chat_id="123456789",
                tiktok_client_key="",
                tiktok_client_secret="",
                tiktok_redirect_uri="http://localhost:8765/callback",
                db_path=tmp_path / "history.db",
                tokens_dir=tmp_path,
                yt_client_secret_path=tmp_path / "client_secret.json",
                timezone="Asia/Ho_Chi_Minh",
            )

            # Unauthorized chat_id MUST be rejected
            self.assertIsNone(handle_command("/status", chat_id="999999", settings=settings, channels=[ch]))

            # Authorized /status works
            status_msg = handle_command("/status", chat_id="123456789", settings=settings, channels=[ch])
            self.assertIsNotNone(status_msg)
            self.assertIn("TRẠNG THÁI HỆ THỐNG", status_msg)
            self.assertIn("Trạm Ăn", status_msg)

            # API error/scope_not_authorized falls back to latest CSV
            with patch(
                "main.fetch_tiktok_api_stats",
                return_value={"status": "skipped", "auth_ok": True, "reason": "scope_not_authorized"},
            ):
                tt_res = fetch_tiktok_with_csv_fallback(ch, settings)
            self.assertEqual(tt_res["status"], "ok")
            self.assertEqual(tt_res["metrics"]["views"], 9500)

            # Authorized /tt command renders TikTok CSV stats + timestamp
            tt_msg = handle_command("/tt tram_an", chat_id="123456789", settings=settings, channels=[ch])
            self.assertIsNotNone(tt_msg)
            self.assertIn("9,500", tt_msg)
            self.assertIn("cập nhật gần nhất:", tt_msg)

    def test_git_sync_runs_pull_rebase_autostash_before_push(self) -> None:
        from subprocess import CompletedProcess
        from unittest.mock import patch
        from src.tiktok_auto_sync import git_sync_tiktok_inbox

        calls: list[list[str]] = []

        def fake_run_git(args: list[str], cwd: Path) -> CompletedProcess[str]:
            calls.append(args)
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return CompletedProcess(args, 0, stdout=str(cwd), stderr="")
            if args[:2] == ["diff", "--cached"]:
                # returncode=1 means there ARE staged changes
                return CompletedProcess(args, 1, stdout="", stderr="")
            return CompletedProcess(args, 0, stdout="ok", stderr="")

        with patch("src.tiktok_auto_sync._run_git", side_effect=fake_run_git):
            res = git_sync_tiktok_inbox()

        self.assertEqual(res["status"], "pushed")
        pull_idx = calls.index(["pull", "--rebase", "--autostash"])
        push_idx = calls.index(["push"])
        self.assertLess(pull_idx, push_idx)

    def test_youtube_views_fallback_from_videos_in_stats_and_yt_modes(self) -> None:
        from main import format_raw_stats_message

        payload = {
            "date": "2026-12-26",
            "channels": [
                {
                    "slug": "tram_an",
                    "name": "Trạm Ăn",
                    "niche": "Food Review",
                    "youtube": {
                        "status": "ok",
                        "metrics": {
                            "views": 0,  # Simulate lagging channel-level rollup
                            "channel_views_total": 0,
                            "subscribers": 12,
                            "top_video_title": "Bún bò 541",
                            "top_video_views": 541,
                        },
                        "videos": [
                            {"video_id": "a", "title": "Bún bò 541", "views": 541},
                            {"video_id": "b", "title": "Test 1", "views": 1},
                            {"video_id": "c", "title": "Phở 277", "views": 277},
                        ],
                        "growth": {"delta_24h": None, "delta_7d": None},
                    },
                    "tiktok": {"status": "skipped", "reason": "no csv"},
                },
                {
                    "slug": "chien_than_beta",
                    "name": "Chiến Thần Beta",
                    "niche": "Gaming / FPS - Delta Force",
                    "youtube": {
                        "status": "ok",
                        "metrics": {
                            "views": 12500,
                            "channel_views_total": 12500,
                            "recent_videos_views": 819,
                            "subscribers": 340,
                            "views_7d_analytics": 900,
                        },
                        "videos": [{"video_id": "d", "title": "Delta Force", "views": 819}],
                        "growth": {"delta_24h": None, "delta_7d": None},
                    },
                    "tiktok": {"status": "skipped", "reason": "no csv"},
                },
            ],
        }

        for mode in ("yt", "stats"):
            rendered = format_raw_stats_message(payload, mode=mode)
            self.assertIn("819", rendered)
            self.assertNotIn("<code>0</code> views", rendered)
            self.assertIn("Tổng tích lũy: <code>12,500</code> views", rendered)
            self.assertIn("video gần nhất: <code>819</code>", rendered)
            self.assertIn("7d YT Analytics: <code>900</code>", rendered)

    def test_tiktok_auto_sync_expired_session_graceful_and_csv_parsed_into_reports(self) -> None:
        from unittest.mock import patch
        from main import format_raw_stats_message
        from src.tiktok_auto_sync import sync_all_channels

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inbox_dir = tmp_path / "me_phim"
            inbox_dir.mkdir(parents=True)
            (inbox_dir / "latest_tiktok_studio.csv").write_text(
                "Tiêu đề,Lượt xem,Lượt thích,Bình luận,Lượt chia sẻ,Tỷ lệ xem hết video\n"
                "AI Short Film Ep 1,8400,520,31,19,44.5%\n",
                encoding="utf-8-sig",
            )
            ch = ChannelConfig(
                slug="me_phim",
                name="Mê Phim",
                niche="AI Short Films",
                tiktok_csv_dir=inbox_dir,
            )

            meta_path = tmp_path / "last_updated.json"
            # Mark existing CSV as already synced so sync_all_channels attempts Playwright refresh
            save_last_updated_metadata({"me_phim": "2099-12-31 23:59"}, path=meta_path)

            with patch(
                "src.tiktok_auto_sync.export_channel_tiktok_csv",
                return_value={"status": "expired", "channel": "me_phim", "reason": "Session hết hạn"},
            ):
                sync_res = sync_all_channels(
                    channels=[ch],
                    headless=True,
                    push_git=False,
                    state_path=tmp_path / "rl.json",
                    metadata_path=meta_path,
                )

            self.assertEqual(sync_res["exports"][0]["status"], "expired")

            tt_res = fetch_tiktok_channel_stats(ch)
            self.assertEqual(tt_res["status"], "ok")
            self.assertEqual(tt_res["metrics"]["views"], 8400)
            self.assertIsNotNone(tt_res["last_updated_display"])

            for mode in ("stats", "tt"):
                msg = format_raw_stats_message(
                    {
                        "date": "2026-12-26",
                        "channels": [
                            {
                                "slug": "me_phim",
                                "name": "Mê Phim",
                                "niche": "AI Short Films",
                                "youtube": {"status": "skipped", "reason": "skip"},
                                "tiktok": {**tt_res, "growth": {"delta_24h": None, "delta_7d": None}},
                            }
                        ],
                    },
                    mode=mode,
                )
                self.assertIn("8,400", msg)
                self.assertIn("cập nhật gần nhất:", msg)

    def test_manual_csv_and_daily_rate_limit_circuit_breaker(self) -> None:
        from unittest.mock import patch
        from src.tiktok_auto_sync import (
            is_channel_rate_limited_today,
            sync_all_channels,
            sync_manual_csvs,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inbox_1 = tmp_path / "tram_an"
            inbox_2 = tmp_path / "me_phim"
            inbox_1.mkdir()
            inbox_2.mkdir()
            (inbox_1 / "manual_export.csv").write_text(
                "Video title,Video views,Likes,Comments,Shares\nTest,1200,50,2,1\n",
                encoding="utf-8-sig",
            )
            meta_path = tmp_path / "last_updated.json"
            state_path = tmp_path / "rate_limit_state.json"

            ch1 = ChannelConfig(slug="tram_an", name="Trạm Ăn", niche="Food", tiktok_csv_dir=inbox_1)
            ch2 = ChannelConfig(slug="me_phim", name="Mê Phim", niche="AI", tiktok_csv_dir=inbox_2)

            # 1. --manual-csv updates metadata & pushes Git without ever calling Playwright
            with (
                patch("src.tiktok_auto_sync.export_channel_tiktok_csv") as mock_pw,
                patch("src.tiktok_auto_sync.git_sync_tiktok_inbox", return_value={"status": "pushed"}) as mock_git,
            ):
                res_manual = sync_manual_csvs(channels=[ch1, ch2], push_git=True, metadata_path=meta_path)
            mock_pw.assert_not_called()
            mock_git.assert_called_once()
            self.assertIn("tram_an", res_manual["updated"])

            # 2. First rate-limit marks ch2 blocked for today; second run skips Playwright completely
            with (
                patch(
                    "src.tiktok_auto_sync.export_channel_tiktok_csv",
                    return_value={"status": "rate_limited", "channel": "me_phim", "reason": "HTTP 429"},
                ) as mock_pw_rl,
                patch("src.tiktok_auto_sync.time.sleep") as mock_sleep,
            ):
                sync_all_channels(
                    channels=[ch2],
                    push_git=False,
                    state_path=state_path,
                    metadata_path=meta_path,
                )
            mock_pw_rl.assert_called_once()
            mock_sleep.assert_not_called()

            # Second run same day must NOT call Playwright for ch2
            with patch("src.tiktok_auto_sync.export_channel_tiktok_csv") as mock_pw_second:
                second_res = sync_all_channels(
                    channels=[ch2],
                    push_git=False,
                    state_path=state_path,
                    metadata_path=meta_path,
                )
            mock_pw_second.assert_not_called()
            self.assertEqual(second_res["exports"][0]["status"], "rate_limited_today")
            self.assertIsNotNone(is_channel_rate_limited_today("me_phim", second_res["exports"][0]["reason"][:0] or __import__("src.tiktok_auto_sync").tiktok_auto_sync._today_str("Asia/Ho_Chi_Minh"), state_path=state_path))

    def test_clean_reports_omit_missing_tiktok_csv_warnings(self) -> None:
        from main import format_raw_stats_message

        payload = {
            "date": "2026-12-26",
            "channels": [
                {
                    "slug": "tram_an",
                    "name": "Trạm Ăn",
                    "niche": "Food Review",
                    "youtube": {
                        "status": "ok",
                        "metrics": {"views": 541, "channel_views_total": 0, "recent_videos_views": 541, "subscribers": 10},
                        "videos": [{"video_id": "v1", "title": "Bún bò", "views": 541}],
                        "growth": {"delta_24h": None, "delta_7d": None},
                    },
                    "tiktok": {"status": "skipped", "silent": True, "reason": "Chưa có stats từ TikTok API"},
                },
                {
                    "slug": "me_phim",
                    "name": "Mê Phim",
                    "niche": "AI Short Films",
                    "youtube": {
                        "status": "ok",
                        "metrics": {"views": 277, "channel_views_total": 277, "recent_videos_views": 277, "subscribers": 5},
                        "videos": [{"video_id": "v2", "title": "Short AI", "views": 277}],
                        "growth": {"delta_24h": None, "delta_7d": None},
                    },
                    "tiktok": {
                        "status": "skipped",
                        "auth_ok": True,
                        "account_name": "Mê Phim Official",
                        "reason": "Auth OK (Mê Phim Official) — chưa có stats API",
                    },
                },
            ],
        }

        stats_msg = format_raw_stats_message(payload, mode="stats")
        self.assertNotIn("CSV", stats_msg)
        self.assertIn("Auth OK (<i>Mê Phim Official</i>)", stats_msg)

        tt_msg = format_raw_stats_message(payload, mode="tt")
        self.assertNotIn("CSV", tt_msg)
        self.assertIn("Chưa có stats từ TikTok API", tt_msg)

        fallback_msg = build_fallback_report(payload)
        self.assertNotIn("CSV", fallback_msg)
        self.assertIn("Auth OK (Mê Phim Official)", fallback_msg)

    def test_thich_su_viet_config_yt_format_split_and_tiktok_pending_slot(self) -> None:
        from main import fetch_tiktok_with_csv_fallback, format_raw_stats_message
        from src.config import load_channels
        from src.yt_fetcher import (
            build_youtube_format_breakdown,
            classify_youtube_format,
            parse_iso8601_duration_sec,
        )

        # 1. Verify channels.json preserves 3 old channels + adds thich_su_viet cleanly
        channels = load_channels()
        by_slug = {c.slug: c for c in channels}
        for slug in ("tram_an", "me_phim", "chien_than_beta", "thich_su_viet"):
            self.assertIn(slug, by_slug)

        tsv = by_slug["thich_su_viet"]
        self.assertEqual(tsv.name, "Thích Sử Việt")
        self.assertEqual(tsv.youtube_handle, "@ThíchSửViệt-Official")
        self.assertEqual(tsv.youtube_title_suffix, " | Thích Sử Việt")
        self.assertEqual(tsv.tiktok_slot, "thich_su_viet_tiktok")
        self.assertEqual(tsv.tiktok_display_name, "Thích Sử Việt")
        self.assertEqual(tsv.tiktok_handle, "thichsuvietofficial")
        self.assertEqual(tsv.tiktok_caption_suffix, "")
        self.assertEqual(tsv.tiktok_status, "pending_auth")
        self.assertEqual(tsv.youtube_token_path.name, "token_thich_su_viet.json")
        self.assertNotEqual(tsv.youtube_token_path, by_slug["tram_an"].youtube_token_path)

        # 2. Verify ISO-8601 duration parsing & 16:9 long_form vs 9:16 shorts split
        self.assertEqual(parse_iso8601_duration_sec("PT45S"), 45)
        self.assertEqual(parse_iso8601_duration_sec("PT8M15S"), 495)
        self.assertEqual(classify_youtube_format(45, title="Trận Bạch Đằng #shorts"), "shorts")
        self.assertEqual(classify_youtube_format(495, title="Trận Bạch Đằng | Thích Sử Việt"), "long_form")

        breakdown = build_youtube_format_breakdown(
            [
                {"video_id": "lf1", "title": "Bạch Đằng 938 | Thích Sử Việt", "duration_sec": 495, "views": 1200, "likes": 80, "comments": 10, "avg_retention_pct": 48.0},
                {"video_id": "sh1", "title": "Bí ẩn Ngô Quyền #shorts", "duration_sec": 45, "views": 3400, "likes": 210, "comments": 15, "avg_retention_pct": 72.5},
            ]
        )
        self.assertEqual(breakdown["long_form"]["aspect_ratio"], "16:9")
        self.assertEqual(breakdown["long_form"]["video_count"], 1)
        self.assertEqual(breakdown["long_form"]["views"], 1200)
        self.assertEqual(breakdown["shorts"]["aspect_ratio"], "9:16")
        self.assertEqual(breakdown["shorts"]["video_count"], 1)
        self.assertEqual(breakdown["shorts"]["views"], 3400)

        # 3. Verify TikTok slot returns pending_auth with explicit None (null) metrics (no fake stats)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tsv_isolated = ChannelConfig(
                slug="thich_su_viet",
                name="Thích Sử Việt",
                niche="History / Lịch Sử Việt Nam",
                youtube_handle="@ThíchSửViệt-Official",
                youtube_title_suffix=" | Thích Sử Việt",
                split_youtube_formats=True,
                tiktok_slot="thich_su_viet_tiktok",
                tiktok_display_name="Thích Sử Việt",
                tiktok_handle="thichsuvietofficial",
                tiktok_caption_suffix="",
                tiktok_status="pending_auth",
                youtube_token_path=tmp_path / "token_thich_su_viet.json",
                tiktok_token_path=tmp_path / "tiktok_token_thich_su_viet.json",
                tiktok_csv_dir=tmp_path / "inbox_tsv",
            )
            dummy_settings = AppSettings(
                gemini_api_key="",
                gemini_model="gemini-3.5-flash-lite",
                tg_bot_token="",
                tg_chat_id="",
                tiktok_client_key="",
                tiktok_client_secret="",
                tiktok_redirect_uri="http://localhost:8765/callback",
                db_path=tmp_path / "history.db",
                tokens_dir=tmp_path,
                yt_client_secret_path=tmp_path / "client_secret.json",
                timezone="Asia/Ho_Chi_Minh",
            )
            tt_slot_res = fetch_tiktok_with_csv_fallback(tsv_isolated, dummy_settings)
            self.assertEqual(tt_slot_res["status"], "pending_auth")
            self.assertEqual(tt_slot_res["slot"], "thich_su_viet_tiktok")
            self.assertEqual(tt_slot_res["handle"], "thichsuvietofficial")
            self.assertEqual(tt_slot_res["caption_suffix"], "")
            self.assertIsNone(tt_slot_res["metrics"]["views"])
            self.assertIsNone(tt_slot_res["metrics"]["subscribers"])

            payload = {
                "date": "2026-12-30",
                "channels": [
                    {
                        "slug": "thich_su_viet",
                        "name": "Thích Sử Việt",
                        "niche": "History / Lịch Sử Việt Nam",
                        "youtube": {
                            "status": "ok",
                            "metrics": {
                                "views": 4600,
                                "channel_views_total": 4600,
                                "recent_videos_views": 4600,
                                "subscribers": 150,
                                "format_breakdown": breakdown,
                            },
                            "videos": [],
                            "growth": {"delta_24h": None, "delta_7d": None},
                        },
                        "tiktok": tt_slot_res,
                    }
                ],
            }
            rendered_stats = format_raw_stats_message(payload, mode="stats")
            self.assertIn("16:9 Long-form: <code>1</code> video (<code>1,200</code> views)", rendered_stats)
            self.assertIn("9:16 Shorts: <code>1</code> video (<code>3,400</code> views)", rendered_stats)
            self.assertIn("@thichsuvietofficial", rendered_stats)
            self.assertIn("pending_auth", rendered_stats)
            self.assertIn("null", rendered_stats)

            rendered_fb = build_fallback_report(payload)
            self.assertIn("Thích Sử Việt", rendered_fb)
            self.assertIn("@thichsuvietofficial", rendered_fb)
            self.assertIn("pending_auth", rendered_fb)


if __name__ == "__main__":
    unittest.main()
