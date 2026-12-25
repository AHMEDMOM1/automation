import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bot
import config.settings as settings
from execution import chatbot as cb
from execution import summarize_groups as sg
from execution import user_prefs as up
from execution import whatsapp_neonize as wn
from execution.whatsapp_errors import FetchError


def _seed_archive_db(data_dir: Path, now: datetime) -> None:
    """Create a realistic bilingual wa_messages.db with 3 groups for testing."""
    db_path = data_dir / wn._MESSAGES_DB_NAME
    conn = wn._init_archive_db(db_path)
    wn._upsert_group(conn, "111@g.us", "Yazılım 2. Öğretim 3. Sınıf")
    wn._upsert_group(conn, "222@g.us", "Yazılım(İÖ) 4. Sınıf")
    wn._upsert_group(conn, "333@g.us", "المجموعة العامة")

    base_ep = int(now.timestamp())
    msgs = [
        # Group 1: Turkish implicit cancellation Q&A pair + assignment + holiday
        (
            "111@g.us",
            "G1_Q",
            "Mert",
            "mert",
            "Mikro lab var mı bugün arkadaşlar?",
            base_ep - 3600,
            None,
            None,
        ),
        (
            "111@g.us",
            "G1_A",
            "Can",
            "can",
            "Yok, ertelendi haftaya",
            base_ep - 3540,
            "G1_Q",
            "Mikro lab var mı bugün arkadaşlar?",
        ),
        (
            "111@g.us",
            "G1_VIZE",
            "Dr. Hasan",
            "hasan",
            "İSTATİSTİK vize sınavı 2026-12-30 saat 14:00 B204",
            base_ep - 7200,
            None,
            None,
        ),
        (
            "111@g.us",
            "G1_NOISE",
            "Ali",
            "ali",
            "تمام شكرا",
            base_ep - 1800,
            None,
            None,
        ),
        # Group 2: Homework with phone number
        (
            "222@g.us",
            "G2_ODEV",
            "Asistan",
            "asst",
            "Yapay Zeka ödev teslimi 2026-12-28 23:59 Classroom. Tel: +90 538 111 22 33",
            base_ep - 5000,
            None,
            None,
        ),
        # Group 3: Unselected group by default
        (
            "333@g.us",
            "G3_BUS",
            "Omar",
            "omar",
            "تعديل موعد باص السكن الجامعي KYK الساعة 08:30",
            base_ep - 2400,
            None,
            None,
        ),
    ]
    for gid, mid, sender, sid, txt, ep, qid, qt in msgs:
        wn._upsert_message(
            conn,
            gid,
            mid,
            sender,
            sid,
            txt,
            ep,
            quoted_id=qid,
            quoted_text=qt,
        )
    conn.close()


class ChatbotRetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "wa_data"
        self.data_dir.mkdir(parents=True)
        self.history_path = Path(self.tmp.name) / "chat_history.json"
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=settings.LOCAL_TZ)
        _seed_archive_db(self.data_dir, self.now)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_turkish_dotted_i_folding_and_arabic_synonym_retrieval(self) -> None:
        res = cb.retrieve_relevant_messages(
            "هل يوجد امتحان احصاء أو فيزا؟",
            scope="selected",
            selected_groups=["Yazılım 2. Öğretim 3. Sınıf", "Yazılım(İÖ) 4. Sınıf"],
            data_dir=self.data_dir,
        )
        ids = [m["msg_id"] for m in res["messages"]]
        self.assertIn("G1_VIZE", ids)
        self.assertGreater(res["matched_count"], 0)
        # Group 3 must not leak into selected scope
        self.assertNotIn("G3_BUS", ids)

    def test_qa_neighbor_context_preserved_for_cancellation(self) -> None:
        res = cb.retrieve_relevant_messages(
            "في تأجيل لمختبر الميكرو؟",
            scope="selected",
            selected_groups=["Yazılım 2. Öğretim 3. Sınıf"],
            data_dir=self.data_dir,
        )
        ids = [m["msg_id"] for m in res["messages"]]
        self.assertIn("G1_Q", ids)
        self.assertIn("G1_A", ids)

    def test_scope_all_includes_unselected_archived_groups(self) -> None:
        res = cb.retrieve_relevant_messages(
            "باص السكن KYK",
            scope="all",
            selected_groups=["Yazılım 2. Öğretim 3. Sınıf"],
            data_dir=self.data_dir,
        )
        ids = [m["msg_id"] for m in res["messages"]]
        self.assertIn("G3_BUS", ids)
        self.assertEqual(len(res["groups_searched"]), 3)

    def test_broad_query_returns_recent_non_trivial_messages(self) -> None:
        res = cb.retrieve_relevant_messages(
            "شو صار آخر شي؟",
            scope="selected",
            selected_groups=["Yazılım 2. Öğretim 3. Sınıf"],
            data_dir=self.data_dir,
        )
        ids = [m["msg_id"] for m in res["messages"]]
        self.assertEqual(res["matched_count"], 0)
        self.assertIn("G1_VIZE", ids)
        self.assertNotIn("G1_NOISE", ids)

    def test_history_persistence_pruning_and_clear(self) -> None:
        for i in range(cb.CHAT_HISTORY_MAX_TURNS + 3):
            cb._save_turn(
                "u1",
                f"سؤال {i}",
                f"جواب {i}",
                history_path=self.history_path,
            )
        hist = cb.get_chat_history("u1", history_path=self.history_path)
        self.assertEqual(len(hist), cb.CHAT_HISTORY_MAX_TURNS * 2)
        self.assertEqual(hist[-1]["content"], f"جواب {cb.CHAT_HISTORY_MAX_TURNS + 2}")
        self.assertEqual(
            cb.get_last_question("u1", history_path=self.history_path),
            f"سؤال {cb.CHAT_HISTORY_MAX_TURNS + 2}",
        )

        cb.clear_chat_history("u1", history_path=self.history_path)
        self.assertEqual(cb.get_chat_history("u1", history_path=self.history_path), [])
        self.assertEqual(cb.get_last_question("u1", history_path=self.history_path), "")


