"""Scheduled & on-demand QA audit, output-intent analyzer, deploy, and notifier CLI."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config.settings as settings
from execution import filter_university_messages as fm
from execution import summarize_groups as sg
from execution import telegram_send_digest as tg
from execution import whatsapp_neonize as wn

BOT_APP_NAME = "furat-digest-bot-ah26"
BOT_URL = "https://furat-digest-bot-ah26.azurewebsites.net"
BOT_SCM_URL = "https://furat-digest-bot-ah26.scm.azurewebsites.net"
LLM_URL = "https://furat-llm-ah26.azurewebsites.net"
RESOURCE_GROUP = "furat-bot-rg-italynorth"
FALLBACK_AZ_CMD = Path(
    r"C:\Users\kat20\.gemini\antigravity\brain\1cf8b26e-402f-4220-a147-4254a6765c55\scratch\azure-cli\bin\az.cmd"
)

EXPECTED_COMMANDS = [
    "start",
    "furat_digest",
    "settings",
    "limit",
    "tasks",
    "types",
    "chat",
    "ask",
    "last",
    "status",
    "login_wa",
    "myid",
]

_SECRET_REDACT_PATTERNS = [
    (re.compile(r"\bbot\d+:[A-Za-z0-9_-]{20,}"), "bot[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"), "sk-[REDACTED]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{12,}", re.IGNORECASE), r"\1[REDACTED]"),
]

_STOPWORDS = {
    "في", "من", "على", "الى", "إلى", "عن", "مع", "هذا", "هذه", "ذلك", "التي", "الذي",
    "كان", "كانت", "يكون", "تكون", "ان", "إن", "أن", "لا", "ما", "لم", "لن", "قد", "هو",
    "هي", "هم", "انا", "أنا", "نحن", "انت", "أنت", "كل", "بعد", "قبل", "عند", "او", "أو",
    "ثم", "بس", "يعني", "والله", "يا", "شو", "كيف", "وين", "ليش", "هلق", "مشان", "عشان",
    "السلام", "عليكم", "وبركاته", "الله", "حدا", "عنده", "اذا", "علي", "وقت",
    "bir", "ve", "bu", "da", "de", "ne", "var", "yok", "ama", "için", "icin", "ile", "mi",
    "mı", "mu", "mü", "ben", "sen", "biz", "siz", "çok", "cok", "gibi", "kadar", "daha",
    "değil", "nasıl", "zaman",
    "the", "and", "for", "with", "that", "this", "from", "are", "you", "not", "have", "can",
}

_TOKEN_RE = re.compile(r"[A-Za-zçğıöşüÇĞİÖŞÜ\u0621-\u064A]{3,}")


def _redact_sensitive(text: str) -> str:
    """Scrub secrets and phone numbers from diagnostic text or log snippets."""
    cleaned = tg._scrub_phone_numbers(text)
    for pat, repl in _SECRET_REDACT_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def _find_az_cmd() -> Path | None:
    """Locate the Azure CLI binary without assuming a single hardcoded install."""
    env_path = os.getenv("AZ_CLI_PATH", "").strip()
    if env_path and Path(env_path).exists():
        return Path(env_path)
    which_az = shutil.which("az")
    if which_az:
        return Path(which_az)
    if FALLBACK_AZ_CMD.exists():
        return FALLBACK_AZ_CMD
    return None


def _run_az(args: list[str], timeout: int = 45) -> subprocess.CompletedProcess[str]:
    """Run Azure CLI safely with captured output."""
    az = _find_az_cmd()
    if az is None:
        raise RuntimeError("Azure CLI binary not found")
    return subprocess.run(
        [str(az), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _get_azure_token() -> str:
    """Obtain an Azure ARM Bearer token in memory for Kudu API calls."""
    proc = _run_az(
        [
            "account",
            "get-access-token",
            "--resource",
            "https://management.azure.com",
            "--query",
            "accessToken",
            "-o",
            "tsv",
        ]
    )
    token = proc.stdout.strip()
    if proc.returncode != 0 or not token:
        err = _redact_sensitive(proc.stderr.strip() or proc.stdout.strip())
        raise RuntimeError(f"Failed getting Azure access token: {err[:200]}")
    return token


def _get_azure_app_setting(name: str) -> str:
    """Read a single Azure Web App setting value in memory without printing it."""
    proc = _run_az(
        [
            "webapp",
            "config",
            "appsettings",
            "list",
            "-g",
            RESOURCE_GROUP,
            "-n",
            BOT_APP_NAME,
            "-o",
            "json",
        ]
    )
    if proc.returncode != 0:
        err = _redact_sensitive(proc.stderr.strip())
        raise RuntimeError(f"Failed reading Azure app settings: {err[:200]}")
    items = json.loads(proc.stdout)
    for item in items:
        if item.get("name") == name:
            return str(item.get("value") or "")
    return ""


def _http_get_with_retry(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 45.0,
    retries: int = 2,
) -> httpx.Response:
    """Perform HTTP GET with simple backoff for Azure F1 cold starts."""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.get(url, headers=headers)
            if resp.status_code in (502, 503, 504) and attempt < retries:
                time.sleep(5)
                continue
            return resp
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(5)
    assert last_exc is not None
    raise last_exc


def check_bot_health() -> dict[str, Any]:
    """Verify Azure bot `/health?check=neonize` and unauthorized webhook rejection."""
    out: dict[str, Any] = {"ok": False}
    try:
        r_health = _http_get_with_retry(f"{BOT_URL}/health?check=neonize")
        data = r_health.json()
        with httpx.Client(timeout=20) as client:
            r_unauth = client.post(f"{BOT_URL}/telegram-webhook", content=b"{}")
        ok = (
            r_health.status_code == 200
            and data.get("status") == "ok"
            and data.get("backend") == "neonize"
            and data.get("neonize_ready") is True
            and r_unauth.status_code == 403
        )
        out.update({
            "ok": ok,
            "health_status_code": r_health.status_code,
            "health_body": data,
            "unauth_webhook_status_code": r_unauth.status_code,
        })
    except Exception as exc:
        out["error"] = _redact_sensitive(f"{type(exc).__name__}: {exc}")
    return out


def check_llm_health() -> dict[str, Any]:
    """Verify cloud FreeLLMAPI `/api/ping` and authenticated `/v1/models`."""
    out: dict[str, Any] = {"ok": False}
    try:
        r_ping = _http_get_with_retry(f"{LLM_URL}/api/ping")
        api_key = _get_azure_app_setting("FREELLMAPI_API_KEY")
        if not api_key:
            return {
                "ok": False,
                "ping_status_code": r_ping.status_code,
                "error": "FREELLMAPI_API_KEY not found in Azure app settings",
            }
        r_models = _http_get_with_retry(
            f"{LLM_URL}/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        models = r_models.json().get("data", []) if r_models.is_success else []
        available = sum(1 for m in models if m.get("available", True))
        ok = r_ping.status_code == 200 and r_models.status_code == 200 and available >= 1
        out.update({
            "ok": ok,
            "ping_status_code": r_ping.status_code,
            "models_status_code": r_models.status_code,
            "total_models": len(models),
            "available_models": available,
        })
    except Exception as exc:
        out["error"] = _redact_sensitive(f"{type(exc).__name__}: {exc}")
    return out


def check_telegram_webhook() -> dict[str, Any]:
    """Verify Telegram getWebhookInfo and getMyCommands match Azure deployment."""
    token = settings.TELEGRAM_BOT_TOKEN
    if not token:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN missing in local .env"}
    base = f"https://api.telegram.org/bot{token}"
    try:
        with httpx.Client(timeout=20) as client:
            r_wh = client.get(f"{base}/getWebhookInfo")
            r_cmd = client.get(f"{base}/getMyCommands")
        wh_info = r_wh.json().get("result", {}) if r_wh.is_success else {}
        cmds = [c.get("command") for c in (r_cmd.json().get("result", []) if r_cmd.is_success else [])]
        expected_url = f"{BOT_URL}/telegram-webhook"
        pending = int(wh_info.get("pending_update_count", 0) or 0)
        last_err = str(wh_info.get("last_error_message") or "")
        missing_cmds = [c for c in EXPECTED_COMMANDS if c not in cmds]
        ok = (
            r_wh.is_success
            and wh_info.get("url") == expected_url
            and not last_err
            and pending < 10
            and not missing_cmds
        )
        return {
            "ok": ok,
            "webhook_url": wh_info.get("url"),
            "pending_update_count": pending,
            "last_error_message": _redact_sensitive(last_err),
            "registered_commands": cmds,
            "missing_commands": missing_cmds,
        }
    except Exception as exc:
        return {"ok": False, "error": _redact_sensitive(f"{type(exc).__name__}: {exc}")}


def _check_markdown_v1_balance(text: str) -> list[str]:
    """Flag legacy Telegram Markdown v1 parse hazards likely to trigger 400 fallback."""
    hazards: list[str] = []
    if text.count("*") % 2 != 0:
        hazards.append("unbalanced_*")
    if text.count("`") % 2 != 0:
        hazards.append("unbalanced_backtick")
    # Underscore outside URLs can break Telegram Markdown v1
    text_no_urls = re.sub(r"https?://\S+", "", text)
    if text_no_urls.count("_") % 2 != 0:
        hazards.append("unbalanced_underscore_outside_url")
    return hazards


def _parse_iso_epoch(ts_str: str) -> int | None:
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=settings.LOCAL_TZ)
        return int(dt.timestamp())
    except ValueError:
        return None


def _audit_live_digests_and_db(
    digest_files: list[Path],
    db_path: Path | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Audit live saved digests against intent & mine candidate university keywords."""
    digest_reports: list[dict[str, Any]] = []
    conn: sqlite3.Connection | None = None
    jid_to_name_map: dict[str, str] = {}

    if db_path is not None and db_path.exists():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            for row in conn.execute("SELECT jid, name FROM groups").fetchall():
                jid_to_name_map[str(row["jid"])] = str(row["name"]).strip()
        except sqlite3.Error:
            pass

    try:
        for df in digest_files:
            try:
                payload = json.loads(df.read_text(encoding="utf-8"))
            except Exception as exc:
                digest_reports.append({"file": df.name, "ok": False, "error": str(exc)})
                continue

            digests = payload.get("digests", [])
            send_results = {r.get("group_id"): r.get("status") for r in payload.get("send_results", [])}
            req_win = payload.get("time_window", {})
            win_start_ep = _parse_iso_epoch(str(req_win.get("start") or ""))
            win_end_ep = _parse_iso_epoch(str(req_win.get("end") or ""))

            grp_findings: list[dict[str, Any]] = []
            for d in digests:
                gid = d.get("group_id", "")
                gname = d.get("group_name", "")
                bullets = d.get("summary_bullets") or []
                bullet_strs = [str(b) for b in bullets]
                has_error_bullet = any(b.startswith(("⚠️", "❌")) for b in bullet_strs)
                intent_leak = sg._bullets_look_invalid(bullet_strs)
                rendered = tg._format_digest(d)
                chunks = tg._chunk_text(rendered, tg.MAX_MESSAGE_LENGTH)
                non_rtl_lines = [
                    i + 1
                    for i, ln in enumerate(rendered.splitlines())
                    if ln and not ln.startswith("━") and not ln.startswith("\u200F")
                ]
                phone_leaks = sum(
                    1
                    for cand in tg._PHONE_CANDIDATE_RE.findall(rendered)
                    if tg._is_phone_number_match(cand)
                )
                md_hazards = _check_markdown_v1_balance(rendered)
                send_status = send_results.get(gid, "unknown")

                db_window_count: int | None = None
                if conn is not None:
                    jid = gid if "@" in str(gid) else (wn._match_group_jid(str(gname), jid_to_name_map) or "")
                    if jid and win_start_ep is not None and win_end_ep is not None:
                        row = conn.execute(
                            "SELECT COUNT(*) FROM messages WHERE group_jid=? AND ts_epoch>=? AND ts_epoch<=?",
                            (jid, win_start_ep, win_end_ep),
                        ).fetchone()
                        db_window_count = int(row[0]) if row else 0

                stats = d.get("stats", {})
                grp_ok = (
                    send_status != "failed"
                    and not has_error_bullet
                    and not intent_leak
                    and len(bullets) > 0
                    and len(non_rtl_lines) == 0
                    and phone_leaks == 0
                    and all(len(c) <= tg.MAX_MESSAGE_LENGTH for c in chunks)
                )
                grp_findings.append({
                    "group_name": gname,
                    "ok": grp_ok,
                    "send_status": send_status,
                    "bullets_count": len(bullets),
                    "actions_count": len(d.get("action_items") or []),
                    "has_error_bullet": has_error_bullet,
                    "intent_leak": intent_leak,
                    "stats": stats,
                    "db_window_count": db_window_count,
                    "non_rtl_line_numbers": non_rtl_lines,
                    "phone_leaks": phone_leaks,
                    "markdown_v1_hazards": md_hazards,
                    "max_chunk_len": max((len(c) for c in chunks), default=0),
                })

            digest_reports.append({
                "file": df.name,
                "request_id": payload.get("request_id"),
                "time_window": req_win,
                "groups_count": len(digests),
                "ok": all(g["ok"] for g in grp_findings) if grp_findings else True,
                "groups": grp_findings,
            })

        keyword_mining: dict[str, Any] = {
            "recent_7d_messages": 0,
            "candidate_keywords": [],
            "discovered_professors": [],
            "discovered_courses": [],
            "sample_unmatched": [],
        }
        if conn is not None:
            since_7d = int((datetime.now(settings.LOCAL_TZ) - timedelta(days=7)).timestamp())
            rows = conn.execute(
                "SELECT text, timestamp FROM messages WHERE ts_epoch >= ? ORDER BY ts_epoch DESC LIMIT 1200",
                (since_7d,),
            ).fetchall()
            keyword_mining["recent_7d_messages"] = len(rows)
            kw_re = fm._build_keyword_regex(fm._flatten_keywords(settings.get_effective_keywords()))
            prof_re = re.compile(
                r"\b([A-Za-zçğıöşüÇĞİÖŞÜ]{2,20})\s+hoca(?:m|nın|ya|dan)?\b",
                re.IGNORECASE,
            )
            course_re = re.compile(
                r"\b([A-Za-zçğıöşüÇĞİÖŞÜ]{2,20})\s+(?:dersi|dersinin|dersinde|dersine|sınavı|vizesi|finali)\b",
                re.IGNORECASE,
            )
            non_prof_words = {
                "ama", "var", "yok", "dedi", "demi", "demişti", "biri", "bende",
                "teşekkürler", "arkadaşlar", "başkan", "derste", "dersinde", "dersini",
            }
            non_course_words = {
                "bu", "son", "ilk", "yarın", "bugün", "hocanın", "hoca", "hafta",
                "dönem", "proje", "onun", "bunun",
            }
            prof_counts: Counter[str] = Counter()
            course_counts: Counter[str] = Counter()
            token_counts: Counter[str] = Counter()
            samples: list[str] = []
            for row in rows:
                txt = str(row["text"] or "").strip()
                for p in prof_re.findall(txt):
                    low_p = p.lower()
                    if low_p not in non_prof_words and low_p not in _STOPWORDS:
                        prof_counts[p.title() if p[0].isupper() else low_p] += 1
                for c in course_re.findall(txt):
                    low_c = c.lower()
                    if low_c not in non_course_words and low_c not in _STOPWORDS:
                        course_counts[low_c] += 1
                if len(txt) < 25 or fm._is_trivial_noise(txt):
                    continue
                norm = fm._normalise_text(txt)
                if kw_re is not None and kw_re.search(norm):
                    continue
                no_urls = re.sub(r"https?://\S+", " ", norm)
                for tok in _TOKEN_RE.findall(no_urls):
                    low = tok.lower()
                    if low not in _STOPWORDS and len(low) >= 3:
                        token_counts[low] += 1
                if len(samples) < 5:
                    samples.append(_redact_sensitive(txt[:140]))
            keyword_mining["candidate_keywords"] = [
                {"token": tok, "count": cnt}
                for tok, cnt in token_counts.most_common(12)
                if cnt >= 2
            ]
            keyword_mining["discovered_professors"] = [
                {"name": name, "count": cnt} for name, cnt in prof_counts.most_common(10)
            ]
            keyword_mining["discovered_courses"] = [
                {"course": crs, "count": cnt} for crs, cnt in course_counts.most_common(10)
            ]
            keyword_mining["sample_unmatched"] = samples
    finally:
        if conn is not None:
            conn.close()

    return digest_reports, keyword_mining


