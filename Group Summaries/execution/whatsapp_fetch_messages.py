"""
execution/whatsapp_fetch_messages.py

Fetches WhatsApp group messages via Selenium (WhatsApp Web scraping).

Opens a Chrome window with a persisted profile (QR login saved),
searches for each target group, and extracts the last N message bubbles.

Returns normalised per-group message dicts matching the directive schema.
"""

import hashlib
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, List

from selenium import webdriver
from selenium.common.exceptions import (
    SessionNotCreatedException,
    StaleElementReferenceException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from webdriver_manager.chrome import ChromeDriverManager

from config.settings import (
    CHROME_BINARY,
    CHROMEDRIVER_PATH,
    LOCAL_TZ,
    SELENIUM_HEADLESS,
    SELENIUM_PROFILE_DIR,
    SELENIUM_INITIAL_WAIT,
    SELENIUM_CHAT_WAIT,
    LAST_N_MESSAGES,
    WHATSAPP_GROUP_NAMES,
    MAX_MESSAGES_PER_GROUP,
)

from execution.whatsapp_errors import (
    ChatNotFoundError,
    FetchError,
    SessionExpiredError,
    is_system_message,
)

logger = logging.getLogger(__name__)
_SELENIUM_LOCK = threading.Lock()


# ── Public API ────────────────────────────────────────────────────────

def fetch_messages(
    time_window: dict[str, str],
    group_scope: str = "all",
    group_list: list[str] | None = None,
    qr_callback: Callable[[bytes], None] | None = None,
    message_limit: int | None = None,
) -> list[dict[str, Any]]:
    """
    Fetch messages from WhatsApp groups via Selenium (WhatsApp Web).

    Parameters
    ----------
    time_window : dict
        {"start": ISO-8601, "end": ISO-8601}  — used for metadata only;
        Selenium scrapes the last N visible messages regardless of time.
    group_scope : str
        "all" | "list"
    group_list : list[str] | None
        Explicit group names when group_scope == "list".
    qr_callback : Callable[[bytes], None] | None
        Optional callback invoked with PNG screenshot bytes if QR login is shown.
    message_limit : int | None
        Maximum messages per group to read (defaults to LAST_N_MESSAGES).

    Returns
    -------
    list[dict]
        One dict per group:
        {
          "group_id": "...",
          "group_name": "...",
          "messages": [ {msg_id, timestamp, sender, text, reply_to, attachments} ]
        }
    """
    target_groups = _resolve_groups(group_scope, group_list)
    effective_limit = (
        min(max(1, int(message_limit)), MAX_MESSAGES_PER_GROUP)
        if (message_limit is not None and int(message_limit) > 0)
        else LAST_N_MESSAGES
    )

    if not target_groups:
        logger.warning("No target groups configured. Check WHATSAPP_GROUP_NAMES in .env")
        return []

    results: list[dict[str, Any]] = []
    missing_groups: list[str] = []

    with _SELENIUM_LOCK:
        driver = _build_driver()
        try:
            driver.get("https://web.whatsapp.com")
            logger.info("📱 Opening WhatsApp Web… If QR is shown, scan it.")
            _wait_for_whatsapp_ready(driver, qr_callback=qr_callback)
            logger.info("✅ WhatsApp Web ready.")

            for group_name in target_groups:
                try:
                    opened_title = _open_chat_by_name(driver, group_name)
                    logger.info("📂 Opened: %s", opened_title)

                    start_dt = _parse_bubble_start_dt(time_window, group_name)
                    raw_messages = _extract_last_messages(
                        driver, effective_limit, start_dt=start_dt
                    )
                    logger.info(
                        "📨 Extracted %d messages from '%s'",
                        len(raw_messages), opened_title,
                    )

                    # Hard cap per directive
                    if len(raw_messages) > MAX_MESSAGES_PER_GROUP:
                        logger.warning(
                            "Group %s has %d messages — capping at %d",
                            opened_title, len(raw_messages), MAX_MESSAGES_PER_GROUP,
                        )
                        raw_messages = raw_messages[-MAX_MESSAGES_PER_GROUP:]

                    # Normalise into the directive schema
                    normalised = _normalise_messages(raw_messages, opened_title)
                    logger.info(
                        "📋 Group '%s': %d raw → %d normalised messages",
                        group_name, len(raw_messages), len(normalised),
                    )

                    # Persist messages for durability
                    try:
                        from execution.message_store import save_group_messages
                        save_group_messages(group_name, opened_title, normalised)
                    except Exception as store_exc:
                        logger.warning("Could not persist messages: %s", store_exc)

                    results.append({
                        "group_id": group_name,        # use name as ID for Selenium
                        "group_name": group_name,      # always use the config name (subgroup label)
                        "messages": normalised,
                    })

                except ChatNotFoundError as exc:
                    logger.warning("⚠️ Skipping group '%s': %s", group_name, exc)
                    missing_groups.append(group_name)
                    continue

                except Exception as exc:
                    logger.error("Failed to fetch group '%s': %s", group_name, exc)
                    raise FetchError(f"Error fetching group {group_name}: {exc}") from exc

            if not results and missing_groups:
                raise FetchError(
                    f"None of the target groups were found in WhatsApp Web: {', '.join(missing_groups)}"
                )

        except SessionExpiredError:
            raise
        except FetchError:
            raise
        except Exception as exc:
            logger.error("Selenium error: %s", exc)
            raise FetchError(f"Selenium error: {exc}") from exc
        finally:
            time.sleep(1)
            driver.quit()
            logger.info("Browser closed.")

    return results


def login_whatsapp(qr_callback: Callable[[bytes], None] | None = None) -> str:
    """
    Open WhatsApp Web and verify/complete QR login so the session is persisted
    in SELENIUM_PROFILE_DIR.

    Returns
    -------
    str
        "already_logged_in" or "logged_in".
    """
    with _SELENIUM_LOCK:
        driver = _build_driver()
        try:
            driver.get("https://web.whatsapp.com")
            logger.info("📱 Opening WhatsApp Web for session check / QR login…")
            used_qr = _wait_for_whatsapp_ready(driver, qr_callback=qr_callback)
            # Allow IndexedDB / localStorage sync to flush before closing Chrome
            time.sleep(5)
            return "logged_in" if used_qr else "already_logged_in"
        except SessionExpiredError:
            raise
        except Exception as exc:
            logger.error("WhatsApp login error: %s", exc)
            raise FetchError(f"WhatsApp login error: {exc}") from exc
        finally:
            time.sleep(1)
            driver.quit()
            logger.info("Browser closed.")


# ── Selenium Internals ────────────────────────────────────────────────

def _build_driver() -> webdriver.Chrome:
    """Create a Chrome WebDriver with a persisted profile."""
    options = Options()

    # ✅ Separate profile to avoid crash & keep QR login
    profile_dir = os.path.abspath(SELENIUM_PROFILE_DIR)
    os.makedirs(profile_dir, exist_ok=True)
    options.add_argument(f"--user-data-dir={profile_dir}")

    # ✅ Options to reduce DevToolsActivePort issues on Windows & containers
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--remote-debugging-port=0")

    if SELENIUM_HEADLESS:
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1920,1080")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_argument("--lang=ar")
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
            if os.name == "nt"
            else "Mozilla/5.0 (X11; Linux x86_64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
        )
        options.add_argument(f"--user-agent={ua}")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option("useAutomationExtension", False)
    else:
        options.add_argument("--start-maximized")

    if CHROME_BINARY:
        options.binary_location = CHROME_BINARY

    if CHROMEDRIVER_PATH and os.path.exists(CHROMEDRIVER_PATH):
        service = Service(executable_path=CHROMEDRIVER_PATH)
    else:
        service = Service(ChromeDriverManager().install())

    try:
        driver = webdriver.Chrome(
            service=service,
            options=options,
        )
    except SessionNotCreatedException as exc:
        raise FetchError(
            "Chrome could not start — another Chrome window or digest job may "
            "already be using selenium-profile. Close it and retry."
        ) from exc
    return driver


