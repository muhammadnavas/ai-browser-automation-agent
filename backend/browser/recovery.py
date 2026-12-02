"""
browser/recovery.py
-------------------
Automatic retry and error recovery system with exponential backoff and
action-level fallback strategies for the AI Browser Automation Agent.

Provides:
- RetryPolicy: Configurable exponential backoff with jitter.
- Action-level fallback strategies for CLICK, FILL, NAVIGATE, SELECT, SCROLL, etc.
- execute_with_retry_and_fallback: Unified runner for resilient action execution
  across both Playwright and Chrome Extension layers.
"""

import asyncio
import logging
import random
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from models.schemas import BrowserAction, ActionType, TaskStatus
from browser.form_discovery import FormField

logger = logging.getLogger("browser.recovery")


@dataclass
class RetryPolicy:
    """Configurable exponential backoff policy with jitter."""
    max_retries: int = 3
    base_delay: float = 1.0     # Base delay in seconds (1.0s)
    max_delay: float = 8.0      # Maximum delay in seconds
    backoff_factor: float = 2.0 # Multiplier (1s -> 2s -> 4s)
    jitter: bool = True         # Add randomized jitter to avoid thundering herd

    def get_delay(self, attempt: int) -> float:
        """
        Calculate backoff delay for the given retry attempt (1-indexed).
        attempt 1 -> ~1.0s, attempt 2 -> ~2.0s, attempt 3 -> ~4.0s
        """
        raw_delay = min(self.max_delay, self.base_delay * (self.backoff_factor ** (attempt - 1)))
        if self.jitter:
            jitter_offset = random.uniform(0.05, 0.3)
            raw_delay += jitter_offset
        return round(raw_delay, 2)


# ---------------------------------------------------------------------------
# Fallback Strategies for Playwright Page Actions
# ---------------------------------------------------------------------------

async def _fallback_click(
    page: Any,
    action: BrowserAction,
    strategy_step: int,
    form_fields: Optional[List[FormField]] = None,
) -> Tuple[bool, str]:
    """
    Step-level fallback strategies for click actions:
      Step 1: Force click with scroll into view.
      Step 2: Text / ARIA / Role matching locator fallback.
      Step 3: JavaScript direct evaluation (el.click() / synthetic dispatch).
      Step 4: Viewport coordinate center click via page.mouse.click.
    """
    sel = action.selector
    text = action.text or ""

    # Strategy 1: Scroll into view + force click
    if strategy_step == 1:
        if sel:
            try:
                loc = page.locator(sel).first
                await loc.scroll_into_view_if_needed(timeout=2500)
                await loc.click(force=True, timeout=2500)
                return True, f"Click succeeded via force click on '{sel}'"
            except Exception as e:
                logger.debug(f"Fallback click strategy 1 failed: {e}")

    # Strategy 2: Text / Role / ARIA match
    if strategy_step == 2:
        candidates = []
        if text:
            candidates.append(page.get_by_role("button", name=text).first)
            candidates.append(page.get_by_text(text).first)
            candidates.append(page.locator(f"button:has-text('{text}')").first)
            candidates.append(page.locator(f"a:has-text('{text}')").first)
        if form_fields:
            for f in form_fields:
                if f.label and text and text.lower() in f.label.lower():
                    candidates.append(page.get_by_label(f.label).first)
                if f.selector:
                    candidates.append(page.locator(f.selector).first)

        for candidate in candidates:
            try:
                if await candidate.count() > 0 and await candidate.is_visible():
                    await candidate.scroll_into_view_if_needed(timeout=2000)
                    await candidate.click(timeout=2500)
                    return True, f"Click succeeded via semantic text/role locator matching '{text}'"
            except Exception:
                continue

    # Strategy 3: JavaScript direct click (bypasses pointer-events / overlay issues)
    if strategy_step == 3:
        if sel:
            try:
                js_script = """(selector) => {
                    const el = document.querySelector(selector);
                    if (!el) return false;
                    el.scrollIntoView({behavior: 'instant', block: 'center'});
                    // HTMLElement.click() already dispatches the click event.
                    // Dispatching another synthetic event here would activate the
                    // control twice (dangerous for submit/delete/purchase buttons).
                    el.click();
                    return true;
                }"""
                clicked = await page.evaluate(js_script, sel)
                if clicked:
                    return True, f"Click succeeded via JavaScript el.click() on '{sel}'"
            except Exception as e:
                logger.debug(f"Fallback click strategy 3 failed: {e}")

        if text:
            try:
                js_text_script = """(targetText) => {
                    const elements = Array.from(document.querySelectorAll('button, a, input[type="submit"], input[type="button"], [role="button"]'));
                    const match = elements.find(el => (el.innerText || el.textContent || '').trim().toLowerCase().includes(targetText.toLowerCase()));
                    if (match) {
                        match.scrollIntoView({behavior: 'instant', block: 'center'});
                        match.click();
                        return true;
                    }
                    return false;
                }"""
                clicked = await page.evaluate(js_text_script, text)
                if clicked:
                    return True, f"Click succeeded via JavaScript text match on '{text}'"
            except Exception as e:
                logger.debug(f"Fallback click strategy 3 text failed: {e}")

    # Strategy 4: Viewport coordinate center click
    if strategy_step == 4:
        if sel:
            try:
                loc = page.locator(sel).first
                box = await loc.bounding_box()
                if box:
                    cx = box["x"] + box["width"] / 2
                    cy = box["y"] + box["height"] / 2
                    await page.mouse.click(cx, cy)
                    return True, f"Click succeeded via coordinate click at ({cx:.1f}, {cy:.1f})"
            except Exception as e:
                logger.debug(f"Fallback click strategy 4 failed: {e}")

    return False, "All click fallback strategies exhausted"


