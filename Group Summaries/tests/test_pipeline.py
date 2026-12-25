import asyncio
import builtins
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import tornado.testing

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bot
import config.settings as settings
from execution import filter_university_messages as fm
from execution import message_store as ms
from execution import summarize_groups as sg
from execution import telegram_send_digest as tg
from execution import user_prefs as up
from execution import whatsapp_errors as we
from execution import whatsapp_fetch_messages as wf
from execution import whatsapp_neonize as wn
from orchestration import digest_pipeline as dp


class FilterTests(unittest.TestCase):
    def test_arabic_normalization_and_word_boundaries(self) -> None:
        groups = [
            {
                "group_id": "g1",
                "group_name": "Test Group",
                "messages": [
                    {
                        "msg_id": "m1",
                        "timestamp": "2026-11-23T10:00:00+03:00",
                        "sender": "A",
                        "text": "Summary is not available right now",
                        "reply_to": None,
                    },
                    {
                        "msg_id": "m2",
                        "timestamp": "2026-11-23T10:01:00+03:00",
                        "sender": "B",
                        "text": "Vize notları OBS sistemine girildi, yarın sınavlar var",
                        "reply_to": None,
                    },
                    {
                        "msg_id": "m3",
                        "timestamp": "2026-11-23T10:02:00+03:00",
                        "sender": "C",
                        "text": "اعلان هام من استاذ المادة حول موعد التَّخرُّج",
                        "reply_to": None,
                    },
                    {
                        "msg_id": "m4",
                        "timestamp": "2026-11-23T10:03:00+03:00",
                        "sender": "D",
                        "text": "Yaratımsal desenlere kadar sorumluyuz",
                        "reply_to": None,
                    },
                    {
                        "msg_id": "m5",
                        "timestamp": "2026-11-23T10:04:00+03:00",
                        "sender": "E",
                        "text": "BSG dersinin linki sizde açılıyor mu?",
                        "reply_to": None,
                    },
                    {
                        "msg_id": "m6",
                        "timestamp": "2026-11-23T18:29:00+03:00",
                        "sender": "F",
                        "text": "Inkılap_Vize_Sorulari_Sadece_Isaretli.pdf",
                        "reply_to": None,
                    },
                ],
            }
        ]
        res = fm.filter_messages(groups)
        kept_ids = [m["msg_id"] for m in res[0]["messages"]]
        self.assertNotIn("m1", kept_ids)
        self.assertEqual(kept_ids, ["m2", "m3", "m4", "m5", "m6"])

    def test_arabic_encryption_banner_filtered(self) -> None:
        self.assertTrue(
            wf._is_system_message(
                "الرسائل والمكالمات مشفرة تمامًا بين الطرفين."
            )
        )

    def test_custom_filter_keywords_merged(self) -> None:
        with mock.patch.object(settings, "FILTER_KEYWORDS", ["erasmus_custom_token"]):
            eff = settings.get_effective_keywords()
        self.assertIn("custom", eff)
        self.assertIn("erasmus_custom_token", eff["custom"])

        groups = [
            {
                "group_id": "g1",
                "group_name": "G1",
                "messages": [
                    {
                        "msg_id": "c1",
                        "timestamp": "2026-11-23T11:00:00+03:00",
                        "sender": "S",
                        "text": "Check erasmus_custom_token details",
                        "reply_to": None,
                    }
                ],
            }
        ]
        res = fm.filter_messages(groups, eff)
        self.assertEqual(res[0]["relevant_count"], 1)

    def test_reply_thread_context_preserved(self) -> None:
        extracted = [
            {
                "sender": "Ali",
                "text": "هل يوجد امتحان برمجة غداً؟",
                "timestamp": "2026-11-23T10:00:00+03:00",
                "quoted_text": "",
            },
            {
                "sender": "Omar",
                "text": "نعم الساعة 10 صباحاً",
                "timestamp": "2026-11-23T10:05:00+03:00",
                "quoted_text": "هل يوجد امتحان برمجة غداً؟",
            },
        ]
        norm = wf._normalise_messages(extracted, "TestGroup")
        self.assertIsNone(norm[0]["reply_to"])
        self.assertEqual(norm[1]["reply_to"], norm[0]["msg_id"])

        filtered = fm.filter_messages(
            [{"group_id": "g1", "group_name": "TestGroup", "messages": norm}]
        )
        self.assertEqual(filtered[0]["relevant_count"], 2)

    def test_time_window_filtering_and_per_group_since_last(self) -> None:
        now = datetime(2026, 11, 23, 18, 0, tzinfo=settings.LOCAL_TZ)
        groups = [
            {
                "group_id": "g1",
                "group_name": "G1",
                "messages": [
                    {
                        "msg_id": "old",
                        "timestamp": (now - timedelta(hours=30)).isoformat(),
                        "sender": "A",
                        "text": "امتحان قديم",
                    },
                    {
                        "msg_id": "naive_recent",
                        "timestamp": (now - timedelta(hours=2)).replace(tzinfo=None).isoformat(),
                        "sender": "B",
                        "text": "امتحان جديد",
                    },
                    {
                        "msg_id": "bad_ts",
                        "timestamp": "not-a-timestamp",
                        "sender": "C",
                        "text": "موعد محاضرة",
                    },
                ],
            }
        ]
        window_24h = {
            "mode": "24h",
            "start": (now - timedelta(hours=24)).isoformat(),
            "end": now.isoformat(),
        }
        kept = fm.filter_by_time_window(groups, window_24h)
        self.assertEqual([m["msg_id"] for m in kept[0]["messages"]], ["naive_recent", "bad_ts"])

        # Bypass with mode="all"
        kept_all = fm.filter_by_time_window(groups, {"mode": "all"})
        self.assertEqual(len(kept_all[0]["messages"]), 3)

        # Per-group since_last
        window_since = {
            "mode": "since_last",
            "start": (now - timedelta(hours=24)).isoformat(),
            "end": now.isoformat(),
            "per_group_start": {"g1": (now - timedelta(hours=1)).isoformat()},
        }
        kept_since = fm.filter_by_time_window(groups, window_since)
        self.assertEqual([m["msg_id"] for m in kept_since[0]["messages"]], ["bad_ts"])