def _wait_for_whatsapp_ready(
    driver: webdriver.Chrome,
    qr_callback: Callable[[bytes], None] | None = None,
) -> bool:
    """
    Wait until WhatsApp Web is ready enough to search.
    If qr_callback is provided and a QR code canvas appears, sends screenshots
    via qr_callback until login completes or times out.

    Returns True if QR login was required & completed, False if already logged in.
    Raises SessionExpiredError if the search box never appears.
    """
    time.sleep(min(SELENIUM_INITIAL_WAIT, 8))

    qr_sent = False
    last_qr_sent = 0.0

    for attempt in range(60):
        try:
            _find_search_box(driver)
            return qr_sent
        except Exception:
            if attempt == 0:
                logger.info("Waiting for WhatsApp Web chat list / QR login…")

        if qr_callback is not None and (
            not qr_sent or (time.monotonic() - last_qr_sent) >= 45
        ):
            try:
                has_canvas = bool(driver.find_elements(By.CSS_SELECTOR, "canvas"))
                has_pane = bool(driver.find_elements(By.CSS_SELECTOR, "#pane-side"))
                if has_canvas and not has_pane:
                    time.sleep(1.5)
                    png_bytes = driver.get_screenshot_as_png()
                    qr_callback(png_bytes)
                    qr_sent = True
                    last_qr_sent = time.monotonic()
            except Exception as qr_exc:
                logger.warning("Failed to capture/send QR screenshot: %s", qr_exc)

        time.sleep(2)

    raise SessionExpiredError(
        "WhatsApp Web not ready. If QR is shown, scan it then re-run."
    )