async def _fallback_fill(
    page: Any,
    action: BrowserAction,
    strategy_step: int,
    form_fields: Optional[List[FormField]] = None,
) -> Tuple[bool, str]:
    """
    Step-level fallback strategies for fill / type actions:
      Step 1: Focus + Select-All + Backspace + keyboard character typing.
      Step 2: JavaScript native value setter with Input and Change event dispatch.
      Step 3: Attribute fallback matching (by placeholder, name, label).
    """
    sel = action.selector
    val = action.value or action.text or ""

    # Strategy 1: Focus + Keyboard typing
    if strategy_step == 1:
        if sel:
            try:
                loc = page.locator(sel).first
                await loc.scroll_into_view_if_needed(timeout=2000)
                await loc.click(timeout=2000)
                await page.keyboard.press("Control+A")
                await page.keyboard.press("Backspace")
                await page.keyboard.type(val, delay=25)
                if action.press_enter:
                    await page.keyboard.press("Enter")
                return True, f"Fill succeeded via focus + keyboard typing on '{sel}'"
            except Exception as e:
                logger.debug(f"Fallback fill strategy 1 failed: {e}")

    # Strategy 2: JavaScript DOM value assignment with event dispatch (React/Vue compatible)
    if strategy_step == 2:
        if sel:
            try:
                js_fill = """({selector, value}) => {
                    const el = document.querySelector(selector);
                    if (!el) return false;
                    el.focus();
                    const nativeInputValueSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set
                        || Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set;
                    if (nativeInputValueSetter) {
                        nativeInputValueSetter.call(el, value);
                    } else {
                        el.value = value;
                    }
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                    return true;
                }"""
                filled = await page.evaluate(js_fill, {"selector": sel, "value": val})
                if filled:
                    if action.press_enter:
                        await page.keyboard.press("Enter")
                    return True, f"Fill succeeded via JavaScript DOM assignment on '{sel}'"
            except Exception as e:
                logger.debug(f"Fallback fill strategy 2 failed: {e}")

    # Strategy 3: Alternative attribute match
    if strategy_step == 3 and form_fields:
        for f in form_fields:
            if f.selector == sel or (f.label and action.text and action.text in f.label):
                candidates = []
                if f.field_id:
                    candidates.append(page.locator(f"#{f.field_id}").first)
                if f.name:
                    candidates.append(page.locator(f"[name='{f.name}']").first)
                if f.placeholder:
                    candidates.append(page.get_by_placeholder(f.placeholder).first)
                for cand in candidates:
                    try:
                        if await cand.count() > 0:
                            await cand.fill(val, timeout=2000)
                            return True, f"Fill succeeded via attribute fallback locator for '{f.name or f.field_id}'"
                    except Exception:
                        continue

    return False, "All fill fallback strategies exhausted"


