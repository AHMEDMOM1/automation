"""Exhaustive input-matrix, invariant, and request-intent tests for the bot."""

import asyncio
import json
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
from execution import summarize_groups as sg
from execution import telegram_send_digest as tg
from execution import user_prefs as up
from orchestration import digest_pipeline as dp


def _make_sample_120_messages(now: datetime) -> list[dict]:
    """Generate a realistic 48h bilingual + noisy student message stream."""
    msgs: list[dict] = []

    # 1. Early critical messages (46h - 30h ago)
    msgs.append({
        "msg_id": "crit_early_exam",
        "timestamp": (now - timedelta(hours=46)).isoformat(),
        "sender": "Dr. Ahmet",
        "text": "ÖNEMLİ DUYURU: Vize sınavı Lab3 dersliğinde saat 10:00 @all https://obs.firat.edu.tr/exam.pdf",
        "reply_to": None,
    })
    msgs.append({
        "msg_id": "crit_20h_code",
        "timestamp": (now - timedelta(hours=20)).isoformat(),
        "sender": "Alev Hoca",
        "text": "KATILIM KODU: 9XKP22 رابط التسجيل في المحاضرة https://firat.edu.tr/yoklama",
        "reply_to": None,
    })
    msgs.append({
        "msg_id": "crit_20h_reply",
        "timestamp": (now - timedelta(hours=19, minutes=50)).isoformat(),
        "sender": "Sara",
        "text": "أستاذ هل التسجيل إلزامي لطلاب التعليم الثاني أيضاً؟",
        "reply_to": "crit_20h_code",
    })
    msgs.append({
        "msg_id": "crit_18h_slides",
        "timestamp": (now - timedelta(hours=18)).isoformat(),
        "sender": "Ali",
        "text": "ملف سلايدات مقرر VTYS مع أسئلة المراجعة النهائية VTYS_Final_Sorulari.pdf",
        "reply_to": None,
    })
    msgs.append({
        "msg_id": "crit_15h_sigorta",
        "timestamp": (now - timedelta(hours=15)).isoformat(),
        "sender": "Omar",
        "text": "تعميم هام حول السكورتا والكشفية في المشفى الجامعي وتسليم ملف التدريب الصيفي staj",
        "reply_to": None,
    })
    msgs.append({
        "msg_id": "crit_5h_quiz",
        "timestamp": (now - timedelta(hours=5)).isoformat(),
        "sender": "Asistan",
        "text": "Bugün saat 16:30 NTP quiz ve ödev teslimi var, transkript kontrolü unutmayın.",
        "reply_to": None,
    })

    # Duplicate forwarded pair inside 24h
    msgs.append({
        "msg_id": "dup_1",
        "timestamp": (now - timedelta(hours=14)).isoformat(),
        "sender": "B",
        "text": "إعلان رسمي: تأجيل محاضرة البرمجة يوم الخميس في كلية التكنولوجيا",
        "reply_to": None,
    })
    msgs.append({
        "msg_id": "dup_2",
        "timestamp": (now - timedelta(hours=10)).isoformat(),
        "sender": "C",
        "text": "إعلان رسمي:  تأجيل محاضرة البرمجة يوم الخميس في كلية التكنولوجيا",
        "reply_to": None,
    })

    # Mid-relevance Turkish/Arabic/English academic messages across 48h
    academic_templates = [
        "شباب شو أخبار محاضرة الانقلاب اليوم وهل يوجد حضور؟",
        "Bütünleme sınav programı fakülte sitesinde yayınlandı.",
        "Homework deadline extended until Sunday night for lab group B.",
        "هل نزلت علامات مادة البرمجة على نظام OBS أم بعد؟",
        "Danışman onayları bugün saat 17:00 bitiyor arkadaşlar.",
    ]
    for i in range(42):
        hours_ago = 45.0 - (i * 1.0)
        ts = now - timedelta(hours=max(0.5, hours_ago))
        msgs.append({
            "msg_id": f"acad_{i}",
            "timestamp": ts.isoformat(),
            "sender": f"Student_{i % 9}",
            "text": f"[{i}] {academic_templates[i % len(academic_templates)]}",
            "reply_to": None,
        })

    # Abundant trivial filler concentrated especially at the very end (last 6h)
    noise_pool = [
        "تمام", "Teşekkürler", "ok", ".", "😂", "يسلمو", "ايوا",
        "Eyvallah", "Rica ederim", "السلام عليكم", "صباح الخير", "thx",
    ]
    for i in range(70):
        # Place filler heavily near the end so recency-only bugs would choke on noise
        mins_ago = 1 + (i * 3) if i < 50 else (i * 35)
        msgs.append({
            "msg_id": f"noise_{i}",
            "timestamp": (now - timedelta(minutes=mins_ago)).isoformat(),
            "sender": f"Chatter_{i % 12}",
            "text": noise_pool[i % len(noise_pool)],
            "reply_to": None,
        })

    msgs.sort(key=lambda m: datetime.fromisoformat(m["timestamp"]))
    return msgs


class CommandAndArgsMatrixTests(unittest.TestCase):
    """Test command argument parsing, Arabic digits, clamping bounds, and user prefs."""

    def test_parse_args_exhaustive_matrix(self) -> None:
        cases = [
            ([], {"time_window": "24h"}),
            (["6h"], {"time_window": "6h"}),
            (["12h"], {"time_window": "12h"}),
            (["24h"], {"time_window": "24h"}),
            (["48h"], {"time_window": "48h"}),
            (["168h"], {"time_window": "168h"}),
            (["since_last"], {"time_window": "since_last"}),
            (["all"], {"time_window": "all"}),
            (["48h", "60"], {"time_window": "48h", "message_limit": 60}),
            (["60", "48h"], {"time_window": "48h", "message_limit": 60}),
            (["24h", "٥٠"], {"time_window": "24h", "message_limit": 50}),
            (["٦٠"], {"time_window": "24h", "message_limit": 60}),
            (["1"], {"time_window": "24h", "message_limit": up.MIN_MESSAGE_LIMIT}),
            (["9999"], {"time_window": "24h", "message_limit": up.MAX_MESSAGE_LIMIT}),
            (
                ["2026-11-20", "08:00", "->", "2026-11-23", "18:00"],
                {
                    "time_window": "custom",
                    "start_time": "2026-11-20T08:00:00",
                    "end_time": "2026-11-23T18:00:00",
                },
            ),
            (
                ["2026-11-20", "08:00", "->", "2026-11-23", "18:00", "80"],
                {
                    "time_window": "custom",
                    "start_time": "2026-11-20T08:00:00",
                    "end_time": "2026-11-23T18:00:00",
                    "message_limit": 80,
                },
            ),
            (["unknown", "tokens"], {"time_window": "24h"}),
        ]
        for raw_args, expected in cases:
            with self.subTest(raw_args=raw_args):
                self.assertEqual(bot._parse_args(raw_args), expected)

    def test_parse_arabic_int_matrix(self) -> None:
        valid_cases = [
            ("٠١٢٣٤٥٦٧٨٩", 123456789),
            ("۰۱۲۳۴۵۶۷۸۹", 123456789),
            ("٦٠", 60),
            ("۵۰", 50),
            (" 3٠ ", 30),
            ("  007  ", 7),
        ]
        for raw, expected in valid_cases:
            with self.subTest(raw=raw):
                self.assertEqual(up.parse_arabic_int(raw), expected)

        invalid_cases = ["", "   ", "-5", "12.5", "abc", "50h", None]
        for raw in invalid_cases:
            with self.subTest(invalid=raw):
                self.assertIsNone(up.parse_arabic_int(raw))  # type: ignore[arg-type]

    def test_clamping_boundaries_and_prefs_lifecycle(self) -> None:
        limit_cases = [
            (-10, up.MIN_MESSAGE_LIMIT),
            (0, up.MIN_MESSAGE_LIMIT),
            (1, up.MIN_MESSAGE_LIMIT),
            (5, 5),
            (30, 30),
            (50, 50),
            (500, 500),
            (501, up.MAX_MESSAGE_LIMIT),
            (9999, up.MAX_MESSAGE_LIMIT),
        ]
        for raw_val, expected in limit_cases:
            with self.subTest(msg_limit=raw_val):
                self.assertEqual(up.clamp_message_limit(raw_val), expected)

        task_cases = [
            (-10, 0),
            (0, 0),
            (1, 1),
            (5, 5),
            (30, 30),
            (31, up.MAX_MAX_TASKS),
            (9999, up.MAX_MAX_TASKS),
        ]
        for raw_val, expected in task_cases:
            with self.subTest(max_tasks=raw_val):
                self.assertEqual(up.clamp_max_tasks(raw_val), expected)

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "prefs.json"
            with mock.patch.object(settings, "WHATSAPP_GROUP_NAMES", ["G1", "G2", "G3"]):
                saved = up.update_user_prefs(
                    "chat-1",
                    {
                        "selected_groups": ["G3", "NonExistent"],
                        "message_limit": 0,
                        "max_tasks": 999,
                        "time_window": "48h",
                        "awaiting_input": "message_limit",
                    },
                    store_path=store,
                )
                self.assertEqual(saved["selected_groups"], ["G3"])
                self.assertEqual(saved["message_limit"], up.MIN_MESSAGE_LIMIT)
                self.assertEqual(saved["max_tasks"], up.MAX_MAX_TASKS)
                self.assertEqual(saved["time_window"], "48h")
                self.assertEqual(saved["awaiting_input"], "message_limit")

                loaded = up.get_user_prefs("chat-1", store_path=store)
                self.assertEqual(loaded, saved)

                reset = up.reset_user_prefs("chat-1", store_path=store)
                self.assertEqual(reset["selected_groups"], ["G1", "G2", "G3"])
                self.assertEqual(reset["max_tasks"], 0)
                self.assertEqual(reset["awaiting_input"], "")


class ImportanceSelectionMatrixTests(unittest.TestCase):
    """Verify full-window scoring, noise elimination, dedupe, and chronological order."""

    def test_select_important_messages_across_windows_and_limits(self) -> None:
        now = datetime(2026, 11, 24, 9, 0, tzinfo=settings.LOCAL_TZ)
        stream = _make_sample_120_messages(now)
        self.assertEqual(len(stream), 120)

        window_defs = {
            "6h": {"mode": "6h", "start": (now - timedelta(hours=6)).isoformat(), "end": now.isoformat()},
            "24h": {"mode": "24h", "start": (now - timedelta(hours=24)).isoformat(), "end": now.isoformat()},
            "48h": {"mode": "48h", "start": (now - timedelta(hours=48)).isoformat(), "end": now.isoformat()},
            "all": {"mode": "all", "start": "", "end": now.isoformat()},
        }
        keywords = settings.get_effective_keywords()

        for win_name, win_cfg in window_defs.items():
            in_win = fm.filter_by_time_window(
                [{"group_id": "g1", "group_name": "FÜ Yazılım", "messages": stream}],
                win_cfg,
            )
            exact_window_count = len(in_win[0]["messages"])

            for limit in (1, 5, 10, 25, 50, 100, None):
                with self.subTest(window=win_name, limit=limit):
                    selected_groups = fm.select_important_messages(
                        in_win, keywords, message_limit=limit
                    )
                    grp = selected_groups[0]
                    picked = grp["messages"]
                    picked_ids = [m["msg_id"] for m in picked]

                    self.assertEqual(grp["total_in_window"], exact_window_count)
                    if limit is not None:
                        self.assertLessEqual(grp["relevant_count"], limit)

                    # Chronological order preserved
                    timestamps = [datetime.fromisoformat(m["timestamp"]) for m in picked]
                    self.assertEqual(timestamps, sorted(timestamps))

                    # Trivial standalone noise must never be picked
                    for mid in picked_ids:
                        self.assertFalse(
                            mid.startswith("noise_"),
                            f"Trivial noise {mid} leaked into {win_name}/limit={limit}",
                        )

                    # Forwarded duplicates appear at most once
                    self.assertLessEqual(
                        int("dup_1" in picked_ids) + int("dup_2" in picked_ids), 1
                    )

                    # Early critical messages survive even when heavy late noise exists
                    if win_name in ("24h", "48h", "all") and (limit is None or limit >= 5):
                        self.assertIn("crit_20h_code", picked_ids)
                        self.assertIn("crit_18h_slides", picked_ids)
                    if win_name in ("48h", "all") and (limit is None or limit >= 5):
                        self.assertIn("crit_early_exam", picked_ids)