def _find_search_box(driver: webdriver.Chrome):
    """
    Locate the WhatsApp Web search field.
    Tries multiple XPaths as WhatsApp's DOM changes between versions.
    """
    candidates = [
        '//input[@data-tab="3"]',
        '//*[@data-tab="3"][@role="textbox"]',
        '//input[@role="textbox"]',
        '//div[@contenteditable="true"][@data-tab="3"]',
        '//div[@contenteditable="true"][@role="textbox"]',
    ]
    last_exc = None
    for xp in candidates:
        try:
            el = driver.find_element(By.XPATH, xp)
            return el
        except Exception as e:
            last_exc = e
    raise last_exc


def _normalize_match_text(text: str) -> str:
    """Strip BiDi control chars and collapse whitespace for title matching."""
    cleaned = re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _find_matching_chat_row(driver: webdriver.Chrome, chat_name: str):
    """
    Search visible chat rows inside #pane-side / [data-testid="chat-list"].
    Matches exact cell-frame-title first, then BiDi/word-order-insensitive title,
    then secondary/community labels inside the row.
    """
    target_norm = _normalize_match_text(chat_name).lower()
    target_tokens = [tok for tok in target_norm.split() if tok]

    rows = driver.find_elements(
        By.CSS_SELECTOR,
        '#pane-side [data-testid="cell-frame-container"], '
        '[data-testid="chat-list"] [data-testid="cell-frame-container"]',
    )

    exact_match = None
    token_match = None
    subtitle_match = None

    for row in rows:
        try:
            # Primary chat title inside the cell
            primary_spans = row.find_elements(
                By.CSS_SELECTOR, '[data-testid="cell-frame-title"] span[title]'
            )
            if not primary_spans:
                primary_spans = row.find_elements(By.CSS_SELECTOR, "span[title]")

            if primary_spans:
                primary_title = _normalize_match_text(
                    primary_spans[0].get_attribute("title") or primary_spans[0].text
                )
                primary_lower = primary_title.lower()
                if primary_lower == target_norm:
                    exact_match = row
                    break
                if (
                    token_match is None
                    and target_tokens
                    and all(tok in primary_lower for tok in target_tokens)
                ):
                    token_match = row

            # Secondary labels (e.g. Community parent name shown above/below title)
            if subtitle_match is None:
                for sp in row.find_elements(By.CSS_SELECTOR, "span[title]"):
                    sp_title = _normalize_match_text(sp.get_attribute("title") or "").lower()
                    if sp_title == target_norm or (
                        target_tokens and all(tok in sp_title for tok in target_tokens)
                    ):
                        subtitle_match = row
                        break
        except StaleElementReferenceException:
            continue

    return exact_match or token_match or subtitle_match


def _dismiss_blocking_dialogs(driver: webdriver.Chrome) -> None:
    """Close any modal dialog (e.g. E2E encryption info popup) blocking clicks."""
    from selenium.webdriver.common.action_chains import ActionChains

    try:
        dialogs = driver.find_elements(
            By.CSS_SELECTOR,
            '[role="dialog"][aria-modal="true"], '
            '[data-testid="confirm-popup"], '
            '[data-testid="highlight-e2e-message-modal"], '
            '[data-testid="popup-contents"]',
        )
        if not dialogs:
            return
        logger.info("Blocking modal dialog detected — dismissing")
        for btn_sel in (
            '[data-testid="popup-controls-ok"]',
            '[data-testid="popup-controls-cancel"]',
            '[role="dialog"] button',
        ):
            btns = driver.find_elements(By.CSS_SELECTOR, btn_sel)
            if btns:
                try:
                    btns[-1].click()
                    time.sleep(0.4)
                    return
                except Exception:
                    pass
        ActionChains(driver).send_keys(Keys.ESCAPE).perform()
        time.sleep(0.5)
    except Exception:
        pass


def _clear_search_box(driver: webdriver.Chrome) -> None:
    """Safely clear the WhatsApp search box, re-querying to avoid stale refs."""
    try:
        search = _find_search_box(driver)
        search.click()
        search.send_keys(Keys.CONTROL, "a")
        search.send_keys(Keys.BACKSPACE)
    except Exception:
        pass


def _open_chat_by_name(driver: webdriver.Chrome, chat_name: str) -> str:
    """
    Search for a chat/group by name and open it, retrying once on React re-render
    StaleElementReferenceException.
    """
    for attempt in range(2):
        try:
            return _open_chat_by_name_once(driver, chat_name)
        except StaleElementReferenceException:
            if attempt == 0:
                logger.warning(
                    "Stale DOM while opening '%s' — retrying once", chat_name
                )
                time.sleep(1)
                continue
            raise