class ChatbotLLMAndFormattingTests(unittest.TestCase):
    def setUp(self) -> None:
        sg._reset_model_cooldowns()
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "wa_data"
        self.data_dir.mkdir(parents=True)
        self.history_path = Path(self.tmp.name) / "chat_history.json"
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=settings.LOCAL_TZ)
        _seed_archive_db(self.data_dir, self.now)

    def tearDown(self) -> None:
        sg._reset_model_cooldowns()
        self.tmp.cleanup()

    def test_model_rotation_nemotron_flags_phone_scrub_and_rtl(self) -> None:
        captured_payloads: list[dict] = []
        responses = [
            # Attempt 1: 429 cooldown
            mock.Mock(is_success=False, status_code=429, text="rate limit cooldown 60s"),
            # Attempt 2: leaked reasoning monologue
            mock.Mock(
                is_success=True,
                status_code=200,
                json=lambda: {
                    "model": "qwen2.5-vl-72b",
                    "choices": [
                        {
                            "message": {
                                "content": "The user wants to know about homework. Let's analyze the messages carefully."
                            }
                        }
                    ],
                },
            ),
            # Attempt 3: clean Arabic reply wrapped in <think> + phone number
            mock.Mock(
                is_success=True,
                status_code=200,
                json=lambda: {
                    "model": "mistral-small-3.2-24b",
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    "<think>checking archive</think>\n"
                                    "1. يوجد واجب Yapay Zeka بتسليم 2026-12-28.\n"
                                    "2. للتواصل: +90 538 111 22 33."
                                )
                            }
                        }
                    ],
                },
            ),
        ]

        def _fake_post(url, headers=None, json=None):
            captured_payloads.append(json)
            return responses.pop(0)

        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.post.side_effect = _fake_post

        with mock.patch.object(settings, "FREELLMAPI_API_KEY", "test-key"), mock.patch.object(
            settings, "FREELLMAPI_MODEL", "nemotron-3-ultra-550b"
        ), mock.patch.object(cb.httpx, "Client", return_value=fake_client):
            out = cb.ask_chatbot(
                "u1",
                "شو أخبار واجب الذكاء الاصطناعي؟",
                scope="selected",
                selected_groups=["Yazılım(İÖ) 4. Sınıf"],
                data_dir=self.data_dir,
                history_path=self.history_path,
            )

        self.assertFalse(out["used_fallback"])
        self.assertEqual(out["model_used"], "mistral-small-3.2-24b")
        # Nemotron payload must disable thinking
        self.assertEqual(captured_payloads[0]["reasoning_effort"], "none")
        self.assertEqual(
            captured_payloads[0]["chat_template_kwargs"], {"enable_thinking": False}
        )
        # Think block stripped, phone redacted, calendar date preserved
        self.assertNotIn("<think>", out["formatted_text"])
        self.assertNotIn("+90 538 111 22 33", out["formatted_text"])
        self.assertIn("[redacted]", out["formatted_text"])
        self.assertIn("2026-12-28", out["formatted_text"])
        # Every non-empty non-separator line starts with U+200F
        for ln in out["formatted_text"].splitlines():
            s = ln.strip()
            if s and not cb._PURE_SEPARATOR_RE.match(s):
                self.assertTrue(s.startswith("\u200F"), f"Missing RLM on line: {s!r}")

    def test_english_translation_question_not_rejected_as_reasoning(self) -> None:
        self.assertFalse(
            cb._answer_looks_invalid(
                "Here is the English translation:\n" + ("The exam is postponed until next week. " * 8),
                "ترجم هذه الرسالة إلى الإنجليزية",
            )
        )
        self.assertTrue(
            cb._answer_looks_invalid(
                "The user asks about the exam schedule. Let's analyze.",
                "متى الامتحان؟",
            )
        )

    def test_total_llm_outage_falls_back_to_archive_snippets(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.post.side_effect = httpx.ReadTimeout("timeout")

        with mock.patch.object(settings, "FREELLMAPI_API_KEY", "test-key"), mock.patch.object(
            sg,
            "_resolve_model_chain",
            return_value=["m1", "m2"],
        ), mock.patch.object(cb.httpx, "Client", return_value=fake_client):
            out = cb.ask_chatbot(
                "u2",
                "مختبر الميكرو",
                scope="selected",
                selected_groups=["Yazılım 2. Öğretim 3. Sınıf"],
                data_dir=self.data_dir,
                history_path=self.history_path,
            )

        self.assertTrue(out["used_fallback"])
        self.assertEqual(out["model_used"], "archive_fallback")
        self.assertIn("Mikro lab", out["formatted_text"])
        self.assertNotIn("[redacted]:", out["formatted_text"])
        self.assertIn(self.now.strftime("%Y-%m-%d"), out["formatted_text"])
        # last_question must still be saved so refresh button works
        self.assertEqual(
            cb.get_last_question("u2", history_path=self.history_path),
            "مختبر الميكرو",
        )
        # Fallback outage text should not pollute LLM conversation history
        self.assertEqual(cb.get_chat_history("u2", history_path=self.history_path), [])

    def test_sync_first_calls_neonize_and_handles_sync_error_gracefully(self) -> None:
        fake_resp = mock.Mock(
            is_success=True,
            status_code=200,
            json=lambda: {
                "model": "test-model",
                "choices": [{"message": {"content": "لا يوجد تأجيل مؤكد حالياً."}}],
            },
        )
        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.post.return_value = fake_resp

        with mock.patch.object(settings, "WHATSAPP_SOURCE", "neonize"), mock.patch.object(
            settings, "FREELLMAPI_API_KEY", "test-key"
        ), mock.patch.object(
            wn, "fetch_messages_neonize", side_effect=FetchError("network down")
        ) as mocked_sync, mock.patch.object(cb.httpx, "Client", return_value=fake_client):
            out = cb.ask_chatbot(
                "u3",
                "هل تأجل الامتحان؟",
                scope="selected",
                selected_groups=["Yazılım 2. Öğretim 3. Sınıf"],
                sync_first=True,
                data_dir=self.data_dir,
                history_path=self.history_path,
            )

        mocked_sync.assert_called_once()
        self.assertEqual(out["sync_status"], "failed")
        self.assertIn("تعذّر تحديث واتساب الآن", out["formatted_text"])


class ChatbotBotIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "prefs.json"
        self.history = Path(self.tmp.name) / "chat_history.json"
        self.patchers = [
            mock.patch.object(settings, "USER_PREFS_STORE", self.store),
            mock.patch.object(
                settings, "WHATSAPP_GROUP_NAMES", ["G1", "G2"]
            ),
            mock.patch.object(bot, "WHATSAPP_GROUP_NAMES", ["G1", "G2"]),
            mock.patch.object(bot, "TELEGRAM_ALLOWED_CHAT_IDS", ["100"]),
            mock.patch.object(bot, "REQUIRE_ALLOWED_CHAT_IDS", True),
        ]
        for p in self.patchers:
            p.start()

    async def asyncTearDown(self) -> None:
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    def _make_fake_message(self, text: str = ""):
        replies: list[dict] = []
        status_msg = SimpleNamespace(
            edit_text=mock.AsyncMock(),
            delete=mock.AsyncMock(),
        )

        async def _reply_text(msg_text, reply_markup=None, parse_mode=None):
            replies.append(
                {"text": msg_text, "reply_markup": reply_markup, "parse_mode": parse_mode}
            )
            return status_msg

        msg = SimpleNamespace(
            chat_id=100,
            text=text,
            reply_text=_reply_text,
        )
        return msg, replies, status_msg

    async def test_chat_command_routing_toggle_refresh_clear_exit(self) -> None:
        # 1. /chat enters chat mode and shows welcome card
        msg, replies, _ = self._make_fake_message("/chat")
        update = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(id=100))
        ctx = SimpleNamespace(args=[])
        await bot.chat_handler(update, ctx)
        self.assertEqual(up.get_user_prefs("100", store_path=self.store)["awaiting_input"], "chat")
        self.assertIn("وضع المساعد الذكي", replies[-1]["text"])

        # 2. Sending plain text while in chat mode calls ask_chatbot
        q_msg, q_replies, _ = self._make_fake_message("هل يوجد امتحان؟")
        q_update = SimpleNamespace(message=q_msg, effective_chat=SimpleNamespace(id=100))
        fake_res = {
            "formatted_text": "\u200Fنعم يوجد امتحان غداً.",
            "model_used": "m1",
            "used_fallback": False,
        }
        with mock.patch.object(bot, "ask_chatbot", return_value=fake_res) as mocked_ask:
            await bot._text_router_handler(q_update, SimpleNamespace(args=[]))
        mocked_ask.assert_called_once_with("100", "هل يوجد امتحان؟", "selected", ["G1", "G2"], False)
        self.assertIn("نعم يوجد امتحان غداً.", q_replies[-1]["text"])

        # 3. Scope toggle flips selected -> all
        cb_msg, cb_replies, _ = self._make_fake_message("إجابة سابقة")
        cb_msg.edit_text = mock.AsyncMock()
        query = SimpleNamespace(
            data="chat_scope:toggle",
            message=cb_msg,
            answer=mock.AsyncMock(),
            edit_message_text=mock.AsyncMock(),
            edit_message_reply_markup=mock.AsyncMock(),
        )
        await bot.callback_handler(SimpleNamespace(callback_query=query), SimpleNamespace())
        self.assertEqual(up.get_user_prefs("100", store_path=self.store)["chat_scope"], "all")

        # 4. Refresh re-runs last question with sync_first=True
        query_ref = SimpleNamespace(
            data="chat_refresh",
            message=cb_msg,
            answer=mock.AsyncMock(),
            edit_message_text=mock.AsyncMock(),
        )
        with mock.patch.object(bot, "get_last_question", return_value="هل يوجد امتحان؟"), mock.patch.object(
            bot, "ask_chatbot", return_value=fake_res
        ) as mocked_ref:
            await bot.callback_handler(SimpleNamespace(callback_query=query_ref), SimpleNamespace())
        mocked_ref.assert_called_once_with("100", "هل يوجد امتحان؟", "all", ["G1", "G2"], True)

        # 5. Clear memory clears history while staying in chat mode
        query_clr = SimpleNamespace(
            data="chat_clear",
            message=cb_msg,
            answer=mock.AsyncMock(),
            edit_message_text=mock.AsyncMock(),
        )
        with mock.patch.object(bot, "clear_chat_history") as mocked_clear:
            await bot.callback_handler(SimpleNamespace(callback_query=query_clr), SimpleNamespace())
        mocked_clear.assert_called_once_with("100")
        self.assertEqual(up.get_user_prefs("100", store_path=self.store)["awaiting_input"], "chat")

        # 6. Typing "خروج" exits chat mode back to dashboard
        ex_msg, ex_replies, _ = self._make_fake_message("خروج")
        await bot._text_router_handler(
            SimpleNamespace(message=ex_msg, effective_chat=SimpleNamespace(id=100)),
            SimpleNamespace(args=[]),
        )
        self.assertEqual(up.get_user_prefs("100", store_path=self.store)["awaiting_input"], "")
        self.assertTrue(any("لوحة التحكم بالتلخيص" in r["text"] for r in ex_replies))

    async def test_reply_keyboard_button_exits_chat_mode(self) -> None:
        up.update_user_prefs("100", {"awaiting_input": "chat"}, store_path=self.store)
        msg, replies, _ = self._make_fake_message(bot._BTN_NEW_DIGEST)
        await bot._text_router_handler(
            SimpleNamespace(message=msg, effective_chat=SimpleNamespace(id=100)),
            SimpleNamespace(args=[]),
        )
        self.assertEqual(up.get_user_prefs("100", store_path=self.store)["awaiting_input"], "")
        self.assertTrue(any("لوحة التحكم بالتلخيص" in r["text"] for r in replies))

    def test_user_prefs_chat_scope_default_and_normalization(self) -> None:
        p0 = up.get_user_prefs("100", store_path=self.store)
        self.assertEqual(p0["chat_scope"], "selected")
        p1 = up.update_user_prefs("100", {"chat_scope": "all"}, store_path=self.store)
        self.assertEqual(p1["chat_scope"], "all")
        p2 = up.update_user_prefs("100", {"chat_scope": "invalid_value"}, store_path=self.store)
        self.assertEqual(p2["chat_scope"], "selected")


if __name__ == "__main__":
    unittest.main()