def _check_latest_startup_log(
    client: httpx.Client,
    auth_headers: dict[str, str],
) -> dict[str, Any]:
    """Compare newest *_success.log and *_failure.log in Kudu StartupLogs."""
    try:
        r_sl = client.get(f"{BOT_SCM_URL}/api/vfs/LogFiles/StartupLogs/", headers=auth_headers)
        if not r_sl.is_success:
            return {"ok": True, "latest_status": "unknown", "http_status": r_sl.status_code}
        entries = [
            e for e in r_sl.json()
            if isinstance(e, dict)
            and int(e.get("size") or 0) > 0
            and str(e.get("name", "")).lower().endswith(".log")
        ]
        success_logs = sorted(
            [e for e in entries if str(e.get("name", "")).endswith("_success.log")],
            key=lambda e: str(e.get("mtime") or ""),
            reverse=True,
        )
        failure_logs = sorted(
            [e for e in entries if str(e.get("name", "")).endswith("_failure.log")],
            key=lambda e: str(e.get("mtime") or ""),
            reverse=True,
        )

        def _parse_ts(val: str) -> float:
            try:
                return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return 0.0

        s_mtime = str(success_logs[0].get("mtime") or "") if success_logs else ""
        f_mtime = str(failure_logs[0].get("mtime") or "") if failure_logs else ""
        s_ts = _parse_ts(s_mtime)
        f_ts = _parse_ts(f_mtime)

        if f_ts > s_ts:
            latest_status = "failure"
            tail = ""
            f_name = str(failure_logs[0].get("name") or "")
            if f_name:
                r_fail = client.get(
                    f"{BOT_SCM_URL}/api/vfs/LogFiles/StartupLogs/{f_name}",
                    headers=auth_headers,
                )
                if r_fail.is_success:
                    tail = _redact_sensitive(r_fail.text[-1500:])
            return {
                "ok": False,
                "latest_status": latest_status,
                "latest_success_mtime": s_mtime,
                "latest_failure_mtime": f_mtime,
                "failure_tail": tail,
            }

        latest_status = "success" if s_ts > 0 else "unknown"
        return {
            "ok": True,
            "latest_status": latest_status,
            "latest_success_mtime": s_mtime,
            "latest_failure_mtime": f_mtime,
        }
    except Exception as exc:
        return {"ok": False, "latest_status": "error", "error": _redact_sensitive(str(exc))}