def _open_chat_by_name_once(driver: webdriver.Chrome, chat_name: str) -> str:
    """
    Search for a chat/group by name and open it.
    Returns the opened chat title as WhatsApp shows it.
    """
    _dismiss_blocking_dialogs(driver)
    _clear_search_box(driver)
    time.sleep(0.5)

    # First check if an exact primary-title row is already visible in #pane-side
    # (avoids Community-subgroup shadowing in WhatsApp search, e.g. FÜ 3B)
    target_norm = _normalize_match_text(chat_name).lower()
    clicked = False
    direct_rows = driver.find_elements(
        By.CSS_SELECTOR,
        '#pane-side [data-testid="cell-frame-container"]',
    )
    for row in direct_rows:
        try:
            title_spans = row.find_elements(
                By.CSS_SELECTOR, '[data-testid="cell-frame-title"] span[title]'
            )
            if title_spans:
                row_title = _normalize_match_text(
                    title_spans[0].get_attribute("title") or ""
                ).lower()
                if row_title == target_norm:
                    row.click()
                    clicked = True
                    break
        except StaleElementReferenceException:
            continue
        except Exception:
            continue

    if not clicked:
        search = _find_search_box(driver)
        search.click()
        search.send_keys(Keys.CONTROL, "a")
        search.send_keys(Keys.BACKSPACE)
        time.sleep(0.3)
        search.send_keys(chat_name)
        time.sleep(2.5)

        if driver.find_elements(
            By.CSS_SELECTOR, '[data-testid="search-no-chats-or-contacts-container"]'
        ):
            _clear_search_box(driver)
            raise ChatNotFoundError(f"Group '{chat_name}' not found in WhatsApp Web")

        matched_row = _find_matching_chat_row(driver, chat_name)
        if matched_row is not None:
            try:
                matched_row.click()
                clicked = True
            except StaleElementReferenceException:
                raise
            except Exception as exc:
                logger.warning("Click failed on matched row for '%s': %s", chat_name, exc)

    if not clicked:
        _clear_search_box(driver)
        raise ChatNotFoundError(f"No matching chat result found for '{chat_name}'")

    time.sleep(SELENIUM_CHAT_WAIT)

    # ── Close info/member panel or modal popup if it opened ────────
    _close_info_panel_if_open(driver)
    _dismiss_blocking_dialogs(driver)

    # Read the header title of the opened chat
    header_title = chat_name  # safe default
    try:
        dedicated_title = driver.find_elements(
            By.CSS_SELECTOR,
            '[data-testid="conversation-info-header-chat-title"], '
            '[data-testid="conversation-info-header-chat-title-name"]',
        )
        for el in dedicated_title:
            val = _normalize_match_text(el.text)
            if val and not _looks_like_member_list(val):
                return val

        title_candidates = driver.find_elements(
            By.XPATH, '//header//span[@title]'
        )
        for candidate in title_candidates:
            title_val = _normalize_match_text(candidate.get_attribute("title") or "")
            if _looks_like_member_list(title_val):
                continue
            if title_val.lower() in ("announcements", "الإعلانات", "duyurular"):
                continue
            if title_val:
                header_title = title_val
                break
    except Exception:
        pass

    return header_title


def _escape_xpath(s: str) -> str:
    """Safely escape a string for use in an XPath expression."""
    if "'" not in s:
        return f"'{s}'"
    if '"' not in s:
        return f'"{s}"'
    # Contains both quotes — use concat()
    parts = s.split("'")
    return "concat(" + ', "\'", '.join(f"'{p}'" for p in parts) + ")"


def _looks_like_member_list(text: str) -> bool:
    """
    Return True if the text looks like a WhatsApp participant/member list
    rather than a group name.  Member lists typically contain:
      - Multiple phone numbers (+90 507 505 63 05, …)
      - Comma-separated names with phone numbers (ASCII ',' or Arabic '،')
      - The word "You" / "أنت" at the end
    """
    if not text or len(text) < 5:
        return False
    # Many commas (ASCII or Arabic '،') → likely a member list
    if text.count(",") + text.count("،") >= 3:
        return True
    # Contains phone numbers
    phone_pattern = r"\+?\d[\d\s\-]{7,}"
    if len(re.findall(phone_pattern, text)) >= 2:
        return True
    # Ends with "You" or "أنت" (WhatsApp convention for member lists)
    if text.rstrip().endswith(("You", "أنت", "Sen")):
        return True
    return False


def _close_info_panel_if_open(driver: webdriver.Chrome) -> None:
    """
    Detect if the group info / member-list panel is open and close it.
    The info panel typically contains elements with 'Members' or 'participants'
    text, or a close button on the right side.
    """
    try:
        # WhatsApp Web info panel has a close button or a specific section
        info_indicators = driver.find_elements(
            By.XPATH,
            '//div[@data-testid="chat-info-drawer"]'
            '|//span[contains(text(),"Members")]'
            '|//span[contains(text(),"participants")]'
            '|//span[contains(text(),"أعضاء")]'
            '|//span[contains(text(),"Üyeler")]'
        )
        if info_indicators:
            logger.info("Info panel detected — closing with Escape")
            from selenium.webdriver.common.action_chains import ActionChains
            ActionChains(driver).send_keys(Keys.ESCAPE).perform()
            time.sleep(1)
    except Exception:
        pass