class SummarizerAndFormatterTests(unittest.TestCase):
    def test_prompt_min_bullets_for_single_message(self) -> None:
        prompt = sg._build_prompt(
            {
                "group_name": "كلية التكنولوجيا",
                "messages": [
                    {"timestamp": "2026-11-23T12:00:00", "sender": "Ali", "text": "درس متلاب"}
                ],
            }
        )
        self.assertIn("الحد الأدنى للنقاط التلخيصية: 1 نقطة", prompt)
        self.assertIn("من 1 إلى 12 نقطة تلخيصية", prompt)

    def test_json_parsing_and_fallback(self) -> None:
        fenced = '```json\n{"summary_bullets": ["نقطة 1"], "announcements": [], "action_items": []}\n```'
        parsed = sg._parse_llm_json(fenced)
        self.assertEqual(parsed["summary_bullets"], ["نقطة 1"])

        noisy = 'إليك الملخص:\n{"summary_bullets": ["نقطة 2"], "announcements": [], "action_items": []}\nبالتوفيق'
        parsed2 = sg._parse_llm_json(noisy)
        self.assertEqual(parsed2["summary_bullets"], ["نقطة 2"])

        fallback = sg._fallback_lines_result("- نقطة أولى\n• نقطة ثانية")
        self.assertEqual(fallback["summary_bullets"], ["نقطة أولى", "نقطة ثانية"])

    def test_arabic_rtl_formatting_and_chunking(self) -> None:
        header = tg._format_header(
            [{"stats": {"relevant_msgs": 3}}, {"stats": {"relevant_msgs": 2}}]
        )
        self.assertIn("ملخص مجموعات جامعة الفرات", header)
        self.assertTrue(header.lstrip("<blockquote>").startswith("\u200F"))

        body = tg._format_digest(
            {
                "group_name": "المجموعة العامة",
                "stats": {"relevant_msgs": 2, "senders": 2},
                "summary_bullets": ["اتصل على +90 538 123 45 67 بخصوص التومر"],
                "announcements": [
                    {"title": "إعلان مهم", "date": "2026-11-24", "details": "تفاصيل الإعلان"}
                ],
                "action_items": ["تقديم الطلب"],
            }
        )
        self.assertNotIn("+90 538 123 45 67", body)
        self.assertIn("[redacted]", body)
        self.assertIn("📝 <b>الملخص:</b>", body)
        self.assertIn("📢 <b>الإعلانات والمواعيد:</b>", body)
        self.assertIn("⚡ <b>المطلوب منك:</b>", body)
        self.assertEqual(body.count("<blockquote>"), body.count("</blockquote>"))

        chunks = tg._chunk_text("line\n" * 200, 100)
        self.assertTrue(all(len(c) <= 100 for c in chunks))


