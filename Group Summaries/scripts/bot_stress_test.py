"""Adversarial offline & live E2E stress-test harness for the Furat WhatsApp Digest bot."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config.settings as settings
from execution import filter_university_messages as fm
from execution import summarize_groups as sg
from execution import telegram_send_digest as tg
from orchestration import digest_pipeline as dp


def build_synthetic_adversarial_messages(now: datetime) -> list[dict[str, Any]]:
    """Build a multi-language group stream covering all 9 categories, edge formats, and spam."""
    msgs: list[dict[str, Any]] = [
        # 1. Professors
        {
            "msg_id": "adv_prof_1",
            "timestamp": (now - timedelta(hours=36)).isoformat(),
            "sender": "Ahmet",
            "text": "Engin hoca yarın derste olmayacak, ofiste 14:00 sonrası görüşme yapacak.",
            "reply_to": None,
            "quoted_text": "",
        },
        # 2. Courses
        {
            "msg_id": "adv_course_1",
            "timestamp": (now - timedelta(hours=30)).isoformat(),
            "sender": "Sara",
            "text": "مادة Diferansiyel وVTYS هذا الأسبوع فيها تطبيق عملي مهم.",
            "reply_to": None,
            "quoted_text": "",
        },
        # 3. Cancellations (Turkish Q&A without reply_to + bumped quote + Arabic Q&A)
        {
            "msg_id": "adv_cancel_q_tr",
            "timestamp": (now - timedelta(hours=22, minutes=3)).isoformat(),
            "sender": "Mert",
            "text": "Mikro lab var mı bugün arkadaşlar?",
            "reply_to": None,
            "quoted_text": "",
        },
        {
            "msg_id": "adv_cancel_a_tr",
            "timestamp": (now - timedelta(hours=22, minutes=2)).isoformat(),
            "sender": "Can",
            "text": "Yok",
            "reply_to": None,
            "quoted_text": "",
        },
        {
            "msg_id": "adv_cancel_q_ar",
            "timestamp": (now - timedelta(hours=18, minutes=10)).isoformat(),
            "sender": "خالد",
            "text": "شباب في محاضرة فيزيك اليوم؟",
            "reply_to": None,
            "quoted_text": "",
        },
        {
            "msg_id": "adv_cancel_a_ar",
            "timestamp": (now - timedelta(hours=18, minutes=9)).isoformat(),
            "sender": "عمر",
            "text": "لا، تأجلت للأسبوع الجاي",
            "reply_to": None,
            "quoted_text": "",
        },
        {
            "msg_id": "adv_cancel_bump",
            "timestamp": (now - timedelta(hours=14)).isoformat(),
            "sender": "Zeynep",
            "text": ".",
            "reply_to": None,
            "quoted_text": "Yarınki İSTATİSTİK dersi iptal edildi",
        },
        # 4. Holidays (explicit + implicit snow Q&A)
        {
            "msg_id": "adv_hol_q",
            "timestamp": (now - timedelta(hours=11, minutes=5)).isoformat(),
            "sender": "Ali",
            "text": "Yarın okul var mı kar yağıyor?",
            "reply_to": None,
            "quoted_text": "",
        },
        {
            "msg_id": "adv_hol_a",
            "timestamp": (now - timedelta(hours=11, minutes=4)).isoformat(),
            "sender": "Veli",
            "text": "Hayır tatil, rektörlük عطلة رسمية بسبب الثلوج 2026-11-29",
            "reply_to": None,
            "quoted_text": "",
        },
        # 5. Exams & Questions
        {
            "msg_id": "adv_exam_1",
            "timestamp": (now - timedelta(hours=9)).isoformat(),
            "sender": "Dr. Hasan",
            "text": "Vize sınavı 2026-12-05 saat 14:00 B204 — حل أسئلة الدورات السابقة (çıkmış) داخل في الامتحان.",
            "reply_to": None,
            "quoted_text": "",
        },
        # 6. Assignments & Projects (with phone number edge-case & Markdown v1 underscores)
        {
            "msg_id": "adv_assign_1",
            "timestamp": (now - timedelta(hours=7)).isoformat(),
            "sender": "Asistan",
            "text": "تسليم واجب Yapay_Zeka_Odev1 على GitHub يوم الأحد 23:59 — للتواصل +90 538 111 22 33 أو 05559876543.",
            "reply_to": None,
            "quoted_text": "",
        },
        # 7. Attendance & Codes
        {
            "msg_id": "adv_attend_1",
            "timestamp": (now - timedelta(hours=5)).isoformat(),
            "sender": "Alev Hoca",
            "text": "كود الحضور yoklama kodu 8X2P الآن في قاعة Lab_3 @all.",
            "reply_to": None,
            "quoted_text": "",
        },
        # 8. Files & Slides (captionless document style + link)
        {
            "msg_id": "adv_file_1",
            "timestamp": (now - timedelta(hours=4)).isoformat(),
            "sender": "Ayşe",
            "text": "[ملف: Hafta8_Tasarim_Desenleri.pdf]",
            "reply_to": None,
            "quoted_text": "",
        },
        {
            "msg_id": "adv_file_2",
            "timestamp": (now - timedelta(hours=3, minutes=30)).isoformat(),
            "sender": "Yusuf",
            "text": "رابط سلايدات VTYS على Debsis: https://obs.firat.edu.tr/slides_2026.pdf",
            "reply_to": None,
            "quoted_text": "",
        },
        # 9. Admin & Student Life
        {
            "msg_id": "adv_admin_1",
            "timestamp": (now - timedelta(hours=2)).isoformat(),
            "sender": "Hüseyin",
            "text": "تعميم تثبيت التسجيل في نظام OBS واستمارة السكن KYK ومراجعة السكورتا SGK.",
            "reply_to": None,
            "quoted_text": "",
        },
        # Poll & Edited message simulation
        {
            "msg_id": "adv_poll_1",
            "timestamp": (now - timedelta(hours=1, minutes=20)).isoformat(),
            "sender": "Başkan",
            "text": "استطلاع: هل نؤجل تسليم مشروع التخرج ليوم الإثنين؟ (نعم / لا)",
            "reply_to": None,
            "quoted_text": "",
        },
    ]

    # Heavy spam/noise flood (120 trivial messages including recent 1h noise)
    noise_pool = [
        "تمام", "Teşekkürler", "ok", ".", "😂", "يسلمو",
        "eyw", "Rica ederim", "السلام عليكم", "günaydın",
    ]
    for idx in range(120):
        mins_ago = 1 + idx if idx < 80 else (idx * 25)
        msgs.append({
            "msg_id": f"adv_noise_{idx}",
            "timestamp": (now - timedelta(minutes=mins_ago)).isoformat(),
            "sender": f"Noise_{idx % 10}",
            "text": noise_pool[idx % len(noise_pool)],
            "reply_to": None,
            "quoted_text": "",
        })

    msgs.sort(key=lambda m: datetime.fromisoformat(m["timestamp"]))
    return msgs


def validate_rendered_digest_contract(
    digest: dict[str, Any],
    meta: dict[str, Any] | None = None,
    *,
    forbid_error_prefix: bool = True,
) -> list[str]:
    """Validate formatting, RTL marks, phone redaction, leak guards, and Telegram chunk sizing."""
    issues: list[str] = []
    bullets = digest.get("summary_bullets") or []
    if not bullets:
        issues.append("empty summary_bullets")
    if forbid_error_prefix and bullets and str(bullets[0]).startswith("⚠️"):
        issues.append(f"user-visible error bullet leaked: {bullets[0]}")
    if sg._result_looks_invalid(digest):
        issues.append("result triggered _result_looks_invalid (reasoning/placeholder/non-Arabic leak)")

    header = tg._format_header([digest], meta=meta or {})
    body = tg._format_digest(digest)
    full_text = f"{header}\n{body}"

    for label, txt in (("header", header), ("body", body)):
        if txt.count("<blockquote>") != txt.count("</blockquote>"):
            issues.append(f"{label} has unbalanced <blockquote> tags")
        for line in txt.splitlines():
            chk = line[len("<blockquote>"):] if line.startswith("<blockquote>") else line
            if chk and not chk.startswith("━") and not chk.startswith("\u200F"):
                issues.append(f"{label} line missing RTL mark: {line[:60]!r}")

    if "538 111 22 33" in full_text or "05559876543" in full_text:
        issues.append("unredacted phone number leaked into Telegram output")

    chunks = tg._chunk_text(body, tg.MAX_MESSAGE_LENGTH)
    if any(len(c) > tg.MAX_MESSAGE_LENGTH for c in chunks):
        issues.append("chunk exceeded Telegram MAX_MESSAGE_LENGTH (4096)")

    return issues


def run_offline_stress_suite() -> dict[str, Any]:
    """Run exhaustive offline matrix across types, windows, limits, and adversarial LLM failures."""
    now = datetime.now(settings.LOCAL_TZ)
    stream = build_synthetic_adversarial_messages(now)
    raw_groups = [{
        "group_id": "g-adv-test",
        "group_name": "مجموعة اختبار شاملة",
        "messages": stream,
    }]

    cases: list[dict[str, Any]] = []

    def _mock_smart_llm(grps, max_items=None, message_types=None, semantic_filter=False):
        out = []
        for g in grps:
            fb = sg.build_extractive_fallback_digest(
                g,
                max_items=max_items,
                message_types=message_types,
                reason="mock-ai",
            )
            fb["generation_mode"] = "ai"
            fb["model_used"] = "mock-smart"
            out.append(fb)
        return out

    # 1. All 10 single categories + 4 multi-category combinations
    type_combos = [[k] for k in settings.MESSAGE_TYPE_DEFS] + [
        ["holidays", "cancellations"],
        ["professors", "courses", "cancellations", "files_slides"],
        ["exams_questions", "assignments_projects"],
        ["attendance_codes", "admin_student_life"],
    ]

    with tempfile.TemporaryDirectory() as tmp:
        art_dir = Path(tmp) / "digests"
        for types in type_combos:
            captured_digests: list[dict[str, Any]] = []

            def _cap_send(_cid, digests, meta=None):
                captured_digests.extend(digests)
                return [{"group_id": d["group_id"], "status": "sent", "message_ids": [1]} for d in digests]

            with mock.patch.object(dp, "DIGEST_ARTIFACTS_DIR", art_dir), mock.patch.object(
                dp, "_wake_llm_server_async"
            ), mock.patch.object(
                dp, "_dispatch_fetch_messages", return_value=raw_groups
            ), mock.patch.object(
                dp, "SEND_EMPTY_GROUPS", False
            ), mock.patch.object(
                dp, "summarize", side_effect=_mock_smart_llm
            ), mock.patch.object(
                dp, "send_digest", side_effect=_cap_send
            ), mock.patch.object(
                dp, "update_state"
            ), mock.patch.object(
                dp, "cleanup_old_files", return_value=0
            ):
                res = dp.run_digest({
                    "request_id": f"stress-type-{'_'.join(types)}",
                    "telegram_chat_id": "6189175988",
                    "time_window": "48h",
                    "message_limit": 50,
                    "max_tasks": 0,
                    "message_types": types,
                })
            issues: list[str] = []
            if res.get("status") != "success":
                issues.append(f"pipeline status={res}")
            if not captured_digests:
                issues.append("no digests produced")
            for dg in captured_digests:
                issues.extend(validate_rendered_digest_contract(dg, meta={"time_window": "48h", "message_limit": 50, "max_tasks": 0, "message_types": types}))
            cases.append({"case": f"types:{'+'.join(types)}", "ok": not issues, "issues": issues})

        # 2. Time windows x message_limit x max_tasks matrix
        windows = [
            {"time_window": "6h"},
            {"time_window": "12h"},
            {"time_window": "24h"},
            {"time_window": "48h"},
            {"time_window": "168h"},
            {"time_window": "all"},
            {"time_window": "since_last"},
            {
                "time_window": "custom",
                "start_time": (now - timedelta(hours=30)).isoformat(),
                "end_time": now.isoformat(),
            },
        ]
        for wcfg in windows:
            for mlim in (5, 20, 100):
                for mtsk in (0, 3):
                    captured_digests = []

                    def _cap_send_w(_cid, digests, meta=None):
                        captured_digests.extend(digests)
                        return [{"group_id": d["group_id"], "status": "sent", "message_ids": [1]} for d in digests]

                    with mock.patch.object(dp, "DIGEST_ARTIFACTS_DIR", art_dir), mock.patch.object(
                        dp, "_wake_llm_server_async"
                    ), mock.patch.object(
                        dp, "_dispatch_fetch_messages", return_value=raw_groups
                    ), mock.patch.object(
                        dp, "get_last_processed", return_value=(now - timedelta(hours=15)).isoformat()
                    ), mock.patch.object(
                        dp, "SEND_EMPTY_GROUPS", False
                    ), mock.patch.object(
                        dp, "summarize", side_effect=_mock_smart_llm
                    ), mock.patch.object(
                        dp, "send_digest", side_effect=_cap_send_w
                    ), mock.patch.object(
                        dp, "update_state"
                    ), mock.patch.object(
                        dp, "cleanup_old_files", return_value=0
                    ):
                        res = dp.run_digest({
                            "request_id": f"stress-win-{wcfg['time_window']}-{mlim}-{mtsk}",
                            "telegram_chat_id": "6189175988",
                            "message_limit": mlim,
                            "max_tasks": mtsk,
                            "message_types": ["all_important"],
                            **wcfg,
                        })
                    issues = []
                    if res.get("status") != "success":
                        issues.append(f"status={res}")
                    for dg in captured_digests:
                        if mtsk > 0 and len(dg.get("summary_bullets", [])) > mtsk:
                            issues.append(f"bullets exceeded max_tasks={mtsk}")
                        issues.extend(
                            validate_rendered_digest_contract(
                                dg,
                                meta={"time_window": wcfg["time_window"], "message_limit": mlim, "max_tasks": mtsk, "message_types": ["all_important"]},
                            )
                        )
                    cases.append({
                        "case": f"matrix:{wcfg['time_window']}:lim={mlim}:tasks={mtsk}",
                        "ok": not issues,
                        "issues": issues,
                    })

        # 3. Adversarial LLM failures -> pipeline MUST recover cleanly with zero ⚠️ errors
        adv_modes = {
            "all_429": mock.Mock(status_code=429, is_success=False, text='{"error":{"message":"Soonest reset ~18h cooldown"}}'),
            "read_timeout": sg.httpx.ReadTimeout("timed out"),
            "reasoning_leak": mock.Mock(
                status_code=200,
                is_success=True,
                text="Here's a thinking process",
                json=lambda: {"model": "kilo-auto", "choices": [{"message": {"content": "The user wants an Arabic JSON summary. Constraints: ..."}}]},
            ),
            "placeholder_echo": mock.Mock(
                status_code=200,
                is_success=True,
                text="echo",
                json=lambda: {
                    "model": "auto",
                    "choices": [{
                        "message": {
                            "content": json.dumps({
                                "has_matching_content": True,
                                "matched_msg_numbers": [1],
                                "summary_bullets": ["نقطة بالعربية 1"],
                                "announcements": [],
                                "action_items": ["مطلوب بالعربية 1"],
                            }, ensure_ascii=False)
                        }
                    }],
                },
            ),
            "prose_plus_valid_json": mock.Mock(
                status_code=200,
                is_success=True,
                text="ok",
                json=lambda: {
                    "model": "nemotron-3.5-super-vl",
                    "choices": [{
                        "message": {
                            "content": (
                                "Thinking draft {not json}:\n"
                                + json.dumps({
                                    "has_matching_content": True,
                                    "matched_msg_numbers": [1],
                                    "summary": ["إلغاء مختبر Mikro وبداية عطلة رسمية غداً 2026-11-29"],
                                    "announcements": [{"title": "عطلة رسمية", "date": "2026-11-29", "details": "بسبب الثلوج"}],
                                    "tasks": ["متابعة تعميم الكلية"],
                                }, ensure_ascii=False)
                            )
                        }
                    }],
                },
            ),
        }

        for mode_name, side_eff in adv_modes.items():
            sg._reset_model_cooldowns()
            fake_client = mock.MagicMock()
            fake_client.__enter__.return_value = fake_client
            if isinstance(side_eff, Exception):
                fake_client.post.side_effect = side_eff
            else:
                fake_client.post.return_value = side_eff

            captured_digests = []

            def _cap_adv(_cid, digests, meta=None):
                captured_digests.extend(digests)
                return [{"group_id": d["group_id"], "status": "sent", "message_ids": [1]} for d in digests]

            with mock.patch.object(dp, "DIGEST_ARTIFACTS_DIR", art_dir), mock.patch.object(
                dp, "_wake_llm_server_async"
            ), mock.patch.object(
                dp, "_dispatch_fetch_messages", return_value=raw_groups
            ), mock.patch.object(
                sg, "FREELLMAPI_API_KEY", "stress-key"
            ), mock.patch.object(
                sg.httpx, "Client", return_value=fake_client
            ), mock.patch.object(
                dp, "send_digest", side_effect=_cap_adv
            ), mock.patch.object(
                dp, "update_state"
            ), mock.patch.object(
                dp, "cleanup_old_files", return_value=0
            ):
                res = dp.run_digest({
                    "request_id": f"adv-{mode_name}",
                    "telegram_chat_id": "6189175988",
                    "time_window": "48h",
                    "message_limit": 50,
                    "max_tasks": 5,
                    "message_types": ["cancellations", "holidays"],
                })
            issues = []
            if res.get("status") != "success":
                issues.append(f"status={res}")
            if not captured_digests:
                issues.append("expected non-empty recovered digest")
            for dg in captured_digests:
                if mode_name == "prose_plus_valid_json" and dg.get("generation_mode") != "ai":
                    issues.append(f"expected prose_plus_valid_json to recover AI mode, got {dg.get('generation_mode')}")
                if mode_name != "prose_plus_valid_json" and dg.get("generation_mode") != "extractive_fallback":
                    issues.append(f"expected extractive_fallback for {mode_name}, got {dg.get('generation_mode')}")
                issues.extend(validate_rendered_digest_contract(dg))
            cases.append({"case": f"adversarial:{mode_name}", "ok": not issues, "issues": issues})

    passed = sum(1 for c in cases if c["ok"])
    failed = [c for c in cases if not c["ok"]]
    return {
        "mode": "offline",
        "total_cases": len(cases),
        "passed": passed,
        "failed_count": len(failed),
        "failed_cases": failed,
        "ok": len(failed) == 0,
    }


def _fetch_real_y4_group_from_azure(limit: int = 23) -> dict[str, Any]:
    """Download Azure wa_messages.db read-only and extract latest messages from Yazılım(İÖ) 4. Sınıf."""
    import scripts.bot_qa_audit as qa

    token = qa._get_azure_token()
    with httpx.Client(timeout=45) as client:
        resp = client.get(
            f"{qa.BOT_SCM_URL}/api/vfs/data/wa_messages.db",
            headers={"Authorization": f"Bearer {token}"},
        )
        resp.raise_for_status()

    tf = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tf.write(resp.content)
    tf.close()
    db_path = Path(tf.name)
    conn = None
    try:
        conn = sqlite3.connect(str(db_path))
        rows = conn.execute(
            """
            SELECT m.group_jid, m.msg_id, m.timestamp, m.sender, m.text, m.quoted_id, m.quoted_text
            FROM messages m
            JOIN groups g ON g.jid = m.group_jid
            WHERE g.name = 'Yazılım(İÖ) 4. Sınıf'
            ORDER BY m.ts_epoch DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        if conn is not None:
            conn.close()
        db_path.unlink(missing_ok=True)

    ordered = list(reversed(rows))
    gid = ordered[0][0] if ordered else "y4-live"
    msgs = [
        {
            "msg_id": r[1],
            "timestamp": r[2],
            "sender": r[3],
            "text": r[4],
            "reply_to": r[5],
            "quoted_text": r[6] or "",
        }
        for r in ordered
    ]
    return {
        "group_id": gid,
        "group_name": "Yazılım(İÖ) 4. Sınıf",
        "messages": msgs,
    }