async def _fallback_navigate(
    controller: Any,
    action: BrowserAction,
    strategy_step: int,
) -> Tuple[bool, str]:
    """
    Step-level fallback strategies for navigation actions:
      Step 1: Relaxed wait_until ("commit" instead of "domcontentloaded" or "networkidle").
      Step 2: URL repair (ensure https:// protocol, strip trailing punctuation/spaces).
    """
    url = action.url or action.text or ""
    url = url.strip()

    # Strategy 1: URL scheme repair
    if strategy_step == 1:
        repaired_url = url
        if not repaired_url.startswith(("http://", "https://", "about:")):
            repaired_url = f"https://{repaired_url}"
        try:
            nav_res = await controller.navigate(repaired_url)
            return True, f"Navigation succeeded via URL protocol repair -> {nav_res}"
        except Exception as e:
            logger.debug(f"Fallback navigate strategy 1 failed: {e}")

    # Strategy 2: Relaxed wait using direct Playwright page if available
    if strategy_step == 2:
        page = getattr(controller, "current_page", None)
        if page:
            target = url if url.startswith(("http://", "https://")) else f"https://{url}"
            try:
                await page.goto(target, wait_until="commit", timeout=25000)
                await asyncio.sleep(1.0)
                return True, f"Navigation succeeded via relaxed wait_until='commit' -> {target}"
            except Exception as e:
                logger.debug(f"Fallback navigate strategy 2 failed: {e}")

    return False, "All navigation fallback strategies exhausted"


async def _fallback_select(
    page: Any,
    action: BrowserAction,
    strategy_step: int,
) -> Tuple[bool, str]:
    """
    Step-level fallback strategies for dropdown select actions:
      Step 1: Click dropdown container to open, then click option item by text.
      Step 2: JavaScript option value setter.
    """
    sel = action.selector
    val = action.value or action.text or action.select_label or ""

    # Strategy 1: Custom select container click + option text click
    if strategy_step == 1 and sel:
        try:
            loc = page.locator(sel).first
            await loc.click(timeout=2000)
            await asyncio.sleep(0.4)
            opt_loc = page.locator(f"[role='option']:has-text('{val}')").first
            if await opt_loc.count() == 0:
                opt_loc = page.locator(f"li:has-text('{val}')").first
            if await opt_loc.count() == 0:
                opt_loc = page.get_by_text(val).first
            await opt_loc.click(timeout=2000)
            return True, f"Select succeeded via custom dropdown menu click on option '{val}'"
        except Exception as e:
            logger.debug(f"Fallback select strategy 1 failed: {e}")

    # Strategy 2: JavaScript select option value assignment
    if strategy_step == 2 and sel:
        try:
            js_select = """({selector, value}) => {
                const el = document.querySelector(selector);
                if (!el || el.tagName.toLowerCase() !== 'select') return false;
                for (let i = 0; i < el.options.length; i++) {
                    if (el.options[i].value === value || el.options[i].text.toLowerCase().includes(value.toLowerCase())) {
                        el.selectedIndex = i;
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        return true;
                    }
                }
                return false;
            }"""
            selected = await page.evaluate(js_select, {"selector": sel, "value": val})
            if selected:
                return True, f"Select succeeded via JavaScript option selection on '{sel}'"
        except Exception as e:
            logger.debug(f"Fallback select strategy 2 failed: {e}")

    return False, "All select fallback strategies exhausted"


# ---------------------------------------------------------------------------
# Error classification and bounded recovery policy
# ---------------------------------------------------------------------------

def classify_browser_error(error: Any) -> str:
    """Map browser failures to stable diagnostic categories.

    Match specific locator/connection conditions before generic timeout or
    navigation tokens so recovery policy receives the most useful category.
    """
    message = str(error or "").lower()
    if any(token in message for token in (
        "has been closed", "was closed", "no chrome tab registered",
        "chrome tab for task", "tab was closed",
    )):
        return "tab_closed"
    if any(token in message for token in (
        "extension disconnected", "websocket", "connection closed",
        "connection reset", "failed to fetch", "failed to connect",
    )):
        return "extension_connection"
    if any(token in message for token in (
        "permission", "forbidden", "unauthorized", "captcha",
        "payment approval", "approval required", "access denied",
        "http 401", "http 403",
    )):
        return "approval_or_permission"
    if "timed out waiting for selector" in message or (
        "waiting for selector" in message and any(token in message for token in ("timeout", "timed out", "deadline exceeded"))
    ):
        return "timeout"
    if any(token in message for token in (
        "strict mode violation", "no element", "no elements", "detached",
        "stale element", "stale locator", "waiting for locator",
        "waiting for selector", "locator not found", "selector not found",
        "target element not found", "element not found",
        "no longer present", "target control is no longer present",
        "has no attribute",
    )):
        return "locator_or_stale_state"
    if any(token in message for token in (
        "timeout", "timed out", "deadline exceeded", "waiting for",
        "did not become ready", "not become ready",
    )):
        return "timeout"
    if any(token in message for token in (
        "navigation", "net::err", "chrome-error", "target closed",
        "page closed", "dns_probe", "name_not_resolved",
        "back/forward cache", "message channel is closed",
        "message channel closed", "extension port is moved",
    )):
        return "navigation_or_page_state"
    return "unknown"