class BotAndStorageTests(unittest.TestCase):
    def test_parse_args(self) -> None:
        self.assertEqual(bot._parse_args([]), {"time_window": "24h"})
        self.assertEqual(bot._parse_args(["48h"]), {"time_window": "48h"})
        self.assertEqual(bot._parse_args(["since_last"]), {"time_window": "since_last"})
        self.assertEqual(bot._parse_args(["all"]), {"time_window": "all"})
        custom = bot._parse_args(["2026-11-20", "08:00", "->", "2026-11-23", "18:00"])
        self.assertEqual(custom["time_window"], "custom")
        self.assertEqual(custom["start_time"], "2026-11-20T08:00:00")

    def test_authorization_matrix(self) -> None:
        with mock.patch.object(bot, "TELEGRAM_ALLOWED_CHAT_IDS", []), mock.patch.object(
            bot, "REQUIRE_ALLOWED_CHAT_IDS", False
        ):
            self.assertTrue(bot._is_authorized("123"))

        with mock.patch.object(bot, "TELEGRAM_ALLOWED_CHAT_IDS", []), mock.patch.object(
            bot, "REQUIRE_ALLOWED_CHAT_IDS", True
        ):
            self.assertFalse(bot._is_authorized("123"))

        with mock.patch.object(bot, "TELEGRAM_ALLOWED_CHAT_IDS", ["777"]), mock.patch.object(
            bot, "REQUIRE_ALLOWED_CHAT_IDS", True
        ):
            self.assertTrue(bot._is_authorized("777"))
            self.assertFalse(bot._is_authorized("888"))

    def test_cleanup_old_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            msgs_dir = Path(tmp) / "messages"
            dig_dir = Path(tmp) / "digests"
            msgs_dir.mkdir()
            dig_dir.mkdir()

            old_file = msgs_dir / "old.json"
            new_file = dig_dir / "new.json"
            old_file.write_text("{}", encoding="utf-8")
            new_file.write_text("{}", encoding="utf-8")

            old_mtime = (datetime.now() - timedelta(days=40)).timestamp()
            os.utime(old_file, (old_mtime, old_mtime))

            removed = ms.cleanup_old_files(30, messages_dir=msgs_dir, digests_dir=dig_dir)
            self.assertEqual(removed, 1)
            self.assertFalse(old_file.exists())
            self.assertTrue(new_file.exists())

    def test_resolve_time_window_all_and_since_last(self) -> None:
        all_w = dp._resolve_time_window({"time_window": "all"})
        self.assertEqual(all_w["mode"], "all")

        with mock.patch.object(
            dp, "get_last_processed", side_effect=lambda gid: "2026-11-22T12:00:00+03:00"
        ):
            sl_w = dp._resolve_time_window(
                {
                    "time_window": "since_last",
                    "groups_scope": "list",
                    "groups_list": ["G1"],
                }
            )
            self.assertEqual(sl_w["per_group_start"]["G1"], "2026-11-22T12:00:00+03:00")

    def test_azure_docker_files_and_local_env_intact(self) -> None:
        entrypoint_bytes = (PROJECT_ROOT / "entrypoint.sh").read_bytes()
        azure_setup_bytes = (PROJECT_ROOT / "deploy" / "azure_setup.sh").read_bytes()
        self.assertNotIn(b"\r", entrypoint_bytes)
        self.assertNotIn(b"\r", azure_setup_bytes)

        self.assertTrue((PROJECT_ROOT / "Dockerfile").exists())
        self.assertTrue((PROJECT_ROOT / "docker-compose.yml").exists())
        self.assertTrue((PROJECT_ROOT / "deploy" / "AZURE_DEPLOY.md").exists())
        self.assertFalse((PROJECT_ROOT / "start_hf.sh").exists())

        compose_text = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("127.0.0.1:7860:7860", compose_text)
        self.assertIn("shm_size:", compose_text)
        self.assertIn("AUTO_SYNC_FREELLMAPI_KEY", compose_text)

        env_text = (PROJECT_ROOT / ".env").read_text(encoding="utf-8")
        self.assertIn("http://127.0.0.1:31415/v1", env_text)
        self.assertNotIn("SELENIUM_HEADLESS=true", env_text)

        req_azure = (PROJECT_ROOT / "requirements-azure.txt").read_bytes()
        self.assertNotIn(b"\r", req_azure)
        req_text = req_azure.decode("utf-8")
        self.assertIn("neonize==", req_text)
        self.assertIn("tornado", req_text)

    def test_neonize_dispatch_lazy_imports_without_selenium(self) -> None:
        with mock.patch.object(dp, "WHATSAPP_SOURCE", "neonize"), mock.patch.object(
            wn, "fetch_messages_neonize", return_value=[{"group_id": "G", "messages": []}]
        ) as mocked_fn:
            out = dp._dispatch_fetch_messages({"mode": "24h"}, "all", None, None)
        self.assertEqual(len(out), 1)
        mocked_fn.assert_called_once()