_TIME_ONLY_RE = re.compile(
    r"^\s*\d{1,2}:\d{2}(?:\s*(?:[صم]|AM|PM))?\s*$", re.IGNORECASE
)
_PRE_PLAIN_RE = re.compile(
    r"\[(\d{1,2}:\d{2}(?:\s*(?:[صم]|AM|PM))?),\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})\]\s*(.+?):\s*$",
    re.IGNORECASE,
)


def _find_bubbles(driver: webdriver.Chrome):
    """Locate message bubbles using current and legacy WhatsApp Web selectors."""
    selectors = [
        (By.CSS_SELECTOR, '[data-testid^="conv-msg-"]'),
        (By.CSS_SELECTOR, '[data-testid="msg-container"]'),
        (By.XPATH, '//div[contains(@class,"message-in") or contains(@class,"message-out")]'),
    ]
    for by, sel in selectors:
        found = driver.find_elements(by, sel)
        if found:
            return found
    return []


def _parse_bubble_start_dt(
    time_window: dict[str, Any] | None, group_name: str
) -> datetime | None:
    """Resolve the cutoff start datetime for full-window Selenium scrolling."""
    if not time_window or time_window.get("mode") == "all":
        return None
    per_group = time_window.get("per_group_start") or {}
    raw = per_group.get(group_name) or time_window.get("start")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=LOCAL_TZ)


def _oldest_bubble_dt(bubbles) -> datetime | None:
    """Inspect the earliest visible bubbles and return their parsed aware datetime."""
    now_local = datetime.now(LOCAL_TZ)
    for bubble in bubbles[:3]:
        try:
            pre_els = bubble.find_elements(By.CSS_SELECTOR, "[data-pre-plain-text]")
            for pe in pre_els:
                iso_ts, _ = _parse_pre_plain_text(pe.get_attribute("data-pre-plain-text") or "")
                if not iso_ts:
                    continue
                if _TIME_ONLY_RE.fullmatch(iso_ts):
                    clock = _parse_clock_24h(iso_ts)
                    if clock:
                        dt_guess = now_local.replace(
                            hour=clock[0], minute=clock[1], second=0, microsecond=0
                        )
                        if dt_guess > now_local + timedelta(minutes=5):
                            dt_guess -= timedelta(days=1)
                        return dt_guess
                else:
                    dt = datetime.fromisoformat(iso_ts)
                    return dt if dt.tzinfo is not None else dt.replace(tzinfo=LOCAL_TZ)
        except Exception:
            continue
    return None