def should_retry_browser_error(error: Any) -> bool:
    """Return whether another bounded recovery attempt is useful and safe."""
    return classify_browser_error(error) in {
        "locator_or_stale_state",
        "timeout",
        "navigation_or_page_state",
    }


# Actions whose repeated execution can create duplicate or irreversible side effects.
# These are not retried automatically when the result is ambiguous.
_NON_IDEMPOTENT_ACTIONS = {
    ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK,
    ActionType.UPLOAD, ActionType.UPLOAD_FILE, ActionType.DOWNLOAD_FILE,
    ActionType.CLOSE_TAB, ActionType.NEW_TAB, ActionType.PRESS,
    ActionType.PRESS_KEY, ActionType.DRAG_DROP,
}


def _requires_manual_recovery(action: BrowserAction) -> bool:
    if action.action in _NON_IDEMPOTENT_ACTIONS:
        return True
    text = " ".join(str(part or "") for part in (action.text, action.selector, action.reasoning)).lower()
    return action.action == ActionType.NAVIGATE and any(
        word in text for word in ("submit", "send", "delete", "pay", "purchase", "apply", "confirm")
    )


def _form_field_value(field: Any, key: str, default: Any = None) -> Any:
    """Read a discovered field from either a Pydantic model/dataclass or a dict."""
    if isinstance(field, dict):
        return field.get(key, default)
    return getattr(field, key, default)


async def _verify_recovered_action(
    page: Any,
    action: BrowserAction,
    controller: Any,
    form_fields: Optional[List[Any]] = None,
) -> Tuple[bool, str]:
    """Verify an action using stable field metadata when a SPA rerenders its DOM."""
    if page is None:
        return True, "Primary/extension executor reported success"

    try:
        if action.action in (ActionType.FILL, ActionType.TYPE_TEXT, ActionType.FILL_FIELD):
            expected = action.value if action.value is not None else (action.text or "")
            candidates = []
            if action.selector:
                candidates.append(("selector", action.selector))

            # A dynamic form (notably Google Forms) may replace the original input
            # after typing, invalidating nth-of-type selectors. Rebuild locators
            # from the field metadata captured during the last DOM inspection.
            for field in form_fields or []:
                if action.selector and _form_field_value(field, "selector") != action.selector:
                    continue
                for key in ("field_id", "id"):
                    value = _form_field_value(field, key)
                    if value:
                        candidates.append(("id", f"#{value}"))
                name = _form_field_value(field, "name")
                if name:
                    candidates.append(("name", f'[name="{str(name).replace(chr(34), chr(92)+chr(34))}"]'))
                for key in ("label", "aria_label", "placeholder"):
                    value = str(_form_field_value(field, key) or "").strip()
                    if value:
                        candidates.append((key, value))

            seen = set()
            for kind, value in candidates:
                if (kind, value) in seen:
                    continue
                seen.add((kind, value))
                try:
                    if kind == "label":
                        locator = page.get_by_label(value, exact=False).first
                    elif kind == "aria_label":
                        locator = page.locator(f'[aria-label="{value.replace(chr(34), chr(92)+chr(34))}"]').first
                    elif kind == "placeholder":
                        locator = page.get_by_placeholder(value, exact=False).first
                    else:
                        locator = page.locator(value).first
                    if await locator.count() == 0 or not await locator.is_visible():
                        continue
                    actual = await locator.input_value(timeout=2000)
                    if actual == expected:
                        return True, f"Verified persisted input value via {kind} locator"
                except Exception:
                    continue

            return False, (
                "Fill value could not be independently verified; the original selector "
                "may have been invalidated by a form rerender."
            )

        if action.action in (ActionType.SELECT, ActionType.SELECT_OPTION):
            selector = action.selector
            expected = action.value or action.text or action.select_label or ""
            if not selector:
                return False, "Select action has no selector to verify"
            locator = page.locator(selector).first
            if await locator.count() == 0 or not await locator.is_visible():
                return False, "Select target is missing or not visible after the action"
            tag = (await locator.evaluate("(el) => el.tagName.toLowerCase()")).lower()
            if tag == "select":
                actual = await locator.input_value(timeout=2000)
                option_text = await locator.locator("option:checked").inner_text()
                if actual != expected and expected.lower() not in (option_text or "").lower():
                    return False, "Select postcondition failed: selected option did not match"
            else:
                actual = await locator.get_attribute("aria-valuetext") or await locator.inner_text()
                if expected.lower() not in (actual or "").lower():
                    return False, "Custom select postcondition failed: selected value was not reflected"
            return True, "Verified selected option"

        if action.action == ActionType.NAVIGATE:
            current = str(getattr(page, "url", "") or "")
            try:
                state = await page.evaluate("""() => ({
                    ready: document.readyState,
                    title: document.title || "",
                    body: !!document.body,
                    text: (document.body?.innerText || "").slice(0, 500)
                })""")
            except Exception as exc:
                return False, f"Navigation page could not be inspected: {exc}"
            if (not current or current == "about:blank" or current.startswith("chrome-error://")
                    or not state.get("body") or state.get("ready") == "uninitialized"):
                return False, f"Navigation did not reach a usable page ({current or 'unknown URL'})"
            return True, f"Verified usable navigation destination at {current}"

        if action.action in (ActionType.CLICK, ActionType.DOUBLE_CLICK):
            await page.evaluate("() => document.readyState")
            return True, "Verified page remained responsive after click fallback"
        return True, "Fallback executor reported success"
    except Exception as exc:
        return False, f"Postcondition verification failed: {classify_browser_error(exc)}: {exc}"