class NeonizeBackendTests(unittest.TestCase):
    def test_extract_text_quote_and_wrappers(self) -> None:
        quoted = SimpleNamespace(conversation="هل يوجد امتحان برمجة غداً؟")
        wrapped_reply = SimpleNamespace(
            ephemeralMessage=SimpleNamespace(
                message=SimpleNamespace(
                    extendedTextMessage=SimpleNamespace(
                        text="نعم الساعة 10 صباحاً",
                        contextInfo=SimpleNamespace(
                            stanzaID="MSG-ORIG-1",
                            quotedMessage=quoted,
                        ),
                    )
                )
            )
        )
        text, q_id, q_text = wn._extract_text_and_quote(wrapped_reply)
        self.assertEqual(text, "نعم الساعة 10 صباحاً")
        self.assertEqual(q_id, "MSG-ORIG-1")
        self.assertEqual(q_text, "هل يوجد امتحان برمجة غداً؟")

        caption_msg = SimpleNamespace(
            imageMessage=SimpleNamespace(caption="جدول الامتحانات النهائي", contextInfo=None)
        )
        c_text, _, _ = wn._extract_text_and_quote(caption_msg)
        self.assertEqual(c_text, "جدول الامتحانات النهائي")
        self.assertTrue(we.is_system_message("الرسائل والمكالمات مشفرة تمامًا بين الطرفين."))

    def test_group_matching_tiers(self) -> None:
        groups = {
            "111@g.us": "Yazılım 2. Öğretim 3. Sınıf",
            "222@g.us": "Yazılım طلاب الفرات",
            "333@g.us": "المجموعة العامة",
        }
        self.assertEqual(wn._match_group_jid("المجموعة العامة", groups), "333@g.us")
        self.assertEqual(
            wn._match_group_jid("FÜ 3B Yazılım 2. Öğretim 3. Sınıf", groups),
            "111@g.us",
        )
        self.assertEqual(wn._match_group_jid("طلاب الفرات Yazılım", groups), "222@g.us")
        self.assertIsNone(wn._match_group_jid("المجموعة الخدمية", groups))

    def test_qr_png_and_sqlite_archiving(self) -> None:
        png = wn._render_qr_png(b"2@fake-whatsapp-qr-payload")
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self.assertFalse(wn.is_neonize_logged_in(data_dir=data_dir))
            self.assertEqual(wn.get_synced_groups_count(data_dir=data_dir), 0)

            s_conn = sqlite3.connect(str(data_dir / "wa_session.db"))
            s_conn.execute("CREATE TABLE whatsmeow_device (jid TEXT PRIMARY KEY)")
            s_conn.execute("INSERT INTO whatsmeow_device VALUES ('905000000000:1@s.whatsapp.net')")
            s_conn.commit()
            s_conn.close()
            self.assertTrue(wn.is_neonize_logged_in(data_dir=data_dir))

            conn = wn._init_archive_db(data_dir / "wa_messages.db")
            hs_ev = SimpleNamespace(
                Data=SimpleNamespace(
                    pushnames=[SimpleNamespace(ID="90511@s.whatsapp.net", pushname="Ali")],
                    conversations=[
                        SimpleNamespace(
                            ID="222@g.us",
                            name="Yazılım طلاب الفرات",
                            messages=[
                                SimpleNamespace(
                                    message=SimpleNamespace(
                                        key=SimpleNamespace(
                                            ID="M1",
                                            participant="90511@s.whatsapp.net",
                                        ),
                                        messageTimestamp=1795450000000,  # ms epoch
                                        pushName="",
                                        message=SimpleNamespace(conversation="امتحان الفيزياء غداً"),
                                    )
                                ),
                                SimpleNamespace(
                                    message=SimpleNamespace(
                                        key=SimpleNamespace(
                                            ID="M_SYS",
                                            participant="90511@s.whatsapp.net",
                                        ),
                                        messageTimestamp=1795450005,
                                        pushName="System",
                                        message=SimpleNamespace(
                                            conversation="Messages and calls are end-to-end encrypted."
                                        ),
                                    )
                                ),
                            ],
                        ),
                        SimpleNamespace(
                            ID="90511@s.whatsapp.net",  # DM should be ignored
                            name="Ali",
                            messages=[],
                        ),
                    ],
                )
            )
            count_hs = wn._store_history_sync(conn, hs_ev)
            self.assertEqual(count_hs, 1)

            msg_ev = SimpleNamespace(
                Info=SimpleNamespace(
                    MessageSource=SimpleNamespace(
                        IsGroup=True,
                        Chat=SimpleNamespace(User="222", Server="g.us"),
                        Sender=SimpleNamespace(User="90522", Server="s.whatsapp.net"),
                    ),
                    ID="M2",
                    Pushname="Omar",
                    Timestamp=1795450010,
                ),
                Message=SimpleNamespace(
                    extendedTextMessage=SimpleNamespace(
                        text="بأي قاعة الامتحان؟",
                        contextInfo=SimpleNamespace(
                            stanzaID="M1",
                            quotedMessage=SimpleNamespace(conversation="امتحان الفيزياء غداً"),
                        ),
                    )
                ),
            )
            self.assertEqual(wn._store_message_event(conn, msg_ev), 1)
            self.assertEqual(wn.get_synced_groups_count(data_dir=data_dir), 1)

            rows = wn._query_group_messages(conn, "222@g.us", 50)
            conn.close()
            self.assertEqual([r["msg_id"] for r in rows], ["M1", "M2"])
            self.assertEqual(rows[0]["sender"], "Ali")
            self.assertIsNone(rows[0]["reply_to"])
            self.assertEqual(rows[1]["reply_to"], "M1")

    def test_ensure_magic_module_fallback(self) -> None:
        real_import = builtins.__import__

        def _fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "magic":
                raise ImportError("failed to find libmagic")
            return real_import(name, globals, locals, fromlist, level)

        saved = sys.modules.pop("magic", None)
        try:
            with mock.patch("builtins.__import__", side_effect=_fake_import):
                wn._ensure_magic_module()
            shim = sys.modules["magic"]
            self.assertEqual(
                shim.from_buffer(b"\x89PNG\r\n\x1a\nxxxx", mime=True),
                "image/png",
            )
            self.assertEqual(
                shim.from_buffer(b"plain bytes", mime=True),
                "application/octet-stream",
            )
            self.assertEqual(shim.from_file("a.pdf", mime=True), "application/pdf")
        finally:
            sys.modules.pop("magic", None)
            if saved is not None:
                sys.modules["magic"] = saved