def check_azure_data_and_audit_outputs() -> dict[str, Any]:
    """Inspect Azure `/home/data/`, download snapshots safely, and audit logs & outputs."""
    out: dict[str, Any] = {"ok": False}
    snap_dir = PROJECT_ROOT / ".tmp" / "qa_snapshot"
    digests_snap = snap_dir / "digests"
    digests_snap.mkdir(parents=True, exist_ok=True)

    try:
        token = _get_azure_token()
        auth_headers = {"Authorization": f"Bearer {token}"}

        with httpx.Client(timeout=45) as client:
            r_data = client.get(f"{BOT_SCM_URL}/api/vfs/data/", headers=auth_headers)
            if not r_data.is_success:
                return {"ok": False, "error": f"Kudu /api/vfs/data/ returned HTTP {r_data.status_code}"}
            data_entries = r_data.json()
            files_by_name = {e.get("name"): e for e in data_entries if isinstance(e, dict)}

            required = {
                "wa_session.db": (files_by_name.get("wa_session.db") or {}).get("size", 0),
                "wa_messages.db": (files_by_name.get("wa_messages.db") or {}).get("size", 0),
                "state.json": (files_by_name.get("state.json") or {}).get("size", 0),
                "user_prefs.json": (files_by_name.get("user_prefs.json") or {}).get("size", 0),
            }
            data_ok = required["wa_session.db"] > 0 and required["wa_messages.db"] > 0

            # Download wa_messages.db snapshot (read-only copy locally)
            db_snap_path = snap_dir / "wa_messages.db"
            if required["wa_messages.db"] > 0:
                r_db = client.get(f"{BOT_SCM_URL}/api/vfs/data/wa_messages.db", headers=auth_headers)
                if r_db.is_success:
                    db_snap_path.write_bytes(r_db.content)

            # Download up to 3 latest saved digests
            r_dig_list = client.get(f"{BOT_SCM_URL}/api/vfs/data/digests/", headers=auth_headers)
            digest_files: list[Path] = []
            digest_mtimes: dict[str, str] = {}
            if r_dig_list.is_success:
                dig_entries = [
                    e for e in r_dig_list.json()
                    if isinstance(e, dict) and str(e.get("name", "")).endswith(".json")
                ]
                dig_entries.sort(key=lambda e: str(e.get("mtime") or ""), reverse=True)
                for entry in dig_entries[:3]:
                    name = str(entry["name"])
                    digest_mtimes[name] = str(entry.get("mtime") or "")
                    r_d = client.get(f"{BOT_SCM_URL}/api/vfs/data/digests/{name}", headers=auth_headers)
                    if r_d.is_success:
                        dst = digests_snap / name
                        dst.write_bytes(r_d.content)
                        digest_files.append(dst)

            # Audit digests and mine candidate keywords
            digest_audit, keyword_mining = _audit_live_digests_and_db(
                digest_files,
                db_snap_path if db_snap_path.exists() else None,
            )

            # Scan latest Docker application log (tail 30 KB)
            log_errors: list[str] = []
            latest_log_name = ""
            r_logs = client.get(f"{BOT_SCM_URL}/api/vfs/LogFiles/", headers=auth_headers)
            if r_logs.is_success:
                log_entries = [
                    e for e in r_logs.json()
                    if isinstance(e, dict)
                    and "kudu" not in str(e.get("name", "")).lower()
                ]
                app_logs = [
                    e for e in log_entries
                    if str(e.get("name", "")).endswith("default_docker.log")
                ]
                if not app_logs:
                    app_logs = [
                        e for e in log_entries
                        if str(e.get("name", "")).endswith("_docker.log")
                    ]
                app_logs.sort(key=lambda e: str(e.get("mtime") or ""), reverse=True)
                if app_logs:
                    latest_log_name = str(app_logs[0]["name"])
                    r_log_txt = client.get(
                        f"{BOT_SCM_URL}/api/vfs/LogFiles/{latest_log_name}",
                        headers=auth_headers,
                    )
                    if r_log_txt.is_success:
                        tail = r_log_txt.text[-30000:]
                        err_re = re.compile(
                            r"(\|\s*ERROR\b|\|\s*CRITICAL\b|Traceback|Exception|"
                            r"Telegram rejected Markdown|DetailsLevel:\s*ERR|ContainerStartupFailure)",
                            re.IGNORECASE,
                        )
                        for line in tail.splitlines():
                            if err_re.search(line):
                                log_errors.append(_redact_sensitive(line.strip())[:240])
                        log_errors = log_errors[-25:]

            startup_check = _check_latest_startup_log(client, auth_headers)

        deploy_ts = _parse_iso_epoch(str(startup_check.get("latest_success_mtime") or ""))
        latest_is_pre_deploy = False
        if digest_audit and deploy_ts:
            latest_mtime = digest_mtimes.get(str(digest_audit[0].get("file") or ""), "")
            latest_ep = _parse_iso_epoch(latest_mtime)
            latest_is_pre_deploy = bool(latest_ep and latest_ep < deploy_ts)

        latest_digest_ok = (
            True
            if (not digest_audit or latest_is_pre_deploy)
            else bool(digest_audit[0].get("ok", True))
        )
        historical_slice = digest_audit if latest_is_pre_deploy else digest_audit[1:]
        historical_digest_warnings = [
            {"file": d.get("file"), "request_id": d.get("request_id")}
            for d in historical_slice
            if not d.get("ok", True)
        ]

        out.update({
            "ok": data_ok and latest_digest_ok and bool(startup_check.get("ok", True)),
            "data_files": required,
            "startup_check": startup_check,
            "live_digest_audit": digest_audit,
            "historical_digest_warnings": historical_digest_warnings,
            "keyword_mining": keyword_mining,
            "latest_log_file": latest_log_name,
            "log_errors": log_errors,
        })
    except Exception as exc:
        out["error"] = _redact_sensitive(f"{type(exc).__name__}: {exc}")
    return out


