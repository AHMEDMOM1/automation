"""
orchestration/digest_pipeline.py — Layer 2

Full pipeline: parse command → fetch → filter → summarize → send → update state.
Handles retries for transient failures and saves artifacts for debug.
"""

import json
import logging
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx

from config.settings import (
    DEFAULT_TIME_WINDOW,
    DIGEST_ARTIFACTS_DIR,
    FREELLMAPI_BASE_URL,
    LOCAL_TZ,
    RETENTION_DAYS,
    SEND_EMPTY_GROUPS,
    WHATSAPP_GROUP_MAP,
    WHATSAPP_GROUP_NAMES,
    WHATSAPP_SOURCE,
    format_message_types_label,
    get_effective_keywords,
    normalize_message_types,
)
from execution.filter_university_messages import (
    build_semantic_context_group,
    filter_by_time_window,
    filter_messages,
    select_important_messages,
)
from execution.message_store import cleanup_old_files
from execution.state_update_last_processed import get_last_processed, update_state
from execution.summarize_groups import build_extractive_fallback_digest, summarize
from execution.telegram_send_digest import _format_window_label, send_digest, send_photo
from execution.whatsapp_errors import FetchError, SessionExpiredError

logger = logging.getLogger(__name__)


def _wake_llm_server_async() -> None:
    """Warm up cloud FreeLLMAPI instance in background while WhatsApp syncs."""
    base_root = FREELLMAPI_BASE_URL.rsplit("/v1", 1)[0].rstrip("/")
    if not base_root or "127.0.0.1" in base_root or "localhost" in base_root:
        return

    def _ping() -> None:
        try:
            httpx.get(f"{base_root}/api/ping", timeout=20)
        except Exception:
            pass

    threading.Thread(target=_ping, daemon=True).start()


def _dispatch_fetch_messages(
    time_window: dict[str, Any],
    groups_scope: str,
    groups_list: list[str] | None,
    qr_callback: Any,
    message_limit: int | None = None,
) -> list[dict[str, Any]]:
    if WHATSAPP_SOURCE.lower() == "neonize":
        from execution.whatsapp_neonize import fetch_messages_neonize

        return fetch_messages_neonize(
            time_window,
            groups_scope,
            groups_list,
            qr_callback=qr_callback,
            message_limit=message_limit,
        )

    from execution.whatsapp_fetch_messages import fetch_messages

    return fetch_messages(
        time_window,
        groups_scope,
        groups_list,
        qr_callback=qr_callback,
        message_limit=message_limit,
    )


def _is_error_digest(digest: dict[str, Any]) -> bool:
    bullets = digest.get("summary_bullets") or []
    return bool(bullets and str(bullets[0]).startswith("⚠️"))


def _format_ts_rtl(ts_iso: str) -> str:
    """Format an ISO timestamp cleanly for Arabic RTL so Telegram BiDi does not reverse date/time."""
    raw = str(ts_iso or "").strip()
    if len(raw) >= 16 and "T" in raw:
        date_part = raw[:10]
        time_part = raw[11:16]
        return f"بتاريخ {date_part} الساعة {time_part}"
    return raw


def _build_empty_window_keyboard(
    retry_mode: str = "",
) -> dict[str, Any]:
    """Provide one-click time-window expansion (and backlog resume) buttons."""
    rows: list[list[dict[str, str]]] = []
    if retry_mode:
        rows.append([
            {"text": "🔄 إكمال المزامنة وإعادة التلخيص", "callback_data": f"run_tw:{retry_mode}"}
        ])
    rows.extend([
        [
            {"text": "⏱ آخر 24 ساعة", "callback_data": "run_tw:24h"},
            {"text": "⏱ آخر 48 ساعة", "callback_data": "run_tw:48h"},
        ],
        [
            {"text": "⏱ آخر 7 أيام", "callback_data": "run_tw:168h"},
            {"text": "📋 فتح لوحة التلخيص", "callback_data": "back_main"},
        ],
    ])
    return {"inline_keyboard": rows}