def run_live_stress_suite() -> dict[str, Any]:
    """Run live E2E scenarios against cloud FreeLLMAPI (`furat-llm-ah26`) without spamming WhatsApp."""
    import scripts.bot_qa_audit as qa

    api_key = qa._get_azure_app_setting("FREELLMAPI_API_KEY")
    if not api_key:
        return {"mode": "live", "ok": False, "error": "FREELLMAPI_API_KEY not found in Azure App Settings"}

    y4_raw = _fetch_real_y4_group_from_azure(limit=23)
    now = datetime.now(settings.LOCAL_TZ)
    adv_msgs = build_synthetic_adversarial_messages(now)
    adv_raw = {
        "group_id": "g-live-synth",
        "group_name": "محادثة اختبار افتراضية",
        "messages": adv_msgs,
    }
    no_holiday_raw = {
        "group_id": "g-no-hol",
        "group_name": "مجموعة بدون عطل",
        "messages": [
            {
                "msg_id": "nh1",
                "timestamp": (now - timedelta(hours=2)).isoformat(),
                "sender": "Ali",
                "text": "أستاذ Hasan أرسل واجب البرمجة اليوم الساعة 16:00.",
                "reply_to": None,
                "quoted_text": "",
            },
            {
                "msg_id": "nh2",
                "timestamp": (now - timedelta(hours=1)).isoformat(),
                "sender": "Sara",
                "text": "ملف السلايدات على Debsis متاح الآن.",
                "reply_to": None,
                "quoted_text": "",
            },
        ],
    }

    scenarios = [
        {
            "name": "real_yazilim4_4types_23msgs",
            "raw_group": y4_raw,
            "message_types": ["professors", "courses", "cancellations", "files_slides"],
            "message_limit": 100,
            "max_tasks": 0,
            "expect_empty": False,
        },
        {
            "name": "synth_holidays_implicit_snow",
            "raw_group": adv_raw,
            "message_types": ["holidays"],
            "message_limit": 50,
            "max_tasks": 5,
            "expect_empty": False,
        },
        {
            "name": "synth_cancellations_turkish_arabic_qa",
            "raw_group": adv_raw,
            "message_types": ["cancellations"],
            "message_limit": 50,
            "max_tasks": 5,
            "expect_empty": False,
        },
        {
            "name": "synth_exams_and_assignments",
            "raw_group": adv_raw,
            "message_types": ["exams_questions", "assignments_projects"],
            "message_limit": 50,
            "max_tasks": 5,
            "expect_empty": False,
        },
        {
            "name": "synth_all_important_noise_flood",
            "raw_group": adv_raw,
            "message_types": ["all_important"],
            "message_limit": 20,
            "max_tasks": 6,
            "expect_empty": False,
        },
        {
            "name": "synth_zero_holiday_no_hallucination",
            "raw_group": no_holiday_raw,
            "message_types": ["holidays"],
            "message_limit": 50,
            "max_tasks": 5,
            "expect_empty": True,
        },
    ]

    sg._reset_model_cooldowns()
    kw = settings.get_effective_keywords()
    results: list[dict[str, Any]] = []

    with mock.patch.object(sg, "FREELLMAPI_BASE_URL", "https://furat-llm-ah26.azurewebsites.net/v1"), mock.patch.object(
        sg, "FREELLMAPI_URL", "https://furat-llm-ah26.azurewebsites.net/v1/chat/completions"
    ), mock.patch.object(sg, "FREELLMAPI_API_KEY", api_key):
        for sc in scenarios:
            t0 = time.time()
            raw_g = sc["raw_group"]
            types = sc["message_types"]
            mlim = sc["message_limit"]
            mtsk = sc["max_tasks"]
            specific = types != ["all_important"]

            stage1 = fm.select_important_messages(
                [raw_g], kw, message_limit=mlim, message_types=types
            )[0]
            if specific:
                ctx = fm.build_semantic_context_group(raw_g, stage1, message_limit=mlim)
                digests = sg.summarize(
                    [ctx], max_items=mtsk, message_types=types, semantic_filter=True
                )
            else:
                digests = sg.summarize(
                    [stage1], max_items=mtsk, message_types=types, semantic_filter=False
                )
            latency = round(time.time() - t0, 2)

            if sc["expect_empty"]:
                ok = len(digests) == 0
                results.append({
                    "scenario": sc["name"],
                    "ok": ok,
                    "latency_s": latency,
                    "digests_count": len(digests),
                    "model_used": None if not digests else digests[0].get("model_used"),
                    "generation_mode": "empty_as_expected" if ok else "unexpected_output",
                })
                continue

            if not digests and specific and int(stage1.get("relevant_count", 0)) > 0:
                digests = sg.summarize(
                    [stage1], max_items=mtsk, message_types=types, semantic_filter=False
                )

            issues: list[str] = []
            dg = digests[0] if digests else {}
            if not dg:
                issues.append("empty digest list returned")
            else:
                issues.extend(validate_rendered_digest_contract(dg, forbid_error_prefix=True))
                if dg.get("generation_mode") != "ai":
                    issues.append(f"generation_mode={dg.get('generation_mode')}")

            results.append({
                "scenario": sc["name"],
                "ok": not issues,
                "latency_s": latency,
                "model_used": dg.get("model_used"),
                "generation_mode": dg.get("generation_mode"),
                "bullets_count": len(dg.get("summary_bullets") or []),
                "sample_bullets": (dg.get("summary_bullets") or [])[:3],
                "issues": issues,
            })

    passed = sum(1 for r in results if r["ok"])
    return {
        "mode": "live",
        "total_scenarios": len(results),
        "passed": passed,
        "ok": passed == len(results),
        "scenarios": results,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Adversarial stress tests for Furat Digest Bot")
    parser.add_argument("--offline", action="store_true", help="Run exhaustive offline adversarial matrix")
    parser.add_argument("--live", action="store_true", help="Run live E2E scenarios against Azure FreeLLMAPI")
    parser.add_argument("--json", action="store_true", help="Print full JSON report")
    args = parser.parse_args()

    run_off = args.offline or not args.live
    run_lv = args.live

    report: dict[str, Any] = {}
    all_ok = True
    if run_off:
        off_res = run_offline_stress_suite()
        report["offline"] = off_res
        all_ok = all_ok and bool(off_res.get("ok"))
    if run_lv:
        lv_res = run_live_stress_suite()
        report["live"] = lv_res
        all_ok = all_ok and bool(lv_res.get("ok"))
    report["overall_ok"] = all_ok

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        if "offline" in report:
            o = report["offline"]
            print(f"OFFLINE MATRIX: {o['passed']}/{o['total_cases']} passed (ok={o['ok']})")
            for fail in o.get("failed_cases", [])[:10]:
                print("  FAIL:", fail)
        if "live" in report:
            lv = report["live"]
            print(f"LIVE E2E: {lv.get('passed', 0)}/{lv.get('total_scenarios', 0)} passed (ok={lv.get('ok')})")
            for sc in lv.get("scenarios", []):
                print(
                    f"  {'PASS' if sc['ok'] else 'FAIL'} {sc['scenario']} "
                    f"({sc.get('latency_s')}s, model={sc.get('model_used')}, "
                    f"mode={sc.get('generation_mode')}, bullets={sc.get('bullets_count', 0)})"
                )
                for b in sc.get("sample_bullets", []):
                    print(f"    • {b}")
                if sc.get("issues"):
                    print(f"    issues={sc['issues']}")

    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