def _extract_last_messages(
    driver: webdriver.Chrome,
    n: int,
    start_dt: datetime | None = None,
) -> List[dict[str, str]]:
    """
    Extract messages from the currently open chat.
    When `start_dt` is provided, scrolls up until reaching messages older than `start_dt`
    (capped at MAX_MESSAGES_PER_GROUP) so the entire time window is captured.
    """
    from selenium.webdriver.common.action_chains import ActionChains

    full_window = start_dt is not None
    max_bubbles = max(n, MAX_MESSAGES_PER_GROUP) if full_window else n
    MAX_SCROLL_ATTEMPTS = 40 if full_window else 20

    # ── Step 0: Count initial bubbles ─────────────────────────────────
    bubbles = _find_bubbles(driver)
    logger.info(
        "🔍 Initial bubble count before scrolling: %d (cap=%d, start_dt=%s)",
        len(bubbles), max_bubbles, start_dt.isoformat() if start_dt else "none",
    )

    oldest_initial = _oldest_bubble_dt(bubbles) if full_window else None
    if (full_window and ((oldest_initial is not None and oldest_initial < start_dt) or len(bubbles) >= max_bubbles)) or (
        not full_window and len(bubbles) >= max_bubbles
    ):
        tail = bubbles[-max_bubbles:] if len(bubbles) > max_bubbles else bubbles
        return _extract_from_bubbles(tail)

    # ── Step 1: Focus message panel without clicking bubbles (avoids E2E modal)
    try:
        driver.execute_script("""
            var panel = document.querySelector('[data-testid="conversation-panel-messages"]');
            if (panel) panel.focus();
        """)
    except Exception:
        pass

    # ── Step 2: Scroll up using multiple strategies ───────────────────
    prev_count = len(bubbles)
    stall_count = 0

    for attempt in range(MAX_SCROLL_ATTEMPTS):
        # Strategy A: JavaScript scroll on the message panel (never sidebar)
        scroll_worked = False
        at_top = False
        try:
            scroll_js = """
            var panel = document.querySelector('[data-testid="conversation-panel-messages"]');
            var scrolled = false;
            var atTop = false;
            if (panel && panel.scrollHeight > panel.clientHeight) {
                if (panel.scrollTop > 2) {
                    panel.scrollTop = Math.max(0, panel.scrollTop - 2000);
                    scrolled = true;
                } else {
                    atTop = true;
                }
            }
            if (!scrolled && !atTop) {
                var msgs = document.querySelectorAll('[data-testid^="conv-msg-"], [data-testid="msg-container"], div[class*="message-in"], div[class*="message-out"]');
                if (msgs.length > 0) {
                    var parent = msgs[0].parentElement;
                    while (parent) {
                        if (parent.scrollHeight > parent.clientHeight) {
                            if (parent.scrollTop > 2) {
                                parent.scrollTop = Math.max(0, parent.scrollTop - 2000);
                                scrolled = true;
                            } else {
                                atTop = true;
                            }
                            break;
                        }
                        parent = parent.parentElement;
                    }
                    if (!scrolled && !parent) atTop = true;
                } else {
                    atTop = true;
                }
            }
            return {scrolled: scrolled, atTop: atTop};
            """
            scroll_res = driver.execute_script(scroll_js) or {}
            scroll_worked = bool(scroll_res.get("scrolled"))
            at_top = bool(scroll_res.get("atTop"))
        except Exception as e:
            logger.debug("JS scroll failed: %s", e)

        # Strategy B: Keyboard scroll (fallback only when not already at chat top)
        if not scroll_worked and not at_top:
            try:
                ActionChains(driver).send_keys(Keys.PAGE_UP).perform()
            except Exception:
                pass

        time.sleep(1.5)  # Wait for DOM to load new messages

        # Count bubbles after this scroll
        bubbles = _find_bubbles(driver)
        current_count = len(bubbles)
        logger.info(
            "📜 Scroll %d/%d: %d bubbles (was %d)",
            attempt + 1, MAX_SCROLL_ATTEMPTS, current_count, prev_count,
        )

        if full_window:
            oldest_dt = _oldest_bubble_dt(bubbles)
            if oldest_dt is not None and oldest_dt < start_dt:
                logger.info(
                    "✅ Reached window start (%s < %s) with %d bubbles",
                    oldest_dt.isoformat(), start_dt.isoformat(), current_count,
                )
                break

        if current_count >= max_bubbles:
            logger.info("✅ Got enough bubbles (%d >= %d)", current_count, max_bubbles)
            break

        if not scroll_worked and at_top and attempt >= 1 and current_count == prev_count:
            logger.info("⏹ Chat is already at the top (%d bubbles) — stopping scroll early", current_count)
            break

        if current_count == prev_count:
            stall_count += 1
            if stall_count >= 3:
                logger.info("⚠️ No new bubbles after 3 stalls — hit chat top")
                break
        else:
            stall_count = 0

        prev_count = current_count

    # ── Step 3: Re-fetch all bubbles and return within safety cap ─────
    bubbles = _find_bubbles(driver)
    logger.info("📊 Total bubbles after all scrolling: %d", len(bubbles))
    tail = bubbles[-max_bubbles:] if len(bubbles) > max_bubbles else bubbles

    return _extract_from_bubbles(tail)


def _extract_from_bubbles(bubbles) -> List[dict[str, str]]:
    """Extract messages from a list of bubble elements."""
    results: List[dict[str, str]] = []
    empty_count = 0

    for bubble in bubbles:
        msg = _extract_single_message(bubble)
        if msg:
            text = msg.get("text", "").strip()
            if text:
                results.append(msg)
            else:
                empty_count += 1
        else:
            empty_count += 1

    logger.info(
        "📨 Extracted %d messages from %d bubbles (%d empty/skipped)",
        len(results), len(bubbles), empty_count,
    )
    return results


def _parse_pre_plain_text(raw_attr: str) -> tuple[str, str]:
    """
    Parse '[5:31 م, 23/11/2026] @Ash_Hilal: ' into (iso_timestamp, sender).
    Returns ('', '') if unparseable.
    """
    if not raw_attr:
        return "", ""
    cleaned = _normalize_match_text(raw_attr)
    m = _PRE_PLAIN_RE.search(cleaned)
    if not m:
        return "", ""

    time_str, d1, d2, year_str, sender = m.groups()
    iso_ts = _format_date_time_iso(time_str, int(d1), int(d2), int(year_str))
    return iso_ts, sender.strip()


def _format_date_time_iso(
    time_str: str, part1: int, part2: int, year: int
) -> str:
    """Convert WhatsApp date+time parts (12h Arabic/EN or 24h) into ISO-8601."""
    if year < 100:
        year += 2000
    # WhatsApp uses DD/MM/YYYY in Arabic/Turkish locales; swap if part2 > 12
    day, month = (part1, part2) if part2 <= 12 else (part2, part1)
    if month > 12 or day > 31:
        return ""

    hour_min = _parse_clock_24h(time_str)
    if not hour_min:
        return ""
    hour, minute = hour_min
    try:
        return datetime(year, month, day, hour, minute).isoformat()
    except ValueError:
        return ""