def _send_empty_window_notice(
    chat_id: str,
    time_window: dict[str, Any],
    filtered_all: list[dict[str, Any]],
    message_types: list[str] | None = None,
) -> None:
    """Send an accurate per-group empty-window notice with one-click expansion buttons."""
    from execution.telegram_send_digest import _send_message

    total_raw = sum(int(g.get("total_in_window", 0)) for g in filtered_all)
    win_mode = str((time_window or {}).get("mode") or "")
    win_lbl = _format_window_label(win_mode)
    selected_names = [
        str(g.get("group_name") or "").strip()
        for g in filtered_all
        if str(g.get("group_name") or "").strip()
    ]
    lines: list[str] = []
    incomplete_backlog = False
    retry_mode = ""

    if total_raw == 0:
        sync_state: dict[str, Any] = {}
        if WHATSAPP_SOURCE.lower() == "neonize":
            try:
                from execution.whatsapp_neonize import get_last_sync_state

                sync_state = get_last_sync_state() or {}
            except Exception:
                sync_state = {}

        preview_total = int(sync_state.get("offline_preview_total") or 0)
        live_stored = int(sync_state.get("live_msgs_stored") or 0)
        incomplete_backlog = preview_total > 0 and not bool(sync_state.get("offline_sync_done"))

        if incomplete_backlog:
            retry_mode = win_mode if win_mode in ("6h", "12h", "24h", "48h", "168h", "since_last", "all") else "24h"
            lines.append(
                f"\u200F⚠️ لم تكتمل مزامنة الرسائل المتراكمة مع واتساب بعد "
                f"(قرابة {preview_total} رسالة في الانتظار، وتم حفظ {live_stored} رسالة جديدة في هذه الجولة)."
            )
        else:
            lines.append(
                f"\u200Fℹ️ لم تصل أي رسائل جديدة في المجموعات المختارة خلال الفترة المحددة ({win_lbl})."
            )

        if WHATSAPP_SOURCE.lower() == "neonize":
            try:
                from execution.whatsapp_neonize import (
                    get_latest_archived_timestamp,
                    get_latest_archived_timestamps_by_group,
                )

                per_group = get_latest_archived_timestamps_by_group(selected_names)
                if per_group:
                    label_hdr = (
                        "\u200F🕒 آخر نشاط وصل حتى الآن في المجموعات المختارة:"
                        if incomplete_backlog
                        else "\u200F🕒 آخر نشاط مسجّل في المجموعات المختارة:"
                    )
                    lines.append(label_hdr)
                    for gname, ts in per_group.items():
                        lines.append(f"\u200F📌 {gname}: {_format_ts_rtl(ts)}")
                else:
                    latest_ts = get_latest_archived_timestamp()
                    if latest_ts:
                        lines.append(
                            f"\u200F🕒 آخر نشاط محفوظ في الأرشيف: {_format_ts_rtl(latest_ts)}"
                        )
            except Exception:
                pass
        lines.append(
            "\u200F💡 اضغط «إكمال المزامنة» لاستئناف سحب بقية الرسائل، أو وسّع الفترة من الأزرار أدناه:"
            if incomplete_backlog
            else "\u200F💡 يمكنك توسيع الفترة الزمنية مباشرةً من الأزرار أدناه:"
        )
    else:
        norm_types = normalize_message_types(message_types)
        if norm_types != ["all_important"]:
            type_lbl = format_message_types_label(norm_types, short=True)
            lines.append(
                f"\u200Fℹ️ لا توجد رسائل مطابقة للنوع المختار ({type_lbl}) "
                f"ضمن {win_lbl} (إجمالي رسائل الفترة: {total_raw})."
            )
        else:
            lines.append(
                f"\u200Fℹ️ لا توجد رسائل جامعية مهمة ضمن {win_lbl} "
                f"(إجمالي رسائل الفترة: {total_raw})."
            )
        lines.append("\u200F💡 يمكنك توسيع الفترة أو تعديل الإعدادات من الأزرار أدناه:")

    _send_message(
        chat_id,
        "\n".join(lines),
        reply_markup=_build_empty_window_keyboard(retry_mode=retry_mode),
    )


# ── Public API ────────────────────────────────────────────────────────