def _gather_python_targets() -> list[Path]:
    targets: list[Path] = [PROJECT_ROOT / "bot.py"]
    for folder in ("config", "execution", "orchestration", "scripts", "tests"):
        d = PROJECT_ROOT / folder
        if d.exists():
            targets.extend(sorted(p for p in d.glob("*.py") if p.is_file()))
    return targets


def check_static_and_local_tests() -> dict[str, Any]:
    """Run py_compile, unittest discovery, LF hygiene checks, and UX audit hints."""
    py_targets = [str(p) for p in _gather_python_targets()]
    comp_proc = subprocess.run(
        [sys.executable, "-m", "py_compile", *py_targets],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )

    test_proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    combined_test_out = (test_proc.stdout + "\n" + test_proc.stderr).strip()
    m_ran = re.search(r"Ran (\d+) tests? in ([0-9.]+)s", combined_test_out)
    tests_ran = int(m_ran.group(1)) if m_ran else 0

    lf_issues: list[str] = []
    for rel in ("requirements-azure.txt", "entrypoint.sh", "deploy/azure_setup.sh"):
        p = PROJECT_ROOT / rel
        if p.exists() and b"\r" in p.read_bytes():
            lf_issues.append(rel)

    env_exists = (PROJECT_ROOT / ".env").exists()

    # Non-failing continuous-improvement checks
    suggestions: list[dict[str, str]] = []
    bot_src = (PROJECT_ROOT / "bot.py").read_text(encoding="utf-8")
    if "آخر {prefs['message_limit']} رسالة" in bot_src or "آخر {num} رسالة" in bot_src:
        suggestions.append({
            "area": "ux_copy_clarity",
            "file": "bot.py",
            "detail": (
                "Some strings in bot.py still label message_limit as 'آخر N رسالة' "
                "instead of clarifying full-window importance selection ('أهم N رسالة')."
            ),
        })

    header_src = (PROJECT_ROOT / "execution" / "telegram_send_digest.py").read_text(encoding="utf-8")
    if 'meta.get("time_window")' not in header_src:
        suggestions.append({
            "area": "digest_header_intent",
            "file": "execution/telegram_send_digest.py",
            "detail": (
                "_format_header receives meta['time_window'] from digest_pipeline.py "
                "but does not display the selected time window in the summary header."
            ),
        })

    ok = comp_proc.returncode == 0 and test_proc.returncode == 0 and not lf_issues and env_exists
    return {
        "ok": ok,
        "py_compile_ok": comp_proc.returncode == 0,
        "py_compile_error": _redact_sensitive(comp_proc.stderr.strip()),
        "unittest_ok": test_proc.returncode == 0,
        "tests_ran": tests_ran,
        "unittest_summary": "\n".join(combined_test_out.splitlines()[-8:]),
        "lf_issues": lf_issues,
        "env_exists": env_exists,
        "candidate_improvements": suggestions,
    }