def _parse_clock_24h(time_str: str) -> tuple[int, int] | None:
    """Parse '14:30', '2:05 م', '10:43 ص', '2:05 PM', etc. into (hour, minute)."""
    m = re.search(r"(\d{1,2}):(\d{2})\s*([صم]|AM|PM)?", time_str or "", re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    meridiem = (m.group(3) or "").upper()
    if meridiem in ("م", "PM") and hour < 12:
        hour += 12
    elif meridiem in ("ص", "AM") and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def _extract_single_message(bubble) -> dict[str, str] | None:
    """
    Extract sender, text body, and timestamp from a single message bubble.
    Uses a waterfall of selectors for resilience against DOM changes.
    """
    text_body = ""
    sender = ""
    timestamp = ""
    pre_sender = ""

    # ── Read data-pre-plain-text metadata if available ────────────────
    try:
        pre_els = bubble.find_elements(By.CSS_SELECTOR, "[data-pre-plain-text]")
        for pe in pre_els:
            iso_ts, parsed_sender = _parse_pre_plain_text(
                pe.get_attribute("data-pre-plain-text") or ""
            )
            if iso_ts and not timestamp:
                timestamp = iso_ts
            if parsed_sender and not pre_sender:
                pre_sender = parsed_sender
            if timestamp and pre_sender:
                break
    except Exception:
        pass

    # ── Strategy 1: Non-quoted span.selectable-text inside copyable-text
    try:
        primary_spans = bubble.find_elements(
            By.CSS_SELECTOR,
            "div.copyable-text[data-pre-plain-text] span.selectable-text:not(.quoted-mention)",
        )
        if not primary_spans:
            primary_spans = bubble.find_elements(
                By.CSS_SELECTOR, "span.selectable-text:not(.quoted-mention)"
            )
        for span in primary_spans:
            inner = span.text.strip()
            if inner and not _TIME_ONLY_RE.fullmatch(inner):
                text_body = inner
                break
    except Exception:
        pass

    # ── Strategy 2: Target div.copyable-text ───────────────────────────
    if not text_body:
        try:
            copyable_divs = bubble.find_elements(
                By.CSS_SELECTOR, "div.copyable-text:not(.quoted-mention)"
            )
            for div in copyable_divs:
                inner = div.text.strip()
                if inner and not _TIME_ONLY_RE.fullmatch(inner):
                    text_body = inner
                    break
        except Exception:
            pass

    # ── Strategy 3: data-testid selectors ──────────────────────────────
    if not text_body:
        try:
            text_el = bubble.find_elements(
                By.CSS_SELECTOR,
                '[data-testid="msg-container"] span[dir]:not(.quoted-mention)',
            )
            parts = []
            for el in text_el:
                if el.get_attribute("aria-label"):
                    continue  # skip display-name badge spans
                t = el.text.strip()
                if t and not _TIME_ONLY_RE.fullmatch(t):
                    parts.append(t)
            if parts:
                text_body = "\n".join(parts)
        except Exception:
            pass

    # ── Strategy 4: Fallback to full bubble text with aggressive filter ─
    if not text_body:
        raw = bubble.text.strip()
        if raw:
            text_body = _clean_bubble_text(raw)

    # ── Extract sender ─────────────────────────────────────────────────
    try:
        sender_el = bubble.find_elements(
            By.CSS_SELECTOR, '[data-testid="msg-container"] span[aria-label]'
        )
        if not sender_el:
            sender_el = bubble.find_elements(
                By.CSS_SELECTOR,
                '[data-testid="msg-container"] span[dir="auto"]:first-child',
            )
        if not sender_el:
            sender_el = bubble.find_elements(
                By.CSS_SELECTOR, "span.x3x7a5m, span._ahxt"
            )
        if sender_el:
            candidate = _normalize_match_text(sender_el[0].text)
            if (
                candidate
                and candidate != text_body
                and not _TIME_ONLY_RE.fullmatch(candidate)
                and len(candidate) < 80
            ):
                sender = candidate
    except Exception:
        pass

    if not sender and pre_sender:
        sender = _normalize_match_text(pre_sender)

    # Skip if no text body or if it's only sender/noise (e.g. captionless media)
    if not text_body or len(text_body.strip()) < 3:
        return None
    if sender and _normalize_match_text(text_body) == sender:
        return None

    # Skip system messages ("X added Y", "You were added", etc.)
    if _is_system_message(text_body):
        return None

    # Phone-number noise filter: skip if content looks like
    # phone numbers / contact info / member lists
    if _is_phone_number_noise(text_body):
        return None

    # ── Extract fallback timestamp from msg-meta ───────────────────────
    if not timestamp:
        try:
            time_el = bubble.find_elements(
                By.CSS_SELECTOR, '[data-testid="msg-meta"] span'
            )
            if not time_el:
                time_el = bubble.find_elements(
                    By.CSS_SELECTOR, "span.x1c4vz4f, span._ahzv"
                )
            for te in time_el:
                t = te.text.strip()
                if _TIME_ONLY_RE.fullmatch(t):
                    timestamp = t
                    break
        except Exception:
            pass

    # ── Extract quoted reply text if present ───────────────────────────
    quoted_text = ""
    try:
        quote_els = bubble.find_elements(By.CSS_SELECTOR, "span.quoted-mention")
        if quote_els:
            quoted_text = quote_els[0].text.strip()
    except Exception:
        pass

    return {
        "sender": sender,
        "text": text_body,
        "timestamp": timestamp,
        "quoted_text": quoted_text,
    }


def _clean_bubble_text(raw: str) -> str:
    """
    Clean raw bubble .text fallback: remove timestamps, forwarded labels,
    phone-only lines, and other metadata noise.
    """
    lines = raw.split("\n")
    cleaned: list[str] = []
    forwarded_markers = {"رسالة مُعاد توجيهها", "forwarded", "iletildi"}

    for line in lines:
        line = _normalize_match_text(line)
        if not line:
            continue
        if line.lower() in forwarded_markers:
            continue
        # Skip pure timestamps
        if _TIME_ONLY_RE.fullmatch(line):
            continue
        # Skip lines that are entirely phone numbers
        phone_stripped = re.sub(r"[\+\d\s\-\(\)]+", "", line).strip(" ,.")
        if len(line) > 5 and len(phone_stripped) < 3:
            continue
        cleaned.append(line)

    return "\n".join(cleaned)


def _is_phone_number_noise(text: str) -> bool:
    """
    Return True if the text content is predominantly phone numbers /
    contact identifiers — meaning this bubble is a contact card or
    member list, not a real message.
    """
    if not text:
        return True
    phone_pattern = r"\+?\d[\d\s\-\(\)]{7,}"
    phone_matches = re.findall(phone_pattern, text)
    phone_chars = sum(len(m) for m in phone_matches)
    total_chars = len(text.strip())
    if total_chars == 0:
        return True

    # Rule 1: If more than 3 phone numbers found → definitely a member list
    if len(phone_matches) > 3:
        return True

    # Rule 2: If >40% of content is phone numbers → noise
    if (phone_chars / total_chars) > 0.4:
        return True

    # Rule 3: Comma-separated number pattern (member list signature)
    # e.g. "+90 505..., +90 531..., +90 458..."
    comma_phone_pattern = r"(\+?\d[\d\s\-]{7,},\s*){2,}"
    if re.search(comma_phone_pattern, text):
        return True

    return False


_is_system_message = is_system_message


# ── Normalisation ─────────────────────────────────────────────────────

def _resolve_groups(
    scope: str, group_list: list[str] | None
) -> list[str]:
    """Return the list of group names to scrape."""
    if scope == "list" and group_list:
        return group_list
    # "all" → use the configured group names
    return list(WHATSAPP_GROUP_NAMES)


def _normalise_messages(
    extracted: list[dict[str, str]],
    group_name: str,
) -> list[dict[str, Any]]:
    """
    Convert extracted message dicts into the directive's normalised schema.

    Parameters
    ----------
    extracted : list[dict]
        Each dict has {sender, text, timestamp, quoted_text?} from _extract_single_message().
    group_name : str
        Used for deterministic msg_id generation.
    """
    normalised: list[dict[str, Any]] = []
    seen_entries: list[tuple[str, str]] = []
    now_local = datetime.now(LOCAL_TZ)
    now_iso = now_local.isoformat()

    for msg in extracted:
        body = msg.get("text", "").strip()
        if not body:
            continue

        sender = msg.get("sender", "")
        timestamp = now_iso

        # Parse clock-only timestamp (24h or 12h ص/م/AM/PM) into rough ISO format
        ts_raw = msg.get("timestamp", "")
        if ts_raw and _TIME_ONLY_RE.fullmatch(ts_raw):
            clock = _parse_clock_24h(ts_raw)
            if clock:
                dt_guess = now_local.replace(
                    hour=clock[0], minute=clock[1], second=0, microsecond=0
                )
                # Clock-only time far ahead of now belongs to yesterday
                if dt_guess > now_local + timedelta(minutes=5):
                    dt_guess -= timedelta(days=1)
                timestamp = dt_guess.isoformat()
        elif ts_raw:
            timestamp = ts_raw

        # Deterministic msg_id from content + group for dedup
        hash_input = f"{group_name}:{sender}:{body}"
        msg_id = hashlib.sha256(hash_input.encode("utf-8")).hexdigest()[:16]

        # Match reply quote to an earlier message in the same chat
        reply_to = None
        q_norm = _normalize_match_text(msg.get("quoted_text", ""))
        if q_norm and len(q_norm) >= 3:
            for prev_norm, prev_id in reversed(seen_entries):
                if q_norm == prev_norm or (
                    len(q_norm) >= 8 and (q_norm in prev_norm or prev_norm.startswith(q_norm[:40]))
                ):
                    reply_to = prev_id
                    break

        seen_entries.append((_normalize_match_text(body), msg_id))
        normalised.append({
            "msg_id": msg_id,
            "timestamp": timestamp,
            "sender": sender,
            "text": body,
            "reply_to": reply_to,
            "attachments": [],
        })

    return normalised