def run_digest(command_payload: dict[str, Any]) -> dict[str, Any]:
    """
    Execute the full digest pipeline.

    Parameters
    ----------
    command_payload : dict
        {
          "request_id": str,
          "telegram_chat_id": str,
          "command": str,
          "time_window": "since_last" | "24h" | "custom",
          "start_time": optional ISO-8601,
          "end_time": optional ISO-8601,
          "groups_scope": "all" | "mapped_only" | "list",
          "groups_list": optional list[str],
        }

    Returns
    -------
    dict  {"status": "success"|"error", "details": ...}
    """
    request_id = command_payload.get("request_id", str(uuid.uuid4()))
    chat_id = command_payload["telegram_chat_id"]

    try:
        # 1 — Parse time window
        time_window = _resolve_time_window(command_payload)
        logger.info("Digest %s — window: %s", request_id, time_window)

        # 2 — Resolve scope & limits
        groups_scope = command_payload.get("groups_scope", "all")
        groups_list = command_payload.get("groups_list")
        message_limit = command_payload.get("message_limit")
        max_tasks = command_payload.get("max_tasks")
        message_types = normalize_message_types(command_payload.get("message_types"))

        # 3 — Fetch messages (send QR photo to Telegram if headless session expired)
        def _send_qr_to_telegram(png_bytes: bytes) -> None:
            send_photo(
                chat_id,
                png_bytes,
                "📱 جلسة واتساب تحتاج تسجيل دخول — امسح رمز QR من هاتفك خلال 90 ثانية:",
            )

        logger.info(
            "Fetching WhatsApp messages (backend=%s, message_limit=%s)…",
            WHATSAPP_SOURCE,
            message_limit,
        )
        _wake_llm_server_async()
        raw_groups = _dispatch_fetch_messages(
            time_window,
            groups_scope,
            groups_list,
            qr_callback=_send_qr_to_telegram,
            message_limit=message_limit,
        )

        # 4 — Filter by time window first, then rank & pick top-N important messages
        logger.info("Applying time window filter across %d groups…", len(raw_groups))
        time_filtered = filter_by_time_window(raw_groups, time_window)

        logger.info(
            "Scoring & selecting top %s important messages across %d groups (types=%s)…",
            message_limit or "all",
            len(time_filtered),
            message_types,
        )
        filtered_all = select_important_messages(
            time_filtered,
            get_effective_keywords(),
            message_limit=message_limit,
            message_types=message_types,
        )

        digests: list[dict[str, Any]] = []
        specific_mode = message_types != ["all_important"]

        if specific_mode:
            semantic_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for raw_grp, stage1_grp in zip(time_filtered, filtered_all):
                if raw_grp.get("messages"):
                    ctx_grp = build_semantic_context_group(
                        raw_grp, stage1_grp, message_limit=message_limit
                    )
                    if ctx_grp.get("messages"):
                        semantic_pairs.append((ctx_grp, stage1_grp))

            if semantic_pairs:
                logger.info(
                    "Running Stage-2 semantic filter & summarization across %d groups (types=%s)…",
                    len(semantic_pairs),
                    message_types,
                )
                for ctx_grp, stage1_grp in semantic_pairs:
                    group_digests = summarize(
                        [ctx_grp],
                        max_items=max_tasks,
                        message_types=message_types,
                        semantic_filter=True,
                    )
                    had_err = any(_is_error_digest(d) for d in group_digests)
                    if (not group_digests or had_err) and int(stage1_grp.get("relevant_count", 0)) > 0:
                        logger.warning(
                            "Stage-2 semantic summary %s despite %d Stage-1 matches for %s; "
                            "falling back to Stage-1 summary",
                            "errored" if had_err else "returned empty",
                            stage1_grp.get("relevant_count", 0),
                            stage1_grp.get("group_name", ""),
                        )
                        stage1_digests = summarize(
                            [stage1_grp],
                            max_items=max_tasks,
                            message_types=message_types,
                            semantic_filter=False,
                        )
                        if stage1_digests:
                            group_digests = stage1_digests

                    recovered_digests: list[dict[str, Any]] = []
                    for gd in group_digests:
                        if _is_error_digest(gd):
                            src_grp = stage1_grp if stage1_grp.get("messages") else ctx_grp
                            err_reason = str((gd.get("summary_bullets") or [""])[0])
                            logger.warning(
                                "Using extractive Arabic fallback for %s after LLM errors (%s)",
                                src_grp.get("group_name", ""),
                                err_reason,
                            )
                            recovered_digests.append(
                                build_extractive_fallback_digest(
                                    src_grp,
                                    max_items=max_tasks,
                                    message_types=message_types,
                                    reason=err_reason,
                                )
                            )
                        else:
                            recovered_digests.append(gd)
                    digests.extend(recovered_digests)

            if not digests:
                if SEND_EMPTY_GROUPS and time_filtered:
                    for eg in time_filtered:
                        digests.append({
                            "group_id": eg["group_id"],
                            "group_name": eg["group_name"],
                            "language": "ar",
                            "time_window": {
                                "start": time_window.get("start", ""),
                                "end": time_window.get("end", ""),
                            },
                            "stats": {"relevant_msgs": 0, "senders": 0},
                            "summary_bullets": [
                                "ℹ️ لا توجد رسائل مطابقة للنوع المختار ضمن الفترة المحددة."
                            ],
                            "announcements": [],
                            "action_items": [],
                        })
                else:
                    _send_empty_window_notice(
                        chat_id,
                        time_window,
                        filtered_all,
                        message_types=message_types,
                    )
                    return {"status": "success", "details": "no_relevant_messages"}
        else:
            relevant_groups = [g for g in filtered_all if g["relevant_count"] > 0]
            empty_groups = [g for g in filtered_all if g["relevant_count"] == 0]

            if not relevant_groups and not (SEND_EMPTY_GROUPS and empty_groups):
                _send_empty_window_notice(
                    chat_id,
                    time_window,
                    filtered_all,
                    message_types=message_types,
                )
                return {"status": "success", "details": "no_relevant_messages"}

            # 5 — Summarize relevant groups only (+ empty notices if enabled)
            if relevant_groups:
                logger.info("Generating summaries via FreeLLMAPI (max_tasks=%s)…", max_tasks)
                raw_digests = summarize(
                    relevant_groups,
                    max_items=max_tasks,
                    message_types=message_types,
                    semantic_filter=False,
                )
                grp_by_id = {g["group_id"]: g for g in relevant_groups}
                for gd in raw_digests:
                    if _is_error_digest(gd) and gd["group_id"] in grp_by_id:
                        err_reason = str((gd.get("summary_bullets") or [""])[0])
                        logger.warning(
                            "Using extractive Arabic fallback for %s after LLM errors (%s)",
                            gd.get("group_name", ""),
                            err_reason,
                        )
                        digests.append(
                            build_extractive_fallback_digest(
                                grp_by_id[gd["group_id"]],
                                max_items=max_tasks,
                                message_types=message_types,
                                reason=err_reason,
                            )
                        )
                    else:
                        digests.append(gd)

            if SEND_EMPTY_GROUPS and empty_groups:
                for eg in empty_groups:
                    digests.append({
                        "group_id": eg["group_id"],
                        "group_name": eg["group_name"],
                        "language": eg.get("dominant_language", "ar"),
                        "time_window": {
                            "start": time_window.get("start", ""),
                            "end": time_window.get("end", ""),
                        },
                        "stats": {"relevant_msgs": 0, "senders": 0},
                        "summary_bullets": [
                            "ℹ️ لا توجد رسائل جامعية مطابقة ضمن الفترة المحددة."
                        ],
                        "announcements": [],
                        "action_items": [],
                    })

        # 6 — Send to Telegram
        logger.info("Sending digest to Telegram…")
        send_results = send_digest(
            chat_id,
            digests,
            meta={
                "message_limit": message_limit,
                "max_tasks": max_tasks,
                "time_window": time_window.get("mode", ""),
                "message_types": message_types,
            },
        )

        # 7 — Update state (only after successful send & non-fallback AI summary)
        sent_status = {r["group_id"]: r["status"] for r in send_results}
        for digest in digests:
            gid = digest["group_id"]
            bullets = digest.get("summary_bullets") or []
            has_error = bool(bullets and str(bullets[0]).startswith("⚠️"))
            is_fallback = digest.get("generation_mode") == "extractive_fallback"
            if sent_status.get(gid) == "sent" and not has_error and not is_fallback:
                end_ts = digest["time_window"].get("end")
                if end_ts:
                    update_state(gid, end_ts)

        # Save artifact for debug / reproducibility
        _save_artifact(request_id, {
            "request_id": request_id,
            "time_window": time_window,
            "request_meta": {
                "message_limit": message_limit,
                "max_tasks": max_tasks,
                "message_types": message_types,
                "groups_list": groups_list,
            },
            "digests": digests,
            "send_results": send_results,
        })

        return {"status": "success", "details": send_results}

    except SessionExpiredError:
        logger.error("WhatsApp session expired")
        from execution.telegram_send_digest import _send_message

        _send_message(
            chat_id,
            "⚠️ WhatsApp Web session expired. Please re-run and scan the QR code.",
        )
        return {"status": "error", "details": "session_expired"}

    except FetchError as exc:
        logger.error("Fetch error: %s", exc)
        from execution.telegram_send_digest import _send_message

        _send_message(chat_id, f"❌ Failed to fetch WhatsApp messages: {exc}")
        return {"status": "error", "details": str(exc)}

    except Exception as exc:
        logger.exception("Unexpected pipeline error")
        from execution.telegram_send_digest import _send_message

        _send_message(chat_id, f"❌ Digest pipeline error: {exc}")
        return {"status": "error", "details": str(exc)}