class SummarizerAndFormatterMatrixTests(unittest.TestCase):
    """Test LLM JSON/fallback parsing, item capping, RTL lines, scrubbing, and chunking."""

    def test_summarize_max_items_and_response_formats(self) -> None:
        group = {
            "group_id": "g1",
            "group_name": "كلية التكنولوجيا",
            "dominant_language": "mixed",
            "relevant_count": 4,
            "unique_senders": 3,
            "total_in_window": 20,
            "message_limit": 50,
            "messages": [
                {"timestamp": "2026-11-24T08:00:00+03:00", "sender": "Hoca", "text": "امتحان البرمجة 1"},
                {"timestamp": "2026-11-24T08:05:00+03:00", "sender": "Ali", "text": "واجب الشبكات 2"},
                {"timestamp": "2026-11-24T08:10:00+03:00", "sender": "Omar", "text": "مشروع التخرج 3"},
                {"timestamp": "2026-11-24T08:15:00+03:00", "sender": "Sara", "text": "موعد المختبر 4"},
            ],
        }
        many_bullets = [f"نقطة {i}" for i in range(1, 16)]
        many_actions = [f"مهمة {i}" for i in range(1, 16)]
        payload_json = json.dumps({
            "summary_bullets": many_bullets,
            "announcements": [{"title": "تنويه", "date": "2026-11-25", "details": "تفصيل"}],
            "action_items": many_actions,
        }, ensure_ascii=False)

        responses_by_kind = {
            "clean_json": (200, payload_json),
            "fenced_json": (200, f"```json\n{payload_json}\n```"),
            "prose_json": (200, f"إليك النتيجة المطلوبة:\n{payload_json}\nشكراً"),
            "fallback_bullets": (200, "\n".join(f"- نقطة نصية {i}" for i in range(1, 15))),
            "http_500": (500, "internal error"),
        }

        for kind, (status_code, raw_content) in responses_by_kind.items():
            for max_items in (None, 0, 1, 3, 5, 12):
                with self.subTest(kind=kind, max_items=max_items):
                    fake_resp = mock.Mock(
                        status_code=status_code,
                        is_success=(200 <= status_code < 300),
                        text=raw_content,
                        json=lambda rc=raw_content: {
                            "choices": [{"message": {"content": rc}}]
                        },
                    )
                    fake_client = mock.MagicMock()
                    fake_client.__enter__.return_value = fake_client
                    fake_client.post.return_value = fake_resp

                    with mock.patch.object(sg, "FREELLMAPI_API_KEY", "unit-key"), mock.patch.object(
                        sg.httpx, "Client", return_value=fake_client
                    ), mock.patch.object(sg.time, "sleep"):
                        res = sg.summarize([group], max_items=max_items)

                    self.assertEqual(len(res), 1)
                    d = res[0]
                    if kind == "http_500":
                        self.assertTrue(d["summary_bullets"][0].startswith("⚠️"))
                        continue

                    if max_items is not None and max_items > 0:
                        self.assertLessEqual(len(d["summary_bullets"]), max_items)
                        self.assertLessEqual(len(d["action_items"]), max_items)
                    elif kind in ("clean_json", "fenced_json", "prose_json"):
                        self.assertEqual(len(d["summary_bullets"]), 15)
                        self.assertEqual(len(d["action_items"]), 15)
                    elif kind == "fallback_bullets":
                        self.assertEqual(len(d["summary_bullets"]), 12)

    def test_rtl_scrubbing_and_chunking_matrix(self) -> None:
        def _has_rtl(ln: str) -> bool:
            s = ln
            if s.startswith("<blockquote>"):
                s = s[len("<blockquote>"):]
            return s.startswith("\u200F")

        header = tg._format_header(
            [{"stats": {"relevant_msgs": 5}}],
            meta={"message_limit": 50, "max_tasks": 8},
        )
        for line in header.splitlines():
            if line and not line.startswith("━"):
                self.assertTrue(_has_rtl(line), f"Missing RTL mark in header line: {line!r}")

        sample_digest = {
            "group_name": "Fırat Software +90 538 111 22 33",
            "stats": {
                "relevant_msgs": 4,
                "total_in_window": 18,
                "message_limit": 50,
                "senders": 3,
            },
            "summary_bullets": [
                "تواصلوا على 05381234567 بخصوص مشروع التخرج",
                "Exam schedule published for Software Engineering",
                "Sınav saati 10:00 olarak güncellendi",
            ],
            "announcements": [
                {
                    "title": "موعد امتحان Vize",
                    "date": "2026-11-26",
                    "details": "للاستفسار +90 555 987 65 43 في مبنى الكلية",
                }
            ],
            "action_items": ["تأكيد الحضور عبر نظام OBS اليوم"],
        }
        rendered = tg._format_digest(sample_digest)
        self.assertNotIn("05381234567", rendered)
        self.assertNotIn("538 111 22 33", rendered)
        self.assertNotIn("555 987 65 43", rendered)
        self.assertIn("[redacted]", rendered)

        for line in rendered.splitlines():
            if line and not line.startswith("━"):
                self.assertTrue(_has_rtl(line), f"Missing RTL mark in digest line: {line!r}")

        # Oversized digest (10,000+ chars) HTML-safe chunking invariant
        big_digest = {
            "group_name": "المجموعة الكبيرة",
            "stats": {"relevant_msgs": 200, "senders": 20},
            "summary_bullets": [f"نقطة طويلة رقم {i} " + ("تفاصيل مهمة جداً " * 8) for i in range(80)],
            "announcements": [],
            "action_items": [f"مهمة رقم {i}" for i in range(20)],
        }
        big_text = tg._format_digest(big_digest)
        self.assertGreater(len(big_text), 10000)
        chunks = tg._chunk_text(big_text, tg.MAX_MESSAGE_LENGTH)
        self.assertGreaterEqual(len(chunks), 3)
        self.assertTrue(all(len(c) <= tg.MAX_MESSAGE_LENGTH for c in chunks))
        for ch in chunks:
            self.assertEqual(ch.count("<blockquote>"), ch.count("</blockquote>"))
            self.assertEqual(ch.count("<b>"), ch.count("</b>"))
        self.assertEqual(
            "".join(tg._strip_html_tags(c).replace("\n", "") for c in chunks),
            tg._strip_html_tags(big_text).replace("\n", ""),
        )