async def _check_action_already_satisfied(
    controller: Any,
    action: BrowserAction,
    form_fields: Optional[List[Any]] = None,
) -> Tuple[bool, str]:
    """Query-before-retry: check if the action's intended effect already occurred on the page."""
    if not controller or not hasattr(controller, "parse_interactive_elements"):
        return False, "Controller cannot inspect live page state"
    try:
        page_info = await controller.parse_interactive_elements()
        if not isinstance(page_info, dict) or page_info.get("inspection_error"):
            return False, "Page inspection not available"

        action_type = action.action
        if action_type in (ActionType.FILL, ActionType.TYPE_TEXT, ActionType.FILL_FIELD):
            expected = str(action.value if action.value is not None else action.text or "").strip()
            fields = page_info.get("form_fields") or []
            target_selector = str(action.selector or "")
            target_id = action.element_id
            for f in fields:
                get = f.get if isinstance(f, dict) else lambda key, default=None: getattr(f, key, default)
                if (target_selector and get("selector") == target_selector) or (target_id is not None and str(get("field_id") or get("index") or "") == str(target_id)):
                    cur_val = str(get("current_value", "") or "").strip()
                    if cur_val == expected or (expected and expected in cur_val):
                        return True, f"Field already contains expected value: '{expected}'"
            for el in page_info.get("elements") or []:
                if isinstance(el, dict) and ((target_selector and el.get("selector") == target_selector) or (target_id is not None and el.get("index") == target_id)):
                    el_val = str(el.get("value") or "").strip()
                    if el_val == expected or (expected and expected in el_val):
                        return True, f"Element already populated with value: '{expected}'"

        elif action_type in (ActionType.SELECT, ActionType.SELECT_OPTION):
            expected = str(action.select_label or action.value or action.text or "").strip().lower()
            fields = page_info.get("form_fields") or []
            for f in fields:
                get = f.get if isinstance(f, dict) else lambda key, default=None: getattr(f, key, default)
                cur_val = str(get("current_value", "") or "").strip().lower()
                if cur_val and (cur_val == expected or expected in cur_val or cur_val in expected):
                    return True, f"Option already selected: '{expected}'"

        elif action_type in (ActionType.CHECK, ActionType.CHECK_BOX, ActionType.UNCHECK):
            target_selector = str(action.selector or "")
            target_id = action.element_id
            expected_checked = action.checked if action.checked is not None else (action_type != ActionType.UNCHECK)
            for el in page_info.get("elements") or []:
                if isinstance(el, dict) and ((target_selector and el.get("selector") == target_selector) or (target_id is not None and el.get("index") == target_id)):
                    if bool(el.get("checked")) == bool(expected_checked):
                        return True, f"Checkbox already in desired state (checked={expected_checked})"

        elif action_type == ActionType.NAVIGATE:
            target_url = str(action.url or action.text or "").strip()
            current_url = str(page_info.get("url") or getattr(controller, "current_url", "") or "").strip()
            if target_url and current_url and (target_url in current_url or current_url in target_url):
                return True, f"Already at destination URL: {current_url}"

        elif action_type in (ActionType.CLICK, ActionType.DOUBLE_CLICK):
            # Check if this click was a file upload action that already completed
            is_upload_action = bool(
                getattr(action, "file_name", None)
                or getattr(action, "upload_paths", None)
                or any(k in str(action.text or "").lower() for k in ["file upload", "upload file", "attach file"])
                or any(k in str(action.reasoning or "").lower() for k in ["file upload", "upload file", "attach file"])
            )
            if is_upload_action:
                visible_text_lower = str(page_info.get("page_text") or "").lower()
                target_fname = str(getattr(action, "file_name", "") or "").lower()
                target_base = target_fname.rsplit(".", 1)[0] if "." in target_fname else target_fname
                target_prefix = target_base[:8] if len(target_base) >= 8 else target_base

                upload_done = any(kw in visible_text_lower for kw in (
                    "upload complete", "uploads complete", "uploaded successfully",
                    "1 upload complete", "file uploaded", "upload finished"
                ))
                file_found = False
                if target_base and (target_base in visible_text_lower or (target_prefix and target_prefix in visible_text_lower)):
                    file_found = True
                else:
                    for el in page_info.get("elements") or []:
                        if isinstance(el, dict):
                            el_txt = f"{el.get('text', '')} {el.get('aria_label', '')} {el.get('title', '')}".lower()
                            if (target_base and target_base in el_txt) or (target_prefix and target_prefix in el_txt):
                                file_found = True
                                break
                            if any(kw in el_txt for kw in ("upload complete", "uploads complete", "uploaded successfully", "1 upload complete")):
                                upload_done = True
                                break

                if upload_done or file_found:
                    return True, f"File upload verified on page (upload_done={upload_done}, file_found={file_found})"

            target_selector = str(action.selector or "")
            target_id = action.element_id
            target_label = str(action.text or "").strip().lower()
            matching = [
                el for el in (page_info.get("elements") or [])
                if isinstance(el, dict) and (
                    (target_id is not None and el.get("index") == target_id)
                    or (target_selector and el.get("selector") == target_selector)
                    or (target_label and target_label in str(el.get("text") or el.get("aria_label") or "").lower())
                )
            ]
            if matching:
                target_el = matching[0]
                if target_el.get("aria_expanded") in (True, "true") or target_el.get("aria_selected") in (True, "true"):
                    return True, "Click state already satisfied (aria-expanded/selected is true)"

        elif action_type in (ActionType.UPLOAD, ActionType.UPLOAD_FILE):
            visible_text_lower = str(page_info.get("page_text") or "").lower()
            target_fname = str(getattr(action, "file_name", "") or "").lower()
            target_base = target_fname.rsplit(".", 1)[0] if "." in target_fname else target_fname
            target_prefix = target_base[:8] if len(target_base) >= 8 else target_base

            upload_done = any(kw in visible_text_lower for kw in (
                "upload complete", "uploads complete", "uploaded successfully",
                "1 upload complete", "file uploaded", "upload finished"
            ))
            file_found = False
            if target_base and (target_base in visible_text_lower or (target_prefix and target_prefix in visible_text_lower)):
                file_found = True
            else:
                for el in page_info.get("elements") or []:
                    if isinstance(el, dict):
                        el_txt = f"{el.get('text', '')} {el.get('aria_label', '')} {el.get('title', '')}".lower()
                        if (target_base and target_base in el_txt) or (target_prefix and target_prefix in el_txt):
                            file_found = True
                            break
                        if any(kw in el_txt for kw in ("upload complete", "uploads complete", "uploaded successfully", "1 upload complete")):
                            upload_done = True
                            break

            if upload_done or file_found:
                return True, f"File upload verified on page (upload_done={upload_done}, file_found={file_found})"
    except Exception as exc:
        logger.debug("Query-before-retry inspection error: %s", exc)

    return False, "Action outcome not yet verified on page"