# ── Internals ─────────────────────────────────────────────────────────


def _resolve_time_window(payload: dict[str, Any]) -> dict[str, Any]:
    """
    Convert the command payload into an explicit {start, end, mode, ...} time window.
    """
    mode = payload.get("time_window", DEFAULT_TIME_WINDOW)
    now = datetime.now(LOCAL_TZ)

    if mode == "all":
        return {"mode": "all", "start": "", "end": now.isoformat()}

    if mode == "custom":
        start_str = payload["start_time"]
        end_str = payload["end_time"]
        try:
            s_dt = datetime.fromisoformat(start_str)
            if s_dt.tzinfo is None:
                start_str = s_dt.replace(tzinfo=LOCAL_TZ).isoformat()
        except ValueError:
            pass
        try:
            e_dt = datetime.fromisoformat(end_str)
            if e_dt.tzinfo is None:
                end_str = e_dt.replace(tzinfo=LOCAL_TZ).isoformat()
        except ValueError:
            pass
        return {"mode": "custom", "start": start_str, "end": end_str}

    if mode == "since_last":
        scope = payload.get("groups_scope", "all")
        group_ids = (
            payload.get("groups_list", [])
            if scope == "list"
            else (list(WHATSAPP_GROUP_MAP.keys()) or list(WHATSAPP_GROUP_NAMES))
        )
        fallback_start = (now - timedelta(hours=24)).isoformat()
        per_group_start = {
            gid: (get_last_processed(gid) or fallback_start)
            for gid in group_ids
        }
        valid = [ts for ts in per_group_start.values() if ts]
        start = min(valid) if valid else fallback_start
        return {
            "mode": "since_last",
            "start": start,
            "end": now.isoformat(),
            "per_group_start": per_group_start,
        }

    # Default: "24h" or any numeric-hour shorthand
    hours = 24
    if str(mode).endswith("h"):
        try:
            hours = int(str(mode)[:-1])
        except ValueError:
            pass
    return {
        "mode": mode,
        "start": (now - timedelta(hours=hours)).isoformat(),
        "end": now.isoformat(),
    }


def _save_artifact(request_id: str, data: dict[str, Any]) -> None:
    """Persist digest artifact for reproducibility / debugging and prune old files."""
    DIGEST_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    path = DIGEST_ARTIFACTS_DIR / f"{request_id}.json"
    try:
        path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        logger.info("Artifact saved: %s", path)
    except Exception as exc:
        logger.warning("Could not save artifact: %s", exc)
    try:
        cleanup_old_files(RETENTION_DAYS)
    except Exception as exc:
        logger.warning("Could not run retention cleanup: %s", exc)