def run_audit(skip_cloud: bool = False) -> dict[str, Any]:
    """Run local + cloud QA checks and return structured report dictionary."""
    local_res = check_static_and_local_tests()
    report: dict[str, Any] = {
        "timestamp": datetime.now(settings.LOCAL_TZ).isoformat(),
        "skip_cloud": skip_cloud,
        "local_tests_and_static": local_res,
    }

    overall_ok = bool(local_res["ok"])
    if not skip_cloud:
        bot_health = check_bot_health()
        llm_health = check_llm_health()
        tg_wh = check_telegram_webhook()
        azure_audit = check_azure_data_and_audit_outputs()
        report.update({
            "bot_health": bot_health,
            "llm_health": llm_health,
            "telegram_webhook": tg_wh,
            "azure_data_and_outputs": azure_audit,
        })
        overall_ok = (
            overall_ok
            and bool(bot_health.get("ok"))
            and bool(llm_health.get("ok"))
            and bool(tg_wh.get("ok"))
            and bool(azure_audit.get("ok"))
        )

        # Merge runtime findings into candidate_improvements
        extra_suggestions = list(local_res.get("candidate_improvements", []))
        for d_rep in azure_audit.get("live_digest_audit", []):
            for g in d_rep.get("groups", []):
                if g.get("markdown_v1_hazards"):
                    extra_suggestions.append({
                        "area": "markdown_v1_safety",
                        "file": "execution/telegram_send_digest.py",
                        "detail": (
                            f"Live digest group '{g.get('group_name')}' had Markdown v1 hazards: "
                            f"{g['markdown_v1_hazards']}"
                        ),
                    })
        if azure_audit.get("keyword_mining", {}).get("candidate_keywords"):
            top_toks = [
                f"{x['token']}({x['count']})"
                for x in azure_audit["keyword_mining"]["candidate_keywords"][:6]
            ]
            extra_suggestions.append({
                "area": "keyword_enrichment",
                "file": "config/settings.py",
                "detail": f"Recurring tokens in unmatched student messages: {', '.join(top_toks)}",
            })
        if azure_audit.get("historical_digest_warnings"):
            extra_suggestions.append({
                "area": "historical_digest_audit",
                "file": ".tmp/qa_snapshot/digests",
                "detail": (
                    f"{len(azure_audit['historical_digest_warnings'])} older historical digest(s) "
                    "predate recent fixes or had warnings."
                ),
            })
        if azure_audit.get("log_errors"):
            extra_suggestions.append({
                "area": "runtime_log_errors",
                "file": azure_audit.get("latest_log_file", "LogFiles"),
                "detail": f"Found {len(azure_audit['log_errors'])} error/warning lines in recent container logs.",
            })
        report["candidate_improvements"] = extra_suggestions
    else:
        report["candidate_improvements"] = list(local_res.get("candidate_improvements", []))

    report["overall_ok"] = overall_ok
    return report