class BotUIAndWebhookMatrixTests(tornado.testing.AsyncHTTPTestCase):
    """Test dashboard UI views, labels, and Tornado HTTP webhook routes."""

    def get_app(self):
        self.queue = asyncio.Queue()
        self.dummy_bot_app = SimpleNamespace(bot=None, update_queue=self.queue)
        return bot._make_tornado_app(self.dummy_bot_app, "secret-matrix-token")

    def test_dashboard_views_and_labels(self) -> None:
        self.assertEqual(bot._format_tasks_label(0), "تلقائي (ذكي)")
        self.assertEqual(bot._format_tasks_label(7), "حتى 7 نقطة/مهمة")
        for tw in ("6h", "12h", "24h", "48h", "168h", "since_last", "all", "custom"):
            self.assertTrue(bot._format_time_window_label(tw))
        self.assertEqual(bot._format_time_window_label("72h"), "آخر 72 ساعة")
        self.assertEqual(bot._format_time_window_label("mystery"), "mystery")

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "ui_prefs.json"
            groups = ["G1", "G2", "G3"]
            with mock.patch.object(settings, "USER_PREFS_STORE", store), mock.patch.object(
                settings, "WHATSAPP_GROUP_NAMES", groups
            ), mock.patch.object(bot, "WHATSAPP_GROUP_NAMES", groups):
                up.update_user_prefs("u-ui", {"message_limit": 80, "max_tasks": 6}, store_path=store)
                dash_txt = bot._render_dashboard_text("u-ui", pending_time={"time_window": "48h"})
                sett_txt = bot._render_settings_text("u-ui")
                self.assertIn("80 رسالة", dash_txt)
                self.assertIn("آخر 48 ساعة", dash_txt)
                self.assertIn("حتى 6 نقطة/مهمة", sett_txt)

                for view in ("main", "limit", "tasks", "time", "settings"):
                    kb = bot._build_keyboard("u-ui", view=view)
                    self.assertGreater(len(kb.inline_keyboard), 0)

    def test_webhook_http_matrix(self) -> None:
        for path in ("/", "/health"):
            resp = self.fetch(path, method="GET")
            self.assertEqual(resp.code, 200)
            self.assertEqual(json.loads(resp.body.decode("utf-8"))["status"], "ok")

        # Missing secret -> 403
        r_no_sec = self.fetch("/telegram-webhook", method="POST", body=b'{"update_id":1}')
        self.assertEqual(r_no_sec.code, 403)

        # Wrong secret -> 403
        r_bad_sec = self.fetch(
            "/telegram-webhook",
            method="POST",
            body=b'{"update_id":1}',
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        self.assertEqual(r_bad_sec.code, 403)

        # Invalid JSON -> 400
        r_bad_json = self.fetch(
            "/telegram-webhook",
            method="POST",
            body=b"{not-json",
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret-matrix-token"},
        )
        self.assertEqual(r_bad_json.code, 400)

        # Invalid UTF-8 -> 400
        r_bad_utf8 = self.fetch(
            "/telegram-webhook",
            method="POST",
            body=b"\xff\xfe",
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret-matrix-token"},
        )
        self.assertEqual(r_bad_utf8.code, 400)

        # Valid update -> 200 & enqueued
        r_ok = self.fetch(
            "/telegram-webhook",
            method="POST",
            body=b'{"update_id": 99}',
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret-matrix-token"},
        )
        self.assertEqual(r_ok.code, 200)
        self.assertEqual(self.queue.qsize(), 1)

        # Azure warmup probe -> 200
        r_robots = self.fetch("/robots933456.txt", method="GET")
        self.assertEqual(r_robots.code, 200)
        self.assertIn("User-agent:", r_robots.body.decode("utf-8"))


class EndToEndPipelineIntentTests(unittest.TestCase):
    """Test run_digest orchestration across time windows, limits, and noise-only cases."""

    def test_run_digest_scenarios(self) -> None:
        now = datetime.now(settings.LOCAL_TZ)
        sample_msgs = _make_sample_120_messages(now)

        scenarios = [
            {"time_window": "24h", "message_limit": 50, "max_tasks": 5},
            {"time_window": "168h", "message_limit": 10, "max_tasks": 0},
            {"time_window": "all", "message_limit": 100, "max_tasks": 10},
            {"time_window": "since_last", "message_limit": 30, "max_tasks": 4},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            art_dir = Path(tmp) / "digests"
            for idx, sc in enumerate(scenarios):
                with self.subTest(scenario=sc):
                    raw_groups = [
                        {
                            "group_id": "g1",
                            "group_name": "FÜ Yazılım",
                            "messages": list(sample_msgs),
                        }
                    ]

                    def _fake_summarize(grps, max_items=None, **_kwargs):
                        return [
                            {
                                "group_id": g["group_id"],
                                "group_name": g["group_name"],
                                "language": "mixed",
                                "time_window": {
                                    "start": g["messages"][0]["timestamp"],
                                    "end": g["messages"][-1]["timestamp"],
                                },
                                "stats": {"relevant_msgs": g["relevant_count"], "senders": 2},
                                "summary_bullets": ["نقطة ملخصة"],
                                "announcements": [],
                                "action_items": ["مهمة"],
                            }
                            for g in grps
                        ]

                    with mock.patch.object(dp, "DIGEST_ARTIFACTS_DIR", art_dir), mock.patch.object(
                        dp, "_wake_llm_server_async"
                    ), mock.patch.object(
                        dp, "_dispatch_fetch_messages", return_value=raw_groups
                    ), mock.patch.object(
                        dp, "get_last_processed", return_value=(now - timedelta(hours=12)).isoformat()
                    ), mock.patch.object(
                        dp, "summarize", side_effect=_fake_summarize
                    ) as m_sum, mock.patch.object(
                        dp, "send_digest", return_value=[{"group_id": "g1", "message_ids": [1], "status": "sent"}]
                    ) as m_send, mock.patch.object(
                        dp, "update_state"
                    ) as m_state, mock.patch.object(
                        dp, "cleanup_old_files", return_value=0
                    ):
                        req_id = f"req-{idx}"
                        out = dp.run_digest({
                            "request_id": req_id,
                            "telegram_chat_id": "6189175988",
                            "command": "/furat_digest",
                            "groups_scope": "list",
                            "groups_list": ["FÜ Yazılım"],
                            **sc,
                        })

                    self.assertEqual(out["status"], "success")
                    m_sum.assert_called_once()
                    self.assertEqual(m_sum.call_args.kwargs.get("max_items"), sc["max_tasks"])
                    m_send.assert_called_once()
                    meta = m_send.call_args.kwargs.get("meta")
                    self.assertEqual(meta["message_limit"], sc["message_limit"])
                    self.assertEqual(meta["max_tasks"], sc["max_tasks"])
                    self.assertEqual(meta["time_window"], sc["time_window"])
                    m_state.assert_called_once()
                    self.assertTrue((art_dir / f"{req_id}.json").exists())

    def test_run_digest_noise_only_returns_no_relevant_messages(self) -> None:
        now = datetime.now(settings.LOCAL_TZ)
        noise_only = [
            {
                "group_id": "g1",
                "group_name": "G1",
                "messages": [
                    {
                        "msg_id": "n1",
                        "timestamp": (now - timedelta(minutes=10)).isoformat(),
                        "sender": "X",
                        "text": "تمام",
                        "reply_to": None,
                    },
                    {
                        "msg_id": "n2",
                        "timestamp": (now - timedelta(minutes=5)).isoformat(),
                        "sender": "Y",
                        "text": "Teşekkürler",
                        "reply_to": None,
                    },
                ],
            }
        ]
        with mock.patch.object(dp, "SEND_EMPTY_GROUPS", False), mock.patch.object(
            dp, "_wake_llm_server_async"
        ), mock.patch.object(
            dp, "_dispatch_fetch_messages", return_value=noise_only
        ), mock.patch(
            "execution.telegram_send_digest._send_message", return_value=1
        ) as m_msg:
            res = dp.run_digest({
                "request_id": "noise-case",
                "telegram_chat_id": "6189175988",
                "time_window": "24h",
                "message_limit": 50,
            })
        self.assertEqual(res, {"status": "success", "details": "no_relevant_messages"})
        m_msg.assert_called_once()


class AuditRegressionTests(unittest.TestCase):
    """Regression tests for real issues surfaced by live Azure QA audits."""

    def test_reasoning_block_and_prompt_leak_rejected(self) -> None:
        group = {
            "group_id": "g-leak",
            "group_name": "Yazılım 2. Öğretim 3. Sınıf",
            "dominant_language": "tr",
            "relevant_count": 2,
            "unique_senders": 2,
            "messages": [
                {"timestamp": "2026-11-24T08:00:00+03:00", "sender": "A", "text": "Vize sınavı"},
                {"timestamp": "2026-11-24T08:05:00+03:00", "sender": "B", "text": "Debsis notları"},
            ],
        }

        think_wrapped = (
            "<think>Internal reasoning about the group messages</think>\n"
            + json.dumps({
                "summary_bullets": ["ملخص امتحان البرمجة في قاعة المعمل"],
                "announcements": [],
                "action_items": [],
            }, ensure_ascii=False)
        )
        leaked_reasoning = (
            "The user wants a professional summary of 48 WhatsApp messages from a university group.\n"
            "Constraints:\n"
            "Output ONLY valid JSON, no markdown code blocks, no comments.\n"
            "Must reflect ALL 48 messages, not just one."
        )

        # Case 1: <think> wrapper stripped cleanly and Arabic JSON succeeds
        ok_resp = mock.Mock(
            status_code=200,
            is_success=True,
            text=think_wrapped,
            json=lambda: {"choices": [{"message": {"content": think_wrapped}}]},
        )
        ok_client = mock.MagicMock()
        ok_client.__enter__.return_value = ok_client
        ok_client.post.return_value = ok_resp
        with mock.patch.object(sg, "FREELLMAPI_API_KEY", "unit-key"), mock.patch.object(
            sg.httpx, "Client", return_value=ok_client
        ):
            out_ok = sg.summarize([group])
        self.assertEqual(out_ok[0]["summary_bullets"], ["ملخص امتحان البرمجة في قاعة المعمل"])

        # Case 2: Raw English chain-of-thought leak is rejected instead of sent to Telegram
        leak_resp = mock.Mock(
            status_code=200,
            is_success=True,
            text=leaked_reasoning,
            json=lambda: {"choices": [{"message": {"content": leaked_reasoning}}]},
        )
        leak_client = mock.MagicMock()
        leak_client.__enter__.return_value = leak_client
        leak_client.post.return_value = leak_resp
        with mock.patch.object(sg, "FREELLMAPI_API_KEY", "unit-key"), mock.patch.object(
            sg.httpx, "Client", return_value=leak_client
        ), mock.patch.object(sg.time, "sleep"):
            out_err = sg.summarize([group])
        self.assertTrue(out_err[0]["summary_bullets"][0].startswith("⚠️"))

    def test_arabic_template_placeholder_echo_rejected_and_retried(self) -> None:
        group = {
            "group_id": "g-tpl",
            "group_name": "Yazılım 2. Öğretim 3. Sınıf",
            "dominant_language": "tr",
            "relevant_count": 2,
            "unique_senders": 2,
            "messages": [
                {"timestamp": "2026-11-27T17:12:35+03:00", "sender": "Ferhat", "text": "Hoca 17:25'te derse başlanıcak dedi"},
                {"timestamp": "2026-11-27T17:37:06+03:00", "sender": "Uğur", "text": "Algo analiz"},
            ],
        }

        for sem in (True, False):
            prompt_txt = sg._build_prompt(group, message_types=["cancellations", "files_slides"], semantic_filter=sem)
            self.assertNotIn("نقطة بالعربية 1", prompt_txt)
            self.assertNotIn("عنوان بالعربية", prompt_txt)
            self.assertNotIn("مطلوب بالعربية 1", prompt_txt)

        placeholder_payload = {
            "has_matching_content": True,
            "matched_msg_numbers": [1, 2],
            "summary_bullets": ["نقطة بالعربية 1"],
            "announcements": [
                {"title": "عنوان بالعربية", "date": "تاريخ اختياري أو null", "details": "تفاصيل بالعربية"}
            ],
            "action_items": ["مطلوب بالعربية 1"],
        }
        self.assertTrue(sg._result_looks_invalid(placeholder_payload))

        real_payload = {
            "has_matching_content": True,
            "matched_msg_numbers": [1],
            "summary_bullets": ["أبلغ المدرس عن بدء محاضرة Algo analiz الساعة 17:25"],
            "announcements": [
                {"title": "موعد محاضرة Algo analiz", "date": "null", "details": "تبدأ المحاضرة الساعة 17:25"}
            ],
            "action_items": [],
        }

        bad_json_str = json.dumps(placeholder_payload, ensure_ascii=False)
        good_json_str = json.dumps(real_payload, ensure_ascii=False)
        bad_resp = mock.Mock(
            status_code=200,
            is_success=True,
            text=bad_json_str,
            json=lambda: {"model": "weak-free-model", "choices": [{"message": {"content": bad_json_str}}]},
        )
        good_resp = mock.Mock(
            status_code=200,
            is_success=True,
            text=good_json_str,
            json=lambda: {"model": "better-free-model", "choices": [{"message": {"content": good_json_str}}]},
        )
        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.post.side_effect = [bad_resp, good_resp]

        with mock.patch.object(sg, "FREELLMAPI_API_KEY", "unit-key"), mock.patch.object(
            sg.httpx, "Client", return_value=fake_client
        ), mock.patch.object(sg.time, "sleep"):
            out = sg.summarize([group], message_types=["cancellations", "files_slides"], semantic_filter=True)

        self.assertEqual(len(out), 1)
        self.assertEqual(fake_client.post.call_count, 2)
        self.assertEqual(out[0]["summary_bullets"], ["أبلغ المدرس عن بدء محاضرة Algo analiz الساعة 17:25"])
        self.assertIsNone(out[0]["announcements"][0]["date"])

    def test_model_fallback_chain_rotates_past_429_and_reasoning_leaks(self) -> None:
        sg._reset_model_cooldowns()
        self.assertEqual(
            sg._resolve_model_chain("auto")[:3],
            ["nemotron-3.5-super-vl", "mistral-small-3.2-24b", "nemotron-3.5-lightning"],
        )
        self.assertEqual(sg._resolve_model_chain("auto")[-1], "auto")
        self.assertEqual(sg._resolve_model_chain("custom-model")[0], "custom-model")

        group = {
            "group_id": "g-chain",
            "group_name": "Yazılım 2. Öğretim 3. Sınıf",
            "dominant_language": "tr",
            "relevant_count": 2,
            "unique_senders": 2,
            "messages": [
                {"timestamp": "2026-11-26T10:00:00+03:00", "sender": "Ali", "text": "Mikro lab iptal"},
                {"timestamp": "2026-11-26T10:05:00+03:00", "sender": "Veli", "text": "Mikro lab yokmuş"},
            ],
        }

        sent_models: list[str] = []
        sent_payloads: list[dict[str, Any]] = []
        resp_429 = mock.Mock(status_code=429, is_success=False, text="rate_limited")
        resp_reason = mock.Mock(
            status_code=200,
            is_success=True,
            text="Here's a thinking process",
            json=lambda: {
                "model": "mistral-small-3.2-24b",
                "choices": [{"message": {"content": "Here's a thinking process:\n1. Analyze User Request..."}}],
            },
        )
        valid_json = json.dumps(
            {
                "has_matching_content": True,
                "matched_msg_numbers": [1, 2],
                "summary_bullets": ["إلغاء درس الميكرو.", "إلغاء درس الميكرو"],
                "announcements": [],
                "action_items": ["تأكيد الموعد الجديد.", "تأكيد الموعد الجديد"],
            },
            ensure_ascii=False,
        )
        resp_ok = mock.Mock(
            status_code=200,
            is_success=True,
            text=valid_json,
            json=lambda: {
                "model": "llama-3.3-70b",
                "choices": [{"message": {"content": valid_json}}],
            },
        )
        resps = iter([resp_429, resp_reason, resp_ok])

        def _fake_post(_url, headers=None, json=None):
            sent_payloads.append(dict(json or {}))
            sent_models.append((json or {}).get("model", ""))
            return next(resps)

        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.post.side_effect = _fake_post

        with mock.patch.object(sg, "FREELLMAPI_API_KEY", "unit-key"), mock.patch.object(
            sg, "FREELLMAPI_MODEL", "auto"
        ), mock.patch.object(sg.httpx, "Client", return_value=fake_client):
            out = sg.summarize([group], message_types=["cancellations"], semantic_filter=True)

        self.assertEqual(fake_client.post.call_count, 3)
        self.assertEqual(
            sent_models,
            ["nemotron-3.5-super-vl", "mistral-small-3.2-24b", "nemotron-3.5-lightning"],
        )
        self.assertEqual(sent_payloads[0].get("reasoning_effort"), "none")
        self.assertNotIn("reasoning_effort", sent_payloads[1])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["summary_bullets"], ["إلغاء درس الميكرو."])
        self.assertEqual(out[0]["action_items"], ["تأكيد الموعد الجديد."])

    def test_parse_llm_json_recovers_json_after_reasoning_and_normalizes_keys(self) -> None:
        raw = (
            "Let me think about {foo} first.\n"
            "Draft notes {bar: 1}\n"
            + json.dumps({
                "has_matching_content": True,
                "matched_msg_numbers": [1],
                "summary": ["إعلان امتحان مقرر VTYS في القاعة B204"],
                "announcements": [{"title": "موعد الامتحان", "date": "2026-12-05", "details": "الساعة 14:00"}],
                "tasks": ["مراجعة أسئلة الدورات السابقة"],
            }, ensure_ascii=False)
        )
        parsed = sg._parse_llm_json(raw)
        self.assertEqual(parsed["summary_bullets"], ["إعلان امتحان مقرر VTYS في القاعة B204"])
        self.assertEqual(parsed["action_items"], ["مراجعة أسئلة الدورات السابقة"])
        self.assertFalse(sg._result_looks_invalid(parsed))

    def test_model_cooldown_skips_rate_limited_models(self) -> None:
        sg._reset_model_cooldowns()
        try:
            sg._record_model_cooldown(
                "qwen2.5-vl-72b",
                429,
                '{"error":{"message":"All models exhausted. Soonest reset ~18h."}}',
            )
            filtered = sg._filter_cooled_models(["qwen2.5-vl-72b", "free-router", "kilo-auto"])
            self.assertEqual(filtered, ["free-router", "kilo-auto"])
        finally:
            sg._reset_model_cooldowns()

    def test_compact_multicategory_prompt_avoids_verbose_essay_bloat(self) -> None:
        msgs = [
            {
                "msg_id": f"m{i}",
                "timestamp": f"2026-11-28T10:{i % 60:02d}:00+03:00",
                "sender": "Student",
                "text": f"Engin hoca Yapay zeka lab {i} iptal edildi",
                "stage1_hit": (i % 2 == 0),
            }
            for i in range(23)
        ]
        group = {
            "group_id": "y4",
            "group_name": "Yazılım(İÖ) 4. Sınıf",
            "dominant_language": "tr",
            "relevant_count": 23,
            "total_in_window": 23,
            "unique_senders": 10,
            "messages": msgs,
        }
        multi_prompt = sg._build_prompt(
            group,
            message_types=["professors", "courses", "cancellations", "files_slides"],
            semantic_filter=True,
            compact=False,
        )
        self.assertLess(len(multi_prompt), 3500)
        self.assertNotIn("نقطة بالعربية 1", multi_prompt)
        compact_prompt = sg._build_prompt(
            group,
            message_types=["professors", "courses", "cancellations", "files_slides"],
            semantic_filter=True,
            compact=True,
        )
        self.assertLess(len(compact_prompt), len(multi_prompt))

    def test_pipeline_uses_clean_arabic_extractive_fallback_when_all_llms_fail(self) -> None:
        now = datetime.now(settings.LOCAL_TZ)
        raw_groups = [
            {
                "group_id": "g-y4",
                "group_name": "Yazılım(İÖ) 4. Sınıf",
                "messages": [
                    {
                        "msg_id": "y1",
                        "timestamp": (now - timedelta(hours=2)).isoformat(),
                        "sender": "حسين",
                        "text": "Engin hoca ders yapmayacak bilginize 05381234567",
                        "reply_to": None,
                        "quoted_text": "",
                    },
                    {
                        "msg_id": "y2",
                        "timestamp": (now - timedelta(hours=1)).isoformat(),
                        "sender": "Ali",
                        "text": "[ملف: YapayZeka_Odev.pdf] 2026-12-01",
                        "reply_to": None,
                        "quoted_text": "",
                    },
                ],
            }
        ]
        sg._reset_model_cooldowns()
        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.post.side_effect = sg.httpx.ReadTimeout("upstream stalled")

        sent_digests: list[dict] = []

        def _capture_send(_cid, digests, meta=None):
            sent_digests.extend(digests)
            return [{"group_id": d["group_id"], "status": "sent", "message_ids": [1]} for d in digests]

        with tempfile.TemporaryDirectory() as tmp:
            art_dir = Path(tmp) / "digests"
            with mock.patch.object(dp, "DIGEST_ARTIFACTS_DIR", art_dir), mock.patch.object(
                dp, "_wake_llm_server_async"
            ), mock.patch.object(
                dp, "_dispatch_fetch_messages", return_value=raw_groups
            ), mock.patch.object(
                sg, "FREELLMAPI_API_KEY", "unit-key"
            ), mock.patch.object(
                sg.httpx, "Client", return_value=fake_client
            ), mock.patch.object(
                dp, "send_digest", side_effect=_capture_send
            ), mock.patch.object(
                dp, "update_state"
            ) as m_state, mock.patch.object(
                dp, "cleanup_old_files", return_value=0
            ):
                res = dp.run_digest({
                    "request_id": "req-ext-fb",
                    "telegram_chat_id": "6189175988",
                    "time_window": "24h",
                    "message_limit": 50,
                    "max_tasks": 0,
                    "message_types": ["professors", "cancellations", "files_slides"],
                })

        self.assertEqual(res["status"], "success")
        self.assertEqual(len(sent_digests), 1)
        dg = sent_digests[0]
        self.assertEqual(dg["generation_mode"], "extractive_fallback")
        self.assertFalse(any(str(b).startswith("⚠️") for b in dg["summary_bullets"]))
        rendered = tg._format_digest(dg)
        self.assertNotIn("05381234567", rendered)
        self.assertIn("2026-12-01", rendered)
        for line in rendered.splitlines():
            if line and not line.startswith("━"):
                chk = line[len("<blockquote>"):] if line.startswith("<blockquote>") else line
                self.assertTrue(chk.startswith("\u200F"), f"Missing RTL mark: {line!r}")
        m_state.assert_not_called()

    def test_digest_layout_spacing_bidi_date_line_and_bold_topics(self) -> None:
        digest = {
            "group_name": "Yazılım(İÖ) 4. Sınıf",
            "stats": {
                "relevant_msgs": 5,
                "total_in_window": 23,
                "message_limit": 100,
                "senders": 12,
                "category_counts": {"attendance_codes": 9, "courses": 7},
            },
            "summary_bullets": [
                "**مختبر الذكاء الاصطناعي:** تأكد انعقاد المختبر وتوجه الطلاب للقاعة مع تسجيل الحضور 05381234567.",
                "تقرير Colab: ربط الزملاء التطبيق 4.4 بملف diabetes.csv وتطبيق YSA_Dense لتسهيل الحل.",
            ],
            "announcements": [
                {
                    "title": "**واجب الذكاء الاصطناعي والأنظمة الخبيرة**",
                    "date": "2026-11-27",
                    "details": "التسليم عبر *Classroom* للتمرين 11 و12 و13 حتى الساعة 23:59.",
                },
                {
                    "title": "**واجب الذكاء الاصطناعي والأنظمة الخبيرة**",
                    "date": "2026-11-27",
                    "details": "التسليم عبر *Classroom* للتمرين 11 و12 و13 حتى الساعة 23:59.",
                },
            ],
            "action_items": ["**إحضار وثيقة التدريب الميداني** للتوقيع من الأستاذ Resul."],
        }
        sanitized = sg._sanitize_llm_result(digest)
        self.assertEqual(len(sanitized["announcements"]), 1)
        self.assertNotIn("**", sanitized["summary_bullets"][0])
        self.assertNotIn("*", sanitized["announcements"][0]["details"])

        digest_clean = {**digest, **sanitized}
        rendered = tg._format_digest(digest_clean)
        lines = rendered.splitlines()

        # Titled Arabic bullets split cleanly onto framed HTML numbered headline + indented body
        self.assertIn("<b>مختبر الذكاء الاصطناعي:</b>", rendered)
        self.assertIn("1. 🔔 <b>واجب الذكاء الاصطناعي والأنظمة الخبيرة</b>", "\n".join(lines))
        # Date sits on its own dedicated RTL line rather than scrambled inline
        self.assertIn("\u200F   🗓 الموعد: 2026-11-27", lines)
        self.assertIn("\u200F   ↳ التسليم عبر Classroom للتمرين 11 و12 و13 حتى الساعة 23:59.</blockquote>", lines)
        self.assertIn("<blockquote>\u200F1. ✅ إحضار وثيقة التدريب الميداني للتوقيع من الأستاذ Resul.</blockquote>", lines)
        # Phone scrubbed, unbalanced underscore cleaned, HTML tags strictly balanced
        self.assertNotIn("05381234567", rendered)
        self.assertIn("[redacted]", rendered)
        self.assertEqual(rendered.count("<blockquote>"), rendered.count("</blockquote>"))
        self.assertEqual(rendered.count("<b>"), rendered.count("</b>"))
        for ln in lines:
            if ln and not ln.startswith("━"):
                chk = ln[len("<blockquote>"):] if ln.startswith("<blockquote>") else ln
                self.assertTrue(chk.startswith("\u200F"), f"Missing RTL mark: {ln!r}")

    def test_latest_archived_timestamps_scoped_to_selected_groups(self) -> None:
        from execution import whatsapp_neonize as wn

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db_path = data_dir / "wa_messages.db"
            conn = wn._init_archive_db(db_path)
            try:
                wn._upsert_group(conn, "g1@g.us", "Yazılım 2. Öğretim 3. Sınıf", commit=False)
                wn._upsert_group(conn, "g2@g.us", "Yazılım(İÖ) 4. Sınıf", commit=False)
                wn._upsert_group(conn, "g3@g.us", "FÜ 2B Yazılım Teknoloji Fakültesi", commit=False)
                wn._upsert_message(
                    conn,
                    group_jid="g1@g.us",
                    msg_id="m1",
                    sender="A",
                    sender_id="1",
                    text="msg1",
                    ts_epoch=1795820727,  # 2026-11-28 02:05 (+3)
                    commit=False,
                )
                wn._upsert_message(
                    conn,
                    group_jid="g2@g.us",
                    msg_id="m2",
                    sender="B",
                    sender_id="2",
                    text="msg2",
                    ts_epoch=1795805160,  # 2026-11-27 21:46 (+3)
                    commit=False,
                )
                wn._upsert_message(
                    conn,
                    group_jid="g3@g.us",
                    msg_id="m3",
                    sender="C",
                    sender_id="3",
                    text="msg3",
                    ts_epoch=1795872840,  # 2026-11-28 16:34 (+3) — must NOT leak to selected groups
                    commit=False,
                )
                conn.commit()
            finally:
                conn.close()

            scoped = wn.get_latest_archived_timestamps_by_group(
                ["Yazılım 2. Öğretim 3. Sınıf", "Yazılım(İÖ) 4. Sınıf"],
                data_dir=data_dir,
            )
            self.assertEqual(set(scoped.keys()), {"Yazılım 2. Öğretim 3. Sınıf", "Yazılım(İÖ) 4. Sınıf"})
            self.assertNotIn("FÜ 2B Yazılım Teknoloji Fakültesi", scoped)
            self.assertNotIn("16:34", " ".join(scoped.values()))

    def test_empty_window_notice_uses_per_group_timestamps_and_expand_buttons(self) -> None:
        raw_empty = [
            {"group_id": "g1", "group_name": "Yazılım 2. Öğretim 3. Sınıf", "messages": []},
            {"group_id": "g2", "group_name": "Yazılım(İÖ) 4. Sınıf", "messages": []},
        ]
        fake_scoped = {
            "Yazılım 2. Öğretim 3. Sınıf": "2026-11-28T02:05:27+03:00",
            "Yazılım(İÖ) 4. Sınıf": "2026-11-27T21:46:00+03:00",
        }
        with mock.patch.object(dp, "SEND_EMPTY_GROUPS", False), mock.patch.object(
            dp, "WHATSAPP_SOURCE", "neonize"
        ), mock.patch.object(
            dp, "_wake_llm_server_async"
        ), mock.patch.object(
            dp, "_dispatch_fetch_messages", return_value=raw_empty
        ), mock.patch(
            "execution.whatsapp_neonize.get_latest_archived_timestamps_by_group",
            return_value=fake_scoped,
        ), mock.patch(
            "execution.telegram_send_digest._send_message", return_value=1
        ) as m_send:
            res = dp.run_digest({
                "request_id": "empty-6h-scoped",
                "telegram_chat_id": "6189175988",
                "time_window": "6h",
                "message_limit": 100,
                "message_types": ["professors", "courses", "cancellations", "files_slides"],
            })

        self.assertEqual(res, {"status": "success", "details": "no_relevant_messages"})
        m_send.assert_called_once()
        notice_txt = m_send.call_args.args[1]
        markup = m_send.call_args.kwargs.get("reply_markup")
        self.assertIn("لم تصل أي رسائل جديدة", notice_txt)
        self.assertIn("بتاريخ 2026-11-28 الساعة 02:05", notice_txt)
        self.assertIn("بتاريخ 2026-11-27 الساعة 21:46", notice_txt)
        for ln in notice_txt.splitlines():
            if ln:
                self.assertTrue(ln.startswith("\u200F"), f"Missing RTL mark: {ln!r}")
        cbs = [btn["callback_data"] for row in markup["inline_keyboard"] for btn in row]
        self.assertEqual(cbs, ["run_tw:24h", "run_tw:48h", "run_tw:168h", "back_main"])

        # Verify Stage-2 context builder stays compact on large 90-message streams
        big_raw = {
            "group_id": "g-big",
            "group_name": "Yazılım 2. Öğretim 3. Sınıf",
            "messages": [
                {
                    "msg_id": f"m{i}",
                    "timestamp": f"2026-11-27T10:{i % 60:02d}:00+03:00",
                    "sender": f"User{i}",
                    "text": ("Vtys lab iptal edildi yarın yok" if i in (10, 30, 50, 70, 85) else f"Merhaba arkadaşlar nasılsınız mesaj {i}"),
                    "reply_to": None,
                }
                for i in range(90)
            ],
        }
        stage1_big = fm.select_important_messages(
            [big_raw], settings.get_effective_keywords(), message_limit=100, message_types=["cancellations"]
        )[0]
        ctx_big = fm.build_semantic_context_group(big_raw, stage1_big, message_limit=100)
        self.assertLessEqual(len(ctx_big["messages"]), 40)
        self.assertGreaterEqual(len(ctx_big["messages"]), stage1_big["relevant_count"])

    def test_phone_scrubber_preserves_dates_and_redacts_phones(self) -> None:
        sample = (
            "موعد الامتحان 2026-11-24 ونتائج 24-11-2026 من 10:00 - 12:00، "
            "للتواصل +90 538 123 45 67 أو 05381234567."
        )
        scrubbed = tg._scrub_phone_numbers(sample)
        self.assertIn("2026-11-24", scrubbed)
        self.assertIn("24-11-2026", scrubbed)
        self.assertIn("10:00 - 12:00", scrubbed)
        self.assertNotIn("538 123 45 67", scrubbed)
        self.assertNotIn("05381234567", scrubbed)
        self.assertEqual(scrubbed.count("[redacted]"), 2)

    def test_header_displays_time_window_and_zero_hour_arg_fallback(self) -> None:
        hdr = tg._format_header(
            [{"stats": {"relevant_msgs": 4}}],
            meta={"time_window": "48h", "message_limit": 50},
        )
        self.assertIn("الفترة: آخر 48 ساعة", hdr)
        self.assertEqual(bot._parse_args(["0h"]), {"time_window": "24h"})

    def test_new_firat_keywords_matched(self) -> None:
        groups = [
            {
                "group_id": "g-kw",
                "group_name": "FÜ",
                "messages": [
                    {
                        "msg_id": "k1",
                        "timestamp": "2026-11-24T08:00:00+03:00",
                        "sender": "S1",
                        "text": "السلام عليكم حدا عنده فيزيك لاب ؟",
                        "reply_to": None,
                    },
                    {
                        "msg_id": "k2",
                        "timestamp": "2026-11-24T08:05:00+03:00",
                        "sender": "S2",
                        "text": "Yaratımsal desenler",
                        "reply_to": None,
                    },
                    {
                        "msg_id": "k3",
                        "timestamp": "2026-11-24T08:10:00+03:00",
                        "sender": "S3",
                        "text": "Debsis duyuru",
                        "reply_to": None,
                    },
                ],
            }
        ]
        res = fm.filter_messages(groups, settings.get_effective_keywords())
        kept = [m["msg_id"] for m in res[0]["messages"]]
        self.assertEqual(kept, ["k1", "k2", "k3"])

    def test_deploy_zip_maps_azure_requirements_and_excludes_secrets(self) -> None:
        import zipfile
        import scripts.bot_qa_audit as qa

        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "deploy.zip"
            count = qa._build_deploy_zip(zpath)
            self.assertGreater(count, 5)
            with zipfile.ZipFile(zpath, "r") as zf:
                names = zf.namelist()
                self.assertIn("requirements.txt", names)
                self.assertNotIn("requirements-azure.txt", names)
                self.assertNotIn(".env", names)
                req_bytes = zf.read("requirements.txt")
                self.assertEqual(req_bytes, (PROJECT_ROOT / "requirements-azure.txt").read_bytes())
                self.assertIn(b"tornado", req_bytes)
                self.assertIn(b"neonize", req_bytes)
                self.assertNotIn(b"selenium", req_bytes)
                for forbidden_prefix in ("tests/", "scripts/", "logs/", ".tmp/", ".venv/"):
                    self.assertFalse(
                        any(n.startswith(forbidden_prefix) for n in names),
                        f"Forbidden path prefix {forbidden_prefix} found in deploy zip",
                    )


class MessageTypesMatrixTests(unittest.TestCase):
    """Exhaustive tests for the 10 message-type categories, priorities, UI, and pipeline."""

    def _sample_category_messages(self, base: datetime) -> list[dict]:
        return [
            {
                "msg_id": "cat_prof",
                "timestamp": (base - timedelta(hours=8)).isoformat(),
                "sender": "S1",
                "text": "Özal hoca yarın ofiste görüşme yapacağını söyledi.",
                "reply_to": None,
            },
            {
                "msg_id": "cat_course",
                "timestamp": (base - timedelta(hours=7)).isoformat(),
                "sender": "S2",
                "text": "مادة الديفرنسيال أو Diferansiyel وVTYS هذا الأسبوع.",
                "reply_to": None,
            },
            {
                "msg_id": "cat_cancel",
                "timestamp": (base - timedelta(hours=6)).isoformat(),
                "sender": "S3",
                "text": "Bugün ders olmayacaktır, محاضرة اليوم ملغاة ومؤجلة للأسبوع القادم.",
                "reply_to": None,
            },
            {
                "msg_id": "cat_cancel_reply",
                "timestamp": (base - timedelta(hours=5, minutes=50)).isoformat(),
                "sender": "S4",
                "text": "تمام يعطيك العافية على التوضيح",
                "reply_to": "cat_cancel",
            },
            {
                "msg_id": "cat_holiday",
                "timestamp": (base - timedelta(hours=5)).isoformat(),
                "sender": "S5",
                "text": "أعلنت الجامعة عطلة رسمية — Resmi tatil sebebiyle yarın ders yokmuş.",
                "reply_to": None,
            },
            {
                "msg_id": "cat_exam",
                "timestamp": (base - timedelta(hours=4)).isoformat(),
                "sender": "S6",
                "text": "حل أسئلة الدورات السابقة وامتحان Vize الأسبوع المقبل.",
                "reply_to": None,
            },
            {
                "msg_id": "cat_assign",
                "timestamp": (base - timedelta(hours=3)).isoformat(),
                "sender": "S7",
                "text": "آخر موعد تسليم الواجب ومشروع التخرج ödev teslim على GitHub.",
                "reply_to": None,
            },
            {
                "msg_id": "cat_attend",
                "timestamp": (base - timedelta(hours=2)).isoformat(),
                "sender": "S8",
                "text": "كود الحضور yoklama kodu 8X2P الآن في قاعة Amfi 2.",
                "reply_to": None,
            },
            {
                "msg_id": "cat_files",
                "timestamp": (base - timedelta(hours=1, minutes=30)).isoformat(),
                "sender": "S9",
                "text": "ملف سلايدات المقرر على Debsis: https://obs.firat.edu.tr/slides.pdf",
                "reply_to": None,
            },
            {
                "msg_id": "cat_admin",
                "timestamp": (base - timedelta(hours=1)).isoformat(),
                "sender": "S10",
                "text": "تثبيت التسجيل في نظام OBS واستمارة السكن KYK.",
                "reply_to": None,
            },
            {
                "msg_id": "cat_noise",
                "timestamp": (base - timedelta(minutes=10)).isoformat(),
                "sender": "S11",
                "text": "شباب طلاب الجامعة مرحبا كيفكم اليوم",
                "reply_to": None,
            },
        ]

    def test_classify_all_nine_categories_and_priority_ranking(self) -> None:
        base = datetime(2026, 11, 24, 10, 0, tzinfo=settings.LOCAL_TZ)
        msgs = self._sample_category_messages(base)
        expected = {
            "cat_prof": "professors",
            "cat_course": "courses",
            "cat_cancel": "cancellations",
            "cat_holiday": "holidays",
            "cat_exam": "exams_questions",
            "cat_assign": "assignments_projects",
            "cat_attend": "attendance_codes",
            "cat_files": "files_slides",
            "cat_admin": "admin_student_life",
        }
        by_id = {m["msg_id"]: m for m in msgs}
        for mid, cat_key in expected.items():
            with self.subTest(msg_id=mid, expected_category=cat_key):
                cats = fm.classify_message_categories(by_id[mid]["text"])
                self.assertIn(cat_key, cats)

        # Arabic boundary guard: "طلاب" must NOT falsely match "لاب" (attendance_codes)
        noise_cats = fm.classify_message_categories(by_id["cat_noise"]["text"])
        self.assertNotIn("attendance_codes", noise_cats)

        # In all_important mode with cap=3, high-priority cancellations/holidays/exams win
        groups = [{"group_id": "g1", "group_name": "FÜ Yazılım", "messages": msgs}]
        ranked = fm.select_important_messages(
            groups, settings.get_effective_keywords(), message_limit=3, message_types=["all_important"]
        )
        picked_ids = {m["msg_id"] for m in ranked[0]["messages"]}
        self.assertIn("cat_cancel", picked_ids)
        self.assertIn("cat_holiday", picked_ids)
        self.assertEqual(ranked[0]["selected_message_types"], ["all_important"])
        self.assertTrue(ranked[0]["category_counts"])

    def test_specific_message_type_filtering_and_reply_threads(self) -> None:
        base = datetime(2026, 11, 24, 10, 0, tzinfo=settings.LOCAL_TZ)
        msgs = self._sample_category_messages(base)
        groups = [{"group_id": "g1", "group_name": "FÜ Yazılım", "messages": msgs}]

        # Single category sweep across all 9 specific types
        single_expected = {
            "professors": "cat_prof",
            "courses": "cat_course",
            "cancellations": "cat_cancel",
            "holidays": "cat_holiday",
            "exams_questions": "cat_exam",
            "assignments_projects": "cat_assign",
            "attendance_codes": "cat_attend",
            "files_slides": "cat_files",
            "admin_student_life": "cat_admin",
        }
        for cat_key, required_id in single_expected.items():
            with self.subTest(category=cat_key):
                out = fm.select_important_messages(
                    groups,
                    settings.get_effective_keywords(),
                    message_limit=50,
                    message_types=[cat_key],
                )
                picked_ids = [m["msg_id"] for m in out[0]["messages"]]
                self.assertIn(required_id, picked_ids)
                self.assertNotIn("cat_noise", picked_ids)
                if cat_key == "cancellations":
                    # Connected reply thread to cancellation must be preserved
                    self.assertIn("cat_cancel_reply", picked_ids)

        # Combined filter: cancellations + holidays keeps both
        combo = fm.select_important_messages(
            groups,
            settings.get_effective_keywords(),
            message_limit=50,
            message_types=["cancellations", "holidays"],
        )
        combo_ids = {m["msg_id"] for m in combo[0]["messages"]}
        self.assertEqual(combo_ids, {"cat_cancel", "cat_cancel_reply", "cat_holiday"})

        # Unmatched category returns 0 selected messages
        no_holiday_groups = [
            {
                "group_id": "g2",
                "group_name": "OnlyProf",
                "messages": [msgs[0]],
            }
        ]
        empty_out = fm.select_important_messages(
            no_holiday_groups,
            settings.get_effective_keywords(),
            message_limit=50,
            message_types=["holidays"],
        )
        self.assertEqual(empty_out[0]["relevant_count"], 0)

    def test_user_prefs_and_bot_types_ui_view(self) -> None:
        self.assertEqual(settings.normalize_message_types(None), ["all_important"])
        self.assertEqual(
            settings.normalize_message_types(["all_important", "holidays", "professors"]),
            ["professors", "holidays"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "prefs_types.json"
            with mock.patch.object(settings, "USER_PREFS_STORE", store), mock.patch.object(
                settings, "WHATSAPP_GROUP_NAMES", ["G1", "G2"]
            ), mock.patch.object(bot, "WHATSAPP_GROUP_NAMES", ["G1", "G2"]):
                p = up.update_user_prefs(
                    "u-types",
                    {"message_types": ["cancellations", "holidays"]},
                    store_path=store,
                )
                self.assertEqual(p["message_types"], ["cancellations", "holidays"])
                self.assertIn("نوع الرسائل", bot._render_dashboard_text("u-types"))
                self.assertIn("نوع الرسائل", bot._render_settings_text("u-types"))

                kb_types = bot._build_keyboard("u-types", view="types")
                cbs = [
                    btn.callback_data
                    for row in kb_types.inline_keyboard
                    for btn in row
                ]
                for key in settings.MESSAGE_TYPE_DEFS:
                    self.assertIn(f"mt:{key}", cbs)

        hdr = tg._format_header(
            [{"stats": {"relevant_msgs": 3}}],
            meta={
                "time_window": "24h",
                "message_limit": 50,
                "message_types": ["cancellations", "holidays"],
            },
        )
        self.assertIn("النوع:", hdr)
        self.assertIn("إلغاء/تأجيل", hdr)

        body = tg._format_digest({
            "group_name": "G1",
            "stats": {
                "relevant_msgs": 3,
                "senders": 2,
                "category_counts": {"cancellations": 2, "holidays": 1},
            },
            "summary_bullets": ["نقطة"],
            "announcements": [],
            "action_items": [],
        })
        self.assertIn("أبرز الفئات:", body)
        self.assertIn("إلغاء/تأجيل (2)", body)

    def test_run_digest_forwards_message_types_end_to_end(self) -> None:
        now = datetime.now(settings.LOCAL_TZ)
        msgs = self._sample_category_messages(now)

        with tempfile.TemporaryDirectory() as tmp:
            art_dir = Path(tmp) / "digests"

            def _fake_sum(grps, max_items=None, message_types=None, semantic_filter=False):
                return [
                    {
                        "group_id": g["group_id"],
                        "group_name": g["group_name"],
                        "language": "mixed",
                        "time_window": {
                            "start": g["messages"][0]["timestamp"],
                            "end": g["messages"][-1]["timestamp"],
                        },
                        "stats": {
                            "relevant_msgs": g["relevant_count"],
                            "senders": g["unique_senders"],
                            "category_counts": g.get("category_counts", {}),
                        },
                        "summary_bullets": ["إلغاء محاضرة اليوم وعطلة رسمية غداً"],
                        "announcements": [],
                        "action_items": [],
                    }
                    for g in grps
                ]

            with mock.patch.object(dp, "DIGEST_ARTIFACTS_DIR", art_dir), mock.patch.object(
                dp, "_wake_llm_server_async"
            ), mock.patch.object(
                dp,
                "_dispatch_fetch_messages",
                return_value=[{"group_id": "g1", "group_name": "FÜ", "messages": msgs}],
            ), mock.patch.object(
                dp, "summarize", side_effect=_fake_sum
            ) as m_sum, mock.patch.object(
                dp, "send_digest", return_value=[{"group_id": "g1", "message_ids": [1], "status": "sent"}]
            ) as m_send, mock.patch.object(
                dp, "update_state"
            ), mock.patch.object(
                dp, "cleanup_old_files", return_value=0
            ):
                out = dp.run_digest({
                    "request_id": "types-e2e",
                    "telegram_chat_id": "6189175988",
                    "time_window": "24h",
                    "message_limit": 50,
                    "message_types": ["cancellations", "holidays"],
                })

            self.assertEqual(out["status"], "success")
            self.assertEqual(
                m_sum.call_args.kwargs.get("message_types"),
                ["cancellations", "holidays"],
            )
            self.assertIs(m_sum.call_args.kwargs.get("semantic_filter"), True)
            self.assertEqual(
                m_send.call_args.kwargs["meta"]["message_types"],
                ["cancellations", "holidays"],
            )
            saved = json.loads((art_dir / "types-e2e.json").read_text(encoding="utf-8"))
            self.assertEqual(
                saved["request_meta"]["message_types"],
                ["cancellations", "holidays"],
            )

    def test_turkish_qa_cancellation_mikro_lab_var_mi_yok(self) -> None:
        base = datetime(2026, 11, 24, 9, 50, tzinfo=settings.LOCAL_TZ)
        msgs = [
            {
                "msg_id": "m_q",
                "timestamp": (base - timedelta(minutes=1)).isoformat(),
                "sender": "StudentA",
                "text": "Mikro lab var mı",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "m_a",
                "timestamp": base.isoformat(),
                "sender": "StudentB",
                "text": "Yok",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "m_thx",
                "timestamp": base.isoformat(),
                "sender": "StudentA",
                "text": "Tm eyw",
                "reply_to": None,
                "quoted_text": "",
            },
        ]
        groups = [{"group_id": "g_yz3", "group_name": "Yazılım 2. Öğretim 3. Sınıf", "messages": msgs}]
        out = fm.select_important_messages(
            groups,
            settings.get_effective_keywords(),
            message_limit=50,
            message_types=["cancellations", "holidays"],
        )
        picked_ids = [m["msg_id"] for m in out[0]["messages"]]
        self.assertIn("m_q", picked_ids)
        self.assertIn("m_a", picked_ids)
        for m in out[0]["messages"]:
            if m["msg_id"] in ("m_q", "m_a"):
                self.assertIn("cancellations", m["categories"])

    def test_arabic_turkish_implied_qa_and_bumped_quotes(self) -> None:
        base = datetime(2026, 11, 24, 10, 0, tzinfo=settings.LOCAL_TZ)
        msgs = [
            {
                "msg_id": "ar_q",
                "timestamp": (base - timedelta(minutes=50)).isoformat(),
                "sender": "Ahmad",
                "text": "شباب في محاضرة فيزيك اليوم؟",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "ar_a",
                "timestamp": (base - timedelta(minutes=45)).isoformat(),
                "sender": "Omar",
                "text": "لا",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "hol_q",
                "timestamp": (base - timedelta(minutes=30)).isoformat(),
                "sender": "Ali",
                "text": "Yarın okul var mı kar yağıyor",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "hol_a",
                "timestamp": (base - timedelta(minutes=28)).isoformat(),
                "sender": "Veli",
                "text": "Hayır tatil",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "bump_cancel",
                "timestamp": (base - timedelta(minutes=15)).isoformat(),
                "sender": "Zeynep",
                "text": ".",
                "reply_to": None,
                "quoted_text": "Yarın sabahki İSTATİSTİK dersi iptal",
            },
            {
                "msg_id": "prof_q",
                "timestamp": (base - timedelta(minutes=8)).isoformat(),
                "sender": "Mert",
                "text": "Bihter hoca yoklama alıp almayacağını söyledi mi?",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "prof_a",
                "timestamp": (base - timedelta(minutes=6)).isoformat(),
                "sender": "Deniz",
                "text": "Almayacakmış",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "exam_q",
                "timestamp": (base - timedelta(minutes=3)).isoformat(),
                "sender": "Hani",
                "text": "الانقلاب والتركي بالعادة يسألوا جكمش؟",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "exam_a",
                "timestamp": (base - timedelta(minutes=2)).isoformat(),
                "sender": "Sami",
                "text": "الانقلاب اي والتركي لا",
                "reply_to": "exam_q",
                "quoted_text": "",
            },
        ]
        groups = [{"group_id": "g_qa", "group_name": "FÜ", "messages": msgs}]

        # 1. Cancellations catches Arabic Q&A + bumped "." quote, NOT exam past-question Q&A
        c_out = fm.select_important_messages(
            groups, settings.get_effective_keywords(), message_limit=50, message_types=["cancellations"]
        )
        c_ids = {m["msg_id"] for m in c_out[0]["messages"]}
        self.assertTrue({"ar_q", "ar_a", "bump_cancel"}.issubset(c_ids))
        self.assertNotIn("exam_q", c_ids)
        self.assertNotIn("exam_a", c_ids)

        # 1b. Exams_questions catches the exam Q&A pair together
        ex_out = fm.select_important_messages(
            groups, settings.get_effective_keywords(), message_limit=50, message_types=["exams_questions"]
        )
        ex_ids = {m["msg_id"] for m in ex_out[0]["messages"]}
        self.assertEqual(ex_ids, {"exam_q", "exam_a"})

        # 2. Holidays catches Turkish snow Q&A
        h_out = fm.select_important_messages(
            groups, settings.get_effective_keywords(), message_limit=50, message_types=["holidays"]
        )
        h_ids = {m["msg_id"] for m in h_out[0]["messages"]}
        self.assertEqual(h_ids, {"hol_q", "hol_a"})

        # 3. Courses catches bumped İSTATİSTİK quote
        crs_out = fm.select_important_messages(
            groups, settings.get_effective_keywords(), message_limit=50, message_types=["courses"]
        )
        crs_ids = {m["msg_id"] for m in crs_out[0]["messages"]}
        self.assertIn("bump_cancel", crs_ids)

        # 4. Professors & Attendance keep both question and answer
        for cat_key in ("professors", "attendance_codes"):
            out = fm.select_important_messages(
                groups, settings.get_effective_keywords(), message_limit=50, message_types=[cat_key]
            )
            ids = {m["msg_id"] for m in out[0]["messages"]}
            self.assertEqual(ids, {"prof_q", "prof_a"})

    def test_semantic_llm_filter_catches_indirect_slang_and_skips_unrelated(self) -> None:
        now = datetime.now(settings.LOCAL_TZ)
        grp1 = {
            "group_id": "g1",
            "group_name": "G1",
            "dominant_language": "tr",
            "relevant_count": 2,
            "unique_senders": 2,
            "total_in_window": 2,
            "messages": [
                {
                    "msg_id": "s1",
                    "timestamp": now.isoformat(),
                    "sender": "U1",
                    "text": "Bugün boşuna okula gitmeyin herkes dönüyor",
                    "stage1_hit": False,
                },
                {
                    "msg_id": "s2",
                    "timestamp": now.isoformat(),
                    "sender": "U2",
                    "text": "Aynen ders yok bugün",
                    "stage1_hit": False,
                },
            ],
        }
        grp2 = {
            "group_id": "g2",
            "group_name": "G2",
            "dominant_language": "ar",
            "relevant_count": 1,
            "unique_senders": 1,
            "total_in_window": 1,
            "messages": [
                {
                    "msg_id": "u1",
                    "timestamp": now.isoformat(),
                    "sender": "U3",
                    "text": "من وين استلم شهادة التومر",
                    "stage1_hit": False,
                }
            ],
        }

        resp1_json = json.dumps({
            "has_matching_content": True,
            "matched_msg_numbers": [1],
            "summary_bullets": ["إفادة الطلاب بعدم الذهاب اليوم لعدم وجود محاضرات"],
            "announcements": [],
            "action_items": [],
        }, ensure_ascii=False)
        resp2_json = json.dumps({
            "has_matching_content": False,
            "matched_msg_numbers": [],
            "summary_bullets": [],
            "announcements": [],
            "action_items": [],
        }, ensure_ascii=False)

        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.post.side_effect = [
            mock.Mock(
                status_code=200,
                is_success=True,
                text=resp1_json,
                json=lambda: {"choices": [{"message": {"content": resp1_json}}]},
            ),
            mock.Mock(
                status_code=200,
                is_success=True,
                text=resp2_json,
                json=lambda: {"choices": [{"message": {"content": resp2_json}}]},
            ),
        ]

        with mock.patch.object(sg, "FREELLMAPI_API_KEY", "unit-key"), mock.patch.object(
            sg.httpx, "Client", return_value=fake_client
        ):
            digests = sg.summarize(
                [grp1, grp2],
                message_types=["cancellations"],
                semantic_filter=True,
            )

        self.assertEqual(len(digests), 1)
        self.assertEqual(digests[0]["group_id"], "g1")
        self.assertEqual(digests[0]["stats"]["relevant_msgs"], 1)

        # Verify pipeline returns no_relevant_messages cleanly when Stage 2 returns []
        with mock.patch.object(dp, "SEND_EMPTY_GROUPS", False), mock.patch.object(
            dp, "_wake_llm_server_async"
        ), mock.patch.object(
            dp, "_dispatch_fetch_messages", return_value=[grp2]
        ), mock.patch.object(
            dp, "summarize", return_value=[]
        ), mock.patch(
            "execution.telegram_send_digest._send_message", return_value=1
        ) as m_notice:
            res = dp.run_digest({
                "request_id": "sem-empty",
                "telegram_chat_id": "6189175988",
                "time_window": "24h",
                "message_limit": 50,
                "message_types": ["holidays"],
            })
        self.assertEqual(res, {"status": "success", "details": "no_relevant_messages"})
        m_notice.assert_called_once()


class WebhookReadinessMatrixTests(tornado.testing.AsyncHTTPTestCase):
    """Ensure Tornado warmup probes pass immediately and webhooks wait for readiness."""

    def get_app(self):
        self.ready_event = asyncio.Event()
        self.queue = asyncio.Queue()
        fake_app = SimpleNamespace(bot=mock.MagicMock(), update_queue=self.queue)
        return bot._make_tornado_app(
            fake_app,
            "secret-matrix-token",
            ready_event=self.ready_event,
        )

    @tornado.testing.gen_test
    async def test_robots_probe_and_webhook_ready_event(self) -> None:
        robots = await self.http_client.fetch(self.get_url("/robots933456.txt"))
        self.assertEqual(robots.code, 200)
        self.assertIn("User-agent:", robots.body.decode("utf-8"))

        asyncio.get_running_loop().call_later(0.05, self.ready_event.set)
        with mock.patch.object(bot.Update, "de_json", side_effect=lambda payload, _b: payload):
            resp = await self.http_client.fetch(
                self.get_url("/telegram-webhook"),
                method="POST",
                body=b'{"update_id": 2026}',
                headers={"X-Telegram-Bot-Api-Secret-Token": "secret-matrix-token"},
            )
        self.assertEqual(resp.code, 200)
        self.assertTrue(self.ready_event.is_set())
        self.assertEqual(self.queue.qsize(), 1)


class CancelAndRecoveryResilienceTests(unittest.IsolatedAsyncioTestCase):
    """Ensure cancel offers a reopen button, stale callbacks don't crash, and menu words recover."""

    async def test_cancel_reopen_button_and_expired_callback_query_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            prefs_file = Path(tmpdir) / "user_prefs.json"
            with mock.patch.object(
                settings, "USER_PREFS_STORE", str(prefs_file)
            ), mock.patch.object(
                bot, "TELEGRAM_ALLOWED_CHAT_IDS", ["777001"]
            ), mock.patch.dict(
                bot._pending_args, {}, clear=True
            ):
                # 1. Pressing Cancel with an expired callback query ("Query is too old")
                edit_mock = mock.AsyncMock()
                reply_fallback_mock = mock.AsyncMock()
                query = SimpleNamespace(
                    data="no",
                    answer=mock.AsyncMock(
                        side_effect=bot.BadRequest("Query is too old and response timeout expired")
                    ),
                    edit_message_text=edit_mock,
                    message=SimpleNamespace(chat_id=777001, reply_text=reply_fallback_mock),
                )
                update = SimpleNamespace(
                    callback_query=query,
                    effective_chat=SimpleNamespace(id=777001),
                )
                ctx = SimpleNamespace(args=[])

                await bot.callback_handler(update, ctx)
                edit_mock.assert_awaited_once()
                edited_text = edit_mock.await_args.args[0]
                edited_markup = edit_mock.await_args.kwargs["reply_markup"]
                self.assertIn("❌ تم إلغاء التلخيص.", edited_text)
                self.assertEqual(edited_markup.inline_keyboard[0][0].callback_data, "back_main")

                # 2. Uneditable callback message falls back cleanly to reply_text
                query_uneditable = SimpleNamespace(
                    data="no",
                    answer=mock.AsyncMock(),
                    edit_message_text=mock.AsyncMock(
                        side_effect=bot.BadRequest("Message can't be edited")
                    ),
                    message=SimpleNamespace(chat_id=777001, reply_text=reply_fallback_mock),
                )
                await bot._safe_edit(
                    query_uneditable,
                    "fallback text",
                    reply_markup=edited_markup,
                    parse_mode=None,
                )
                reply_fallback_mock.assert_awaited_once()
                self.assertEqual(
                    reply_fallback_mock.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
                    "back_main",
                )

                # 3. Natural Arabic menu/service words after cancel open the dashboard menu
                up.update_user_prefs("777001", {"awaiting_input": "message_limit"})
                for phrase in ("القائمة", "طلب خدمة؟"):
                    msg_reply = mock.AsyncMock()
                    msg_update = SimpleNamespace(
                        effective_chat=SimpleNamespace(id=777001),
                        message=SimpleNamespace(chat_id=777001, text=phrase, reply_text=msg_reply),
                    )
                    await bot._text_router_handler(msg_update, ctx)
                    msg_reply.assert_awaited()
                    last_markup = msg_reply.await_args.kwargs.get("reply_markup")
                    self.assertIsNotNone(last_markup)
                    self.assertTrue(hasattr(last_markup, "inline_keyboard"))
                    self.assertEqual(up.get_user_prefs("777001").get("awaiting_input", ""), "")


class NeonizeSyncAndTimeoutResilienceTests(unittest.TestCase):
    """Ensure Neonize extracts rich messages, cleans WAL, and isolates subprocess crashes."""

    def test_neonize_extracts_document_filename_poll_and_edited_message(self) -> None:
        from execution import whatsapp_neonize as wn

        doc_only = SimpleNamespace(
            documentMessage=SimpleNamespace(
                caption="",
                fileName="VTYS_Final.pdf",
                title="",
                contextInfo=None,
            )
        )
        t_doc, _, _ = wn._extract_text_and_quote(doc_only)
        self.assertEqual(t_doc, "[ملف: VTYS_Final.pdf]")

        doc_cap = SimpleNamespace(
            documentMessage=SimpleNamespace(
                caption="ملف المحاضرة",
                fileName="Ders5.pdf",
                title="",
                contextInfo=None,
            )
        )
        t_cap, _, _ = wn._extract_text_and_quote(doc_cap)
        self.assertEqual(t_cap, "ملف المحاضرة [ملف: Ders5.pdf]")

        poll_msg = SimpleNamespace(
            pollCreationMessageV3=SimpleNamespace(
                name="هل يوجد مختبر اليوم؟",
                options=[
                    SimpleNamespace(optionName="نعم"),
                    SimpleNamespace(optionName="لا"),
                ],
            )
        )
        t_poll, _, _ = wn._extract_text_and_quote(poll_msg)
        self.assertIn("هل يوجد مختبر اليوم؟", t_poll)
        self.assertIn("نعم / لا", t_poll)

        edited_msg = SimpleNamespace(
            protocolMessage=SimpleNamespace(
                editedMessage=SimpleNamespace(conversation="تم إلغاء المحاضرة غداً")
            )
        )
        t_edit, _, _ = wn._extract_text_and_quote(edited_msg)
        self.assertEqual(t_edit, "تم إلغاء المحاضرة غداً")

    def test_neonize_fast_wal_persists_clean_delete_db_and_latest_timestamp(self) -> None:
        from execution import whatsapp_neonize as wn

        with tempfile.TemporaryDirectory() as tmpdir:
            persistent = Path(tmpdir) / "persist"
            work = Path(tmpdir) / "work"
            _, w_msgs = wn._prepare_work_dbs(persistent, work)
            conn = wn._init_archive_db(w_msgs, fast_local=True)
            wn._upsert_group(conn, "123@g.us", "FÜ 3B", commit=False)
            wn._upsert_message(
                conn,
                group_jid="123@g.us",
                msg_id="m1",
                sender="Ali",
                sender_id="90500",
                text="Vtys lab iptal",
                ts_epoch=1795850000,
                commit=False,
            )
            conn.commit()
            conn.close()

            wn._persist_work_dbs(persistent, work)
            self.assertTrue((persistent / "wa_messages.db").exists())
            self.assertFalse((persistent / "wa_messages.db-wal").exists())
            self.assertFalse((persistent / "wa_messages.db-shm").exists())

            latest = wn.get_latest_archived_timestamp(data_dir=persistent)
            self.assertTrue(latest.startswith("2026-"))

    def test_neonize_session_db_uses_wal_on_work_dir_and_delete_on_persist(self) -> None:
        import sqlite3
        from execution import whatsapp_neonize as wn

        with tempfile.TemporaryDirectory() as tmpdir:
            persistent = Path(tmpdir) / "persist"
            work = Path(tmpdir) / "work"
            persistent.mkdir(parents=True, exist_ok=True)
            p_session = persistent / "wa_session.db"
            sconn = sqlite3.connect(str(p_session))
            sconn.execute("CREATE TABLE whatsmeow_device (jid TEXT PRIMARY KEY)")
            sconn.execute("INSERT INTO whatsmeow_device (jid) VALUES ('90500@s.whatsapp.net')")
            sconn.execute("PRAGMA journal_mode=DELETE;")
            sconn.commit()
            sconn.close()

            w_session, _ = wn._prepare_work_dbs(persistent, work)
            chk_work = sqlite3.connect(str(w_session))
            try:
                self.assertEqual(chk_work.execute("PRAGMA journal_mode;").fetchone()[0].lower(), "wal")
            finally:
                chk_work.close()

            wn._persist_work_dbs(persistent, work)
            self.assertFalse((persistent / "wa_session.db-wal").exists())
            self.assertFalse((persistent / "wa_session.db-shm").exists())
            chk_pers = sqlite3.connect(str(p_session))
            try:
                self.assertEqual(chk_pers.execute("PRAGMA journal_mode;").fetchone()[0].lower(), "delete")
                self.assertEqual(chk_pers.execute("SELECT COUNT(*) FROM whatsmeow_device").fetchone()[0], 1)
            finally:
                chk_pers.close()

    def test_neonize_watchdog_drains_large_offline_backlog_and_notices_incomplete_sync(self) -> None:
        from execution import whatsapp_neonize as wn

        # Active backlog must NOT stop at base_max_wait (48s)
        self.assertFalse(
            wn._should_stop_sync_loop(
                offline_sync_done=False,
                offline_preview_total=1945,
                total_elapsed=55.0,
                idle_elapsed=0.5,
                min_wait=12.0,
                base_max_wait=48.0,
                backlog_max_wait=210.0,
            )
        )
        # Active backlog stops on stall (idle >= 15s) or backlog ceiling (210s)
        self.assertTrue(
            wn._should_stop_sync_loop(
                offline_sync_done=False,
                offline_preview_total=1945,
                total_elapsed=55.0,
                idle_elapsed=15.0,
                min_wait=12.0,
                base_max_wait=48.0,
                backlog_max_wait=210.0,
            )
        )
        self.assertTrue(
            wn._should_stop_sync_loop(
                offline_sync_done=False,
                offline_preview_total=1945,
                total_elapsed=210.0,
                idle_elapsed=0.2,
                min_wait=12.0,
                base_max_wait=48.0,
                backlog_max_wait=210.0,
            )
        )
        # Completed sync exits promptly after 3.5s idle
        self.assertTrue(
            wn._should_stop_sync_loop(
                offline_sync_done=True,
                offline_preview_total=1945,
                total_elapsed=30.0,
                idle_elapsed=3.6,
                min_wait=12.0,
                base_max_wait=48.0,
                backlog_max_wait=210.0,
            )
        )
        # Caught-up sync with no offline preview exits after min_wait + 5s idle
        self.assertTrue(
            wn._should_stop_sync_loop(
                offline_sync_done=False,
                offline_preview_total=0,
                total_elapsed=12.5,
                idle_elapsed=5.1,
                min_wait=12.0,
                base_max_wait=48.0,
                backlog_max_wait=210.0,
            )
        )

        # Verify empty-window notice reports incomplete backlog truthfully with RTL marks
        raw_empty = [{"group_id": "g1", "group_name": "Yazılım 2. Öğretim 3. Sınıf", "messages": []}]
        fake_scoped = {"Yazılım 2. Öğretim 3. Sınıf": "2026-12-21T14:46:47+03:00"}
        with mock.patch.object(dp, "SEND_EMPTY_GROUPS", False), mock.patch.object(
            dp, "WHATSAPP_SOURCE", "neonize"
        ), mock.patch.object(
            dp, "_wake_llm_server_async"
        ), mock.patch.object(
            dp, "_dispatch_fetch_messages", return_value=raw_empty
        ), mock.patch(
            "execution.whatsapp_neonize.get_last_sync_state",
            return_value={"offline_preview_total": 1945, "offline_sync_done": False, "live_msgs_stored": 136},
        ), mock.patch(
            "execution.whatsapp_neonize.get_latest_archived_timestamps_by_group",
            return_value=fake_scoped,
        ), mock.patch(
            "execution.telegram_send_digest._send_message", return_value=1
        ) as m_send:
            res = dp.run_digest({
                "request_id": "backlog-incomplete-test",
                "telegram_chat_id": "6189175988",
                "time_window": "24h",
                "message_limit": 100,
                "message_types": ["courses", "cancellations"],
            })

        self.assertEqual(res, {"status": "success", "details": "no_relevant_messages"})
        notice_txt = m_send.call_args.args[1]
        markup = m_send.call_args.kwargs.get("reply_markup")
        self.assertIn("لم تكتمل مزامنة الرسائل المتراكمة", notice_txt)
        self.assertIn("1945", notice_txt)
        self.assertIn("136", notice_txt)
        self.assertNotIn("لم تصل أي رسائل جديدة", notice_txt)
        for ln in notice_txt.splitlines():
            if ln:
                self.assertTrue(ln.startswith("\u200F"), f"Missing RTL mark: {ln!r}")
        first_btn = markup["inline_keyboard"][0][0]
        self.assertEqual(first_btn["callback_data"], "run_tw:24h")
        self.assertIn("إكمال المزامنة", first_btn["text"])

    def test_neonize_isolated_subprocess_qr_result_and_crash_131_handling(self) -> None:
        from execution import whatsapp_neonize as wn
        from execution.whatsapp_errors import FetchError, SessionExpiredError

        def _fake_proc(lines: list[str], returncode: int):
            p = mock.MagicMock()
            p.stdout = iter(lines)
            p.returncode = returncode
            p.poll.return_value = returncode
            p.wait.return_value = returncode
            return p

        with tempfile.TemporaryDirectory() as tmpdir:
            qr_file = Path(tmpdir) / "qr.png"
            qr_file.write_bytes(b"PNG_DATA")
            qr_seen: list[bytes] = []

            ok_lines = [
                f"@@QR_FILE@@:{qr_file}\n",
                '@@RESULT@@:{"ok": true, "state": {"live_msgs_stored": 4, "offline_sync_done": true}}\n',
            ]
            with mock.patch.object(wn.subprocess, "Popen", return_value=_fake_proc(ok_lines, 0)):
                st = wn._sync_session_isolated("fetch", qr_callback=qr_seen.append)
            self.assertEqual(qr_seen, [b"PNG_DATA"])
            self.assertFalse(qr_file.exists())
            self.assertEqual(st["live_msgs_stored"], 4)

        with mock.patch.object(wn.subprocess, "Popen", return_value=_fake_proc([], 131)):
            with self.assertRaises(FetchError) as ctx_err:
                wn._sync_session_isolated("fetch")
            self.assertIn("131", str(ctx_err.exception))

        expired_lines = ['@@ERROR@@:{"type": "SessionExpiredError", "message": "logged out"}\n']
        with mock.patch.object(wn.subprocess, "Popen", return_value=_fake_proc(expired_lines, 1)):
            with self.assertRaises(SessionExpiredError):
                wn._sync_session_isolated("fetch")

    def test_pipeline_stage1_fallback_when_semantic_llm_returns_false(self) -> None:
        now = datetime.now(settings.LOCAL_TZ)
        raw_groups = [
            {
                "group_id": "Yazılım 2. Öğretim 3. Sınıf",
                "group_name": "Yazılım 2. Öğretim 3. Sınıf",
                "messages": [
                    {
                        "msg_id": "m1",
                        "timestamp": (now - timedelta(hours=1)).isoformat(),
                        "sender": "Dilara",
                        "text": "Vtys lab iptal",
                        "reply_to": None,
                    },
                    {
                        "msg_id": "m2",
                        "timestamp": (now - timedelta(hours=2)).isoformat(),
                        "sender": "Ali",
                        "text": "Selam",
                        "reply_to": None,
                    },
                ],
            }
        ]
        fallback_digest = [
            {
                "group_id": "Yazılım 2. Öğretim 3. Sınıf",
                "group_name": "Yazılım 2. Öğretim 3. Sınıf",
                "language": "tr",
                "time_window": {
                    "start": (now - timedelta(hours=6)).isoformat(),
                    "end": now.isoformat(),
                },
                "stats": {"relevant_msgs": 1, "senders": 1},
                "summary_bullets": ["تم إلغاء مختبر مادة VTYS"],
                "announcements": [],
                "action_items": [],
            }
        ]

        summarize_calls: list[bool] = []

        def _fake_summarize(groups, max_items=None, message_types=None, semantic_filter=False):
            summarize_calls.append(bool(semantic_filter))
            return [] if semantic_filter else fallback_digest

        with mock.patch.object(dp, "_wake_llm_server_async"), mock.patch.object(
            dp, "_dispatch_fetch_messages", return_value=raw_groups
        ), mock.patch.object(
            dp, "summarize", side_effect=_fake_summarize
        ), mock.patch.object(
            dp, "send_digest", return_value=[{"group_id": "Yazılım 2. Öğretim 3. Sınıf", "status": "sent"}]
        ) as m_send, mock.patch.object(dp, "update_state"), mock.patch.object(dp, "_save_artifact"):
            res = dp.run_digest({
                "request_id": "req-fallback",
                "telegram_chat_id": "6189175988",
                "command": "/furat_digest",
                "time_window": "6h",
                "groups_scope": "list",
                "groups_list": ["Yazılım 2. Öğretim 3. Sınıf"],
                "message_limit": 50,
                "max_tasks": 5,
                "message_types": ["cancellations"],
            })

        self.assertEqual(res["status"], "success")
        self.assertEqual(summarize_calls, [True, False])
        m_send.assert_called_once()
        self.assertEqual(
            m_send.call_args.args[1][0]["summary_bullets"],
            ["تم إلغاء مختبر مادة VTYS"],
        )


class DigestTimeoutRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """Ensure digest timeout / unexpected exception never leaves user hanging."""

    async def test_bot_ok_timeout_sends_recovery_message_with_reopen_button(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            prefs_file = Path(tmpdir) / "user_prefs.json"
            with mock.patch.object(
                settings, "USER_PREFS_STORE", str(prefs_file)
            ), mock.patch.object(
                bot, "TELEGRAM_ALLOWED_CHAT_IDS", ["777002"]
            ), mock.patch.dict(
                bot._pending_args, {}, clear=True
            ), mock.patch.object(
                bot.asyncio, "wait_for", side_effect=asyncio.TimeoutError()
            ):
                up.update_user_prefs(
                    "777002",
                    {"selected_groups": ["Yazılım 2. Öğretim 3. Sınıf"]},
                )
                reply_mock = mock.AsyncMock()
                query = SimpleNamespace(
                    data="ok",
                    answer=mock.AsyncMock(),
                    edit_message_text=mock.AsyncMock(),
                    message=SimpleNamespace(chat_id=777002, reply_text=reply_mock),
                )
                update = SimpleNamespace(
                    callback_query=query,
                    effective_chat=SimpleNamespace(id=777002),
                )
                ctx = SimpleNamespace(args=[])

                await bot.callback_handler(update, ctx)
                reply_mock.assert_awaited_once()
                err_txt = reply_mock.await_args.args[0]
                err_markup = reply_mock.await_args.kwargs["reply_markup"]
                self.assertIn("انتهت مهلة", err_txt)
                self.assertEqual(err_markup.inline_keyboard[0][0].callback_data, "back_main")
                self.assertFalse(bot._digest_lock.locked())

    async def test_run_tw_callback_expands_window_and_triggers_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            prefs_file = Path(tmpdir) / "user_prefs.json"
            with mock.patch.object(
                settings, "USER_PREFS_STORE", str(prefs_file)
            ), mock.patch.object(
                bot, "TELEGRAM_ALLOWED_CHAT_IDS", ["777003"]
            ), mock.patch.dict(
                bot._pending_args, {"777003": {"time_window": "6h"}}, clear=True
            ), mock.patch.object(
                bot, "run_digest", return_value={"status": "success", "details": []}
            ) as m_run:
                up.update_user_prefs(
                    "777003",
                    {
                        "selected_groups": ["Yazılım 2. Öğretim 3. Sınıf"],
                        "time_window": "6h",
                    },
                )
                edit_mock = mock.AsyncMock()
                query = SimpleNamespace(
                    data="run_tw:48h",
                    answer=mock.AsyncMock(),
                    edit_message_text=edit_mock,
                    message=SimpleNamespace(chat_id=777003, reply_text=mock.AsyncMock()),
                )
                update = SimpleNamespace(
                    callback_query=query,
                    effective_chat=SimpleNamespace(id=777003),
                )
                ctx = SimpleNamespace(args=[])

                await bot.callback_handler(update, ctx)
                self.assertEqual(up.get_user_prefs("777003")["time_window"], "48h")
                m_run.assert_called_once()
                self.assertEqual(m_run.call_args.args[0]["time_window"], "48h")
                self.assertIn("📌 المجموعة: Yazılım 2. Öğretim 3. Sınıf", edit_mock.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