# ---------------------------------------------------------------------------
# High-Level Resilient Action Execution Runner
# ---------------------------------------------------------------------------

async def execute_with_retry_and_fallback(
    execute_primary_fn,
    action: BrowserAction,
    controller: Any,
    task: Any = None,
    task_id: str = "",
    retry_policy: Optional[RetryPolicy] = None,
) -> Tuple[str, Any, bool, List[str]]:
    """
    Executes an action with automatic retries, exponential backoff, and
    step-level fallback strategies.

    Returns:
        (exec_description: str, extracted_item: Any, success: bool, recovery_log: List[str])
    """
    policy = retry_policy or RetryPolicy()
    recovery_log: List[str] = []
    page = getattr(controller, "current_page", None)
    form_fields = getattr(task, "_current_form_fields", None)

    last_error = "No recovery attempt was made"
    error_category = "unknown"
    for attempt in range(1, policy.max_retries + 1):
        if attempt > 1:
            satisfied, note = await _check_action_already_satisfied(controller, action, form_fields)
            if satisfied:
                recovery_log.append(f"Attempt {attempt}: Query-before-retry confirmed effect already occurred ({note}).")
                return f"{action.action.value.upper()}: {note}", None, True, recovery_log

        # Never blindly repeat an action that might already have caused a side effect.
        # Only the first primary attempt is allowed for such actions; ambiguous outcomes
        # are surfaced to the planner/user instead of risking duplicate submissions.
        if attempt > 1 and _requires_manual_recovery(action):
            # A click can safely try a different locator only when the primary
            # failure explicitly indicates the target was not found/stale before
            # interaction. Any other click outcome is ambiguous and must stop.
            safe_locator_recovery = (
                action.action in (ActionType.CLICK, ActionType.DOUBLE_CLICK)
                and attempt == 2
                and classify_browser_error(last_error) == "locator_or_stale_state"
                and (page is not None or getattr(controller, "is_running", False) or hasattr(controller, "execute_action"))
            )
            # Gmail Compose window opening is a timeout-style failure safe to retry:
            # the button was found but the compose window did not appear, so there is
            # no duplicate send/submit risk.
            safe_compose_timeout = (
                action.action in (ActionType.CLICK, ActionType.DOUBLE_CLICK)
                and attempt == 2
                and classify_browser_error(last_error) == "timeout"
                and b"compose" in last_error.lower().encode()
            )
            # If an upload action's target was not yet present or timed out, retrying is safe
            is_upload_action = bool(
                getattr(action, "file_name", None)
                or getattr(action, "upload_paths", None)
                or getattr(action, "file_base64", None)
                or action.action in (ActionType.UPLOAD, ActionType.UPLOAD_FILE)
            )
            safe_upload_retry = (
                is_upload_action
                and attempt == 2
                and classify_browser_error(last_error) in ("locator_or_stale_state", "timeout")
            )
            if not (safe_locator_recovery or safe_compose_timeout or safe_upload_retry):
                recovery_log.append(
                    f"Recovery paused: {action.action.value} may have side effects; "
                    "automatic retry skipped to avoid duplicate execution."
                )
                break

        # Fast exit if task was cancelled or controller was stopped
        is_cancelled = (
            getattr(task, "status", None) == TaskStatus.CANCELLED
            or getattr(controller, "is_running", True) is False
        )
        if is_cancelled:
            logger.info(f"Task {task_id} cancellation detected inside recovery loop (attempt {attempt}). Aborting.")
            return "Task execution was cancelled by user.", None, False, ["Task cancelled by user."]

        try:
            if attempt == 1:
                # ── Primary execution attempt ──────────────────────────
                desc, extracted_item, success = await execute_primary_fn()
                if success and action.action in (
                    ActionType.FILL, ActionType.TYPE_TEXT, ActionType.FILL_FIELD,
                    ActionType.SELECT, ActionType.SELECT_OPTION, ActionType.NAVIGATE,
                ):
                    # Re-read the controller's active page after the action; navigation
                    # may have replaced the page object captured before execution.
                    page = getattr(controller, "current_page", None) or page
                    verified, verification_note = await _verify_recovered_action(page, action, controller, form_fields)
                    if verified:
                        recovery_log.append(f"Postcondition: {verification_note}")
                        return desc, extracted_item, True, recovery_log
                    success = False
                    desc = f"{desc}; independent verification failed: {verification_note}"
                elif success:
                    return desc, extracted_item, True, recovery_log
                last_error = desc
                error_category = classify_browser_error(last_error)
            else:
                # ── Fallback execution attempt (Strategy step = attempt - 1) ──
                strategy_step = attempt - 1
                fallback_success = False
                fallback_desc = ""

                if action.action in (ActionType.CLICK, ActionType.DOUBLE_CLICK) and page:
                    fallback_success, fallback_desc = await _fallback_click(
                        page, action, strategy_step, form_fields
                    )
                elif action.action in (ActionType.FILL, ActionType.TYPE_TEXT, ActionType.FILL_FIELD) and page:
                    fallback_success, fallback_desc = await _fallback_fill(
                        page, action, strategy_step, form_fields
                    )
                elif action.action == ActionType.NAVIGATE:
                    fallback_success, fallback_desc = await _fallback_navigate(
                        controller, action, strategy_step
                    )
                elif action.action in (ActionType.SELECT, ActionType.SELECT_OPTION) and page:
                    fallback_success, fallback_desc = await _fallback_select(
                        page, action, strategy_step
                    )
                elif action.action == ActionType.SCROLL and page:
                    direction = action.scroll_direction or "down"
                    amount = action.scroll_amount or 500
                    try:
                        numeric_amount = int(amount)
                    except (ValueError, TypeError):
                        numeric_amount = 500
                    delta = numeric_amount if str(direction).lower() == "down" else -numeric_amount
                    try:
                        await page.evaluate("(d) => window.scrollBy(0, d)", delta)
                        fallback_success = True
                        fallback_desc = f"Scroll recovered via window.scrollBy({delta})"
                    except Exception as e:
                        fallback_desc = str(e)
                else:
                    # Chrome Extension or unhandled fallback action: re-invoke primary fn
                    if _requires_manual_recovery(action):
                        recovery_log.append(
                            f"Attempt {attempt}: Non-idempotent action {action.action.value} skipped to avoid duplicate execution."
                        )
                        break
                    desc, extracted_item, success = await execute_primary_fn()
                    if success:
                        recovery_log.append(f"Attempt {attempt}: Primary retry succeeded ({desc})")
                        return desc, extracted_item, True, recovery_log
                    last_error = desc

                if fallback_success:
                    verified, verification_note = await _verify_recovered_action(page, action, controller, form_fields)
                    if verified:
                        note = f"Attempt {attempt} RECOVERED via fallback: {fallback_desc}; {verification_note}"
                        logger.info("Task %s: %s", task_id, note)
                        recovery_log.append(note)
                        return f"{action.action.value.upper()}: {fallback_desc}", None, True, recovery_log
                    fallback_desc = f"{fallback_desc}; verification failed: {verification_note}"
                    fallback_success = False

                if not fallback_success:
                    last_error = fallback_desc
                    error_category = classify_browser_error(last_error)

        except Exception as exc:
            last_error = str(exc)
            error_category = classify_browser_error(last_error)
            logger.warning(
                "Task %s recovery attempt %s failed [category=%s]: %s",
                task_id, attempt, error_category, last_error,
            )

        # Check cancellation before sleeping
        if (
            getattr(task, "status", None) == TaskStatus.CANCELLED
            or getattr(controller, "is_running", True) is False
        ):
            logger.info(f"Task {task_id} cancelled after attempt {attempt}. Aborting.")
            return "Task execution was cancelled by user.", None, False, ["Task cancelled by user."]

        # Do not spend retries on failures that require user intervention or
        # a restored extension connection. Unknown failures are surfaced rather
        # than repeatedly issuing commands without a diagnosed recovery path.
        if not should_retry_browser_error(last_error):
            recovery_log.append(
                f"Recovery stopped: failure category '{error_category}' is not automatically retryable."
            )
            break

        # If not successful and retries remain, back off exponentially
        if attempt < policy.max_retries:
            delay = policy.get_delay(attempt)
            note = f"Attempt {attempt} failed ({last_error}). Retrying in {delay}s with exponential backoff..."
            logger.info(f"Task {task_id}: {note}")
            recovery_log.append(note)

            # Interruptible backoff sleep (0.1s increments)
            elapsed = 0.0
            while elapsed < delay:
                if (
                    getattr(task, "status", None) == TaskStatus.CANCELLED
                    or getattr(controller, "is_running", True) is False
                ):
                    logger.info(f"Task {task_id} cancelled during backoff sleep. Aborting immediately.")
                    return "Task execution was cancelled by user.", None, False, ["Task cancelled during backoff."]
                step = min(0.1, delay - elapsed)
                await asyncio.sleep(step)
                elapsed += step

            # Settle page if Playwright is available
            if page and getattr(controller, "is_running", True):
                try:
                    from browser.waiter import settle_page
                    await settle_page(page, timeout=int(delay * 1000))
                except Exception:
                    pass

    failure_msg = (
        f"{action.action.value.upper()} failed [{error_category}]: {last_error}. "
        "Recovery exhausted; inspect the page or request user intervention before retrying."
    )
    return failure_msg, None, False, recovery_log