class WebhookServerTests(tornado.testing.AsyncHTTPTestCase):
    def get_app(self):
        self.queue = asyncio.Queue()
        self.dummy_bot_app = SimpleNamespace(
            bot=None,
            update_queue=self.queue,
        )
        return bot._make_tornado_app(self.dummy_bot_app, "test-secret-123")

    def test_health_and_webhook_secret_enforcement(self) -> None:
        resp_health = self.fetch("/health")
        self.assertEqual(resp_health.code, 200)
        body = json.loads(resp_health.body.decode("utf-8"))
        self.assertEqual(body["status"], "ok")

        resp_forbidden = self.fetch(
            "/telegram-webhook",
            method="POST",
            body=b"{}",
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        self.assertEqual(resp_forbidden.code, 403)

        update_payload = json.dumps({"update_id": 42}).encode("utf-8")
        resp_ok = self.fetch(
            "/telegram-webhook",
            method="POST",
            body=update_payload,
            headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret-123"},
        )
        self.assertEqual(resp_ok.code, 200)
        self.assertEqual(self.queue.qsize(), 1)


class UserPrefsAndDashboardTests(unittest.TestCase):
    def test_parse_arabic_int_and_persistence_clamping(self) -> None:
        self.assertEqual(up.parse_arabic_int("٦٠"), 60)
        self.assertEqual(up.parse_arabic_int(" 50 "), 50)
        self.assertIsNone(up.parse_arabic_int("abc"))
        self.assertIsNone(up.parse_arabic_int(""))

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "user_prefs.json"
            with mock.patch.object(settings, "WHATSAPP_GROUP_NAMES", ["G1", "G2"]):
                p0 = up.get_user_prefs("123", store_path=store)
                self.assertEqual(p0["selected_groups"], ["G1", "G2"])
                self.assertEqual(p0["max_tasks"], 0)

                p1 = up.update_user_prefs(
                    "123",
                    {"selected_groups": ["G2"], "message_limit": 1, "max_tasks": 99},
                    store_path=store,
                )
                self.assertEqual(p1["selected_groups"], ["G2"])
                self.assertEqual(p1["message_limit"], up.MIN_MESSAGE_LIMIT)
                self.assertEqual(p1["max_tasks"], up.MAX_MAX_TASKS)

                p2 = up.update_user_prefs("123", {"message_limit": 9999}, store_path=store)
                self.assertEqual(p2["message_limit"], up.MAX_MESSAGE_LIMIT)

                p3 = up.reset_user_prefs("123", store_path=store)
                self.assertEqual(p3["selected_groups"], ["G1", "G2"])
                self.assertEqual(p3["max_tasks"], 0)

    def test_summarize_max_items_prompt_and_truncation(self) -> None:
        grp = {
            "group_id": "g1",
            "group_name": "كلية التكنولوجيا",
            "dominant_language": "ar",
            "relevant_count": 3,
            "unique_senders": 2,
            "messages": [
                {"timestamp": "2026-11-23T12:00:00", "sender": "A", "text": "امتحان 1"},
                {"timestamp": "2026-11-23T12:05:00", "sender": "B", "text": "واجب 2"},
                {"timestamp": "2026-11-23T12:10:00", "sender": "A", "text": "مشروع 3"},
            ],
        }
        prompt = sg._build_prompt(grp, max_items=6)
        self.assertIn("إلى 6 نقطة تلخيصية", prompt)
        self.assertIn("6 مهام", prompt)

        fake_json = json.dumps({
            "summary_bullets": ["ب1", "ب2", "ب3", "ب4"],
            "announcements": [],
            "action_items": ["م1", "م2", "م3"],
        })
        fake_resp = mock.Mock(
            is_success=True,
            json=lambda: {"choices": [{"message": {"content": fake_json}}]},
        )
        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.post.return_value = fake_resp

        with mock.patch.object(sg, "FREELLMAPI_API_KEY", "test-key"), mock.patch.object(
            sg.httpx, "Client", return_value=fake_client
        ):
            capped = sg.summarize([grp], max_items=2)
            uncapped = sg.summarize([grp], max_items=None)

        self.assertEqual(len(capped[0]["summary_bullets"]), 2)
        self.assertEqual(len(capped[0]["action_items"]), 2)
        self.assertEqual(len(uncapped[0]["summary_bullets"]), 4)
        self.assertEqual(len(uncapped[0]["action_items"]), 3)

    def test_header_with_meta_and_bot_dashboard_views(self) -> None:
        hdr = tg._format_header(
            [{"stats": {"relevant_msgs": 4}}],
            meta={"message_limit": 60, "max_tasks": 10},
        )
        self.assertIn("الحد: أهم 60 رسالة/مجموعة", hdr)
        self.assertIn("حد المهام: حتى 10", hdr)

        self.assertEqual(bot._parse_args(["48h", "60"]), {"time_window": "48h", "message_limit": 60})
        self.assertEqual(bot._parse_args(["٦٠"]), {"time_window": "24h", "message_limit": 60})

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "prefs.json"
            with mock.patch.object(settings, "USER_PREFS_STORE", store), mock.patch.object(
                settings, "WHATSAPP_GROUP_NAMES", ["G1", "G2"]
            ), mock.patch.object(bot, "WHATSAPP_GROUP_NAMES", ["G1", "G2"]):
                up.update_user_prefs("u1", {"message_limit": 60, "max_tasks": 8}, store_path=store)
                dash = bot._render_dashboard_text("u1")
                self.assertIn("60 رسالة", dash)
                self.assertIn("حتى 8 نقطة/مهمة", dash)

                for view in ("main", "limit", "tasks", "time", "settings"):
                    kb = bot._build_keyboard("u1", view=view)
                    self.assertGreater(len(kb.inline_keyboard), 0)

                lim_callbacks = [
                    btn.callback_data
                    for row in bot._build_keyboard("u1", view="limit").inline_keyboard
                    for btn in row
                ]
                self.assertIn("lim:50", lim_callbacks)
                self.assertIn("lim:60", lim_callbacks)
                self.assertIn("lim_custom", lim_callbacks)

    def test_select_important_messages_full_window_ranking_and_chronological_order(self) -> None:
        base = datetime(2026, 11, 24, 7, 0, tzinfo=settings.LOCAL_TZ)
        msgs = [
            {"msg_id": "m1", "timestamp": (base - timedelta(hours=20)).isoformat(), "sender": "Hoca", "text": "Yarın saat 10:00 Vize sınavı Lab3 dersliğinde yapılacaktır @all https://example.com/list.pdf", "reply_to": None},
            {"msg_id": "m2", "timestamp": (base - timedelta(hours=18)).isoformat(), "sender": "A", "text": "Teşekkürler", "reply_to": None},
            {"msg_id": "m3", "timestamp": (base - timedelta(hours=16)).isoformat(), "sender": "B", "text": "KATILIM KODU 6HYTP5 link: https://example.com/lab", "reply_to": None},
            {"msg_id": "m4", "timestamp": (base - timedelta(hours=14)).isoformat(), "sender": "C", "text": "تمام", "reply_to": None},
            {"msg_id": "m5", "timestamp": (base - timedelta(hours=12)).isoformat(), "sender": "D", "text": "ممكن استفسار عام حول السكن الجامعي والدوام الرسمي غداً؟", "reply_to": None},
            {"msg_id": "m6", "timestamp": (base - timedelta(hours=10)).isoformat(), "sender": "E", "text": ".", "reply_to": None},
            {"msg_id": "m7", "timestamp": (base - timedelta(hours=8)).isoformat(), "sender": "F", "text": "ايوا", "reply_to": None},
            {"msg_id": "m8", "timestamp": (base - timedelta(hours=6)).isoformat(), "sender": "G", "text": "شباب اللي راح اليوم عالمشفى بدون سكورتا كم اخذو كشفية بالتحديد؟", "reply_to": None},
            {"msg_id": "m9", "timestamp": (base - timedelta(hours=3)).isoformat(), "sender": "H", "text": "Merhaba arkadaşlar bu akşam toplantı olabilir ama emin değilim", "reply_to": None},
            {"msg_id": "m10", "timestamp": (base - timedelta(hours=1)).isoformat(), "sender": "I", "text": "Rica ederim", "reply_to": None},
        ]
        groups = [{"group_id": "g1", "group_name": "FÜ 3B", "messages": msgs}]
        selected_res = fm.select_important_messages(groups, settings.get_effective_keywords(), message_limit=3)
        grp_out = selected_res[0]
        self.assertEqual(grp_out["total_in_window"], 10)
        self.assertEqual(grp_out["relevant_count"], 3)

        picked_ids = [m["msg_id"] for m in grp_out["messages"]]
        # Must capture early critical exam/code announcements (not just latest filler) and drop noise
        self.assertIn("m1", picked_ids)
        self.assertIn("m3", picked_ids)
        for noise_id in ("m2", "m4", "m6", "m7", "m10"):
            self.assertNotIn(noise_id, picked_ids)
        # Returned order must stay strictly chronological
        picked_ts = [datetime.fromisoformat(m["timestamp"]) for m in grp_out["messages"]]
        self.assertEqual(picked_ts, sorted(picked_ts))

    def test_neonize_query_group_messages_time_window_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dbp = Path(tmp) / "wa_messages.db"
            conn = wn._init_archive_db(dbp)
            now_epoch = 1795450000
            cut_24h = now_epoch - 24 * 3600
            wn._upsert_group(conn, "111@g.us", "TestGroup")
            wn._upsert_message(conn, "111@g.us", "OLD", "A", "a", "old msg", now_epoch - 30 * 3600)
            wn._upsert_message(conn, "111@g.us", "IN1", "B", "b", "mid msg 1", now_epoch - 12 * 3600)
            wn._upsert_message(conn, "111@g.us", "IN2", "C", "c", "recent msg 2", now_epoch - 3600)

            rows = wn._query_group_messages(conn, "111@g.us", limit=500, start_epoch=cut_24h, end_epoch=now_epoch)
            conn.close()
            self.assertEqual([r["msg_id"] for r in rows], ["IN1", "IN2"])

    def test_digest_format_shows_window_and_selected_limit_stats(self) -> None:
        body = tg._format_digest({
            "group_name": "المجموعة العامة",
            "stats": {
                "relevant_msgs": 14,
                "total_in_window": 22,
                "message_limit": 50,
                "senders": 8,
            },
            "summary_bullets": ["نقطة توضيحية"],
            "announcements": [],
            "action_items": [],
        })
        self.assertIn("رسائل الفترة: 22", body)
        self.assertIn("الأهم المختارة: 14 / 50", body)


if __name__ == "__main__":
    unittest.main()