def _build_deploy_zip(zip_path: Path) -> int:
    """Create a clean Azure deploy zip using `requirements-azure.txt` as `requirements.txt`."""
    exclude_dirs = {
        ".venv", "venv", ".tmp", "selenium-profile", "data",
        "deploy", "tests", "scripts", "logs", ".git", "__pycache__",
    }
    exclude_files = {
        "whatsapp_digest_selenium.py",
        ".env",
        "requirements.txt",
        "requirements-azure.txt",
    }

    azure_req = PROJECT_ROOT / "requirements-azure.txt"
    if not azure_req.exists():
        raise FileNotFoundError(f"Missing Azure requirements file: {azure_req}")
    azure_req_text = azure_req.read_text(encoding="utf-8")
    if "tornado" not in azure_req_text or "neonize" not in azure_req_text:
        raise RuntimeError("requirements-azure.txt must include both tornado and neonize")

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    file_count = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(PROJECT_ROOT):
            dirs[:] = sorted(d for d in dirs if d not in exclude_dirs)
            for fname in sorted(files):
                if fname in exclude_files:
                    continue
                if fname.startswith(".env.") and fname != ".env.example":
                    continue
                if fname.endswith((".pyc", ".pyo", ".log")):
                    continue
                full_path = Path(root) / fname
                rel = full_path.relative_to(PROJECT_ROOT).as_posix()
                zf.write(full_path, arcname=rel)
                file_count += 1
        zf.write(azure_req, arcname="requirements.txt")
        file_count += 1
    return file_count


def run_deploy() -> int:
    """Verify tests, package code, deploy via Kudu OneDeploy, and verify live health."""
    print("1/4 Running py_compile and unittest before deploy...")
    local_res = check_static_and_local_tests()
    if not local_res["ok"]:
        print(json.dumps(local_res, indent=2, ensure_ascii=False))
        return 1

    zip_path = PROJECT_ROOT / ".tmp" / "qa_deploy.zip"
    file_count = _build_deploy_zip(zip_path)
    print(f"2/4 Built deploy zip ({file_count} files, {zip_path.stat().st_size} bytes)")

    token = _get_azure_token()
    auth_headers = {"Authorization": f"Bearer {token}"}

    print("3/4 Uploading via Kudu OneDeploy (async)...")
    with httpx.Client(timeout=120) as client:
        r_pub = client.post(
            f"{BOT_SCM_URL}/api/publish?type=zip&async=true",
            headers={**auth_headers, "Content-Type": "application/zip"},
            content=zip_path.read_bytes(),
        )
        if not r_pub.is_success:
            print(f"Deploy upload failed: HTTP {r_pub.status_code} {r_pub.text[:300]}")
            return 1

        deadline = time.time() + 300
        deploy_status = None
        while time.time() < deadline:
            r_st = client.get(f"{BOT_SCM_URL}/api/deployments/latest", headers=auth_headers)
            if r_st.is_success:
                st = r_st.json()
                deploy_status = st.get("status")
                if st.get("complete") is True:
                    print(f"   Kudu deployment finished (id={st.get('id')}, status={deploy_status})")
                    break
            time.sleep(5)
        else:
            print("Deploy timed out waiting for Kudu completion")
            return 1

    if deploy_status != 4:
        print(f"Deploy did not succeed (status={deploy_status})")
        return 1

    print("4/4 Waiting 25s for container recycle and verifying live startup...")
    time.sleep(25)
    last_startup: dict[str, Any] = {}
    with httpx.Client(timeout=30) as check_client:
        for attempt in range(1, 7):
            health = check_bot_health()
            if health.get("ok"):
                time.sleep(12)
                health2 = check_bot_health()
                last_startup = _check_latest_startup_log(check_client, auth_headers)
                if health2.get("ok") and last_startup.get("latest_status") == "success":
                    print(
                        "Deploy verified healthy:",
                        json.dumps({"health": health2, "startup": last_startup}, ensure_ascii=False),
                    )
                    return 0
                print(
                    f"   Attempt {attempt}/6 settled check incomplete "
                    f"(health2={health2.get('ok')}, startup={last_startup.get('latest_status')}), retrying in 15s..."
                )
            else:
                last_startup = _check_latest_startup_log(check_client, auth_headers)
                print(
                    f"   Probe {attempt}/6 not ready yet (startup={last_startup.get('latest_status')}), waiting 15s..."
                )
            time.sleep(15)

    print("Post-deploy health check failed:", json.dumps(last_startup, ensure_ascii=False))
    return 1


def _resolve_notify_chat_id() -> str:
    """Resolve target Telegram chat ID from local settings or Azure App Settings."""
    if settings.TELEGRAM_ALLOWED_CHAT_IDS:
        return settings.TELEGRAM_ALLOWED_CHAT_IDS[0]
    try:
        raw_ids = _get_azure_app_setting("TELEGRAM_ALLOWED_CHAT_IDS")
        for cid in raw_ids.split(","):
            if cid.strip():
                return cid.strip()
    except Exception:
        pass
    return ""


def run_notify(text: str) -> int:
    """Send an Arabic RTL notification to the primary allowed Telegram chat ID."""
    chat_id = _resolve_notify_chat_id()
    if not settings.TELEGRAM_BOT_TOKEN or not chat_id:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_ALLOWED_CHAT_IDS", file=sys.stderr)
        return 1
    msg_id = tg._send_message(chat_id, text)
    if msg_id:
        print(f"Notification sent (message_id={msg_id})")
        return 0
    print("Failed to send Telegram notification", file=sys.stderr)
    return 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Furat Bot QA audit, deploy, and notifier")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--audit", action="store_true", help="Run full QA & live audit (default)")
    mode.add_argument("--deploy", action="store_true", help="Verify tests and deploy cleanly to Azure")
    mode.add_argument("--notify", type=str, help="Send notification text to Telegram")
    mode.add_argument("--notify-file", type=Path, help="Send UTF-8 file contents to Telegram")

    parser.add_argument("--json", action="store_true", help="Print audit report as JSON")
    parser.add_argument("--skip-cloud", action="store_true", help="Run local tests & checks only")
    args = parser.parse_args()

    if args.deploy:
        return run_deploy()
    if args.notify_file is not None:
        return run_notify(args.notify_file.read_text(encoding="utf-8"))
    if args.notify is not None:
        return run_notify(args.notify)

    report = run_audit(skip_cloud=args.skip_cloud)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(
            f"QA Audit | overall_ok={report['overall_ok']} | "
            f"tests={report['local_tests_and_static']['tests_ran']} "
            f"({'OK' if report['local_tests_and_static']['unittest_ok'] else 'FAIL'})"
        )
        if not args.skip_cloud:
            print(
                f"Cloud    | bot_ok={report['bot_health'].get('ok')} | "
                f"llm_ok={report['llm_health'].get('ok')} "
                f"({report['llm_health'].get('available_models', '?')} models) | "
                f"webhook_ok={report['telegram_webhook'].get('ok')} | "
                f"data_ok={report['azure_data_and_outputs'].get('ok')}"
            )
            print(f"Logs     | recent errors found: {len(report['azure_data_and_outputs'].get('log_errors', []))}")
        if report["candidate_improvements"]:
            print("Suggestions:")
            for s in report["candidate_improvements"]:
                print(f"  - [{s['area']}] {s['file']}: {s['detail']}")
    return 0 if report["overall_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
