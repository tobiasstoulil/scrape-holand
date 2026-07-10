"""
Xior Student Housing availability monitor — UI-driven version.

Instead of hand-building the admin-ajax.php POST (which requires a fresh,
one-time Cloudflare Turnstile token we can't fabricate), this script drives
the actual booking widget like a real user would, once per configured SITE:

    1. Click "Start your reservation" -> opens booking modal
    2. Wait for the Cloudflare Turnstile checkbox to verify inside the modal
    3. Select one of that site's configured room type cards (rotating through
       just the ones you care about, not every card on the page)
    4. Click "Next" -> this triggers the admin-ajax.php call we care about
    5. Intercept that response, check data.total, notify Discord if > 0
    6. Dismiss the "no rooms" banner (modal stays open), repeat for the next
       room type / site

IMPORTANT: Turnstile is designed to detect headless/bot browsers, and scripted
clicks on the checkbox itself appear to get the browser flagged and killed.
So this script never clicks the checkbox — it uses a persistent browser
profile (USER_DATA_DIR) and just waits/polls for verification:
  - If a prior session's cf_clearance cookie is still valid, it passes
    silently with no action from you.
  - Otherwise, click the checkbox yourself in the visible browser window
    (HEADLESS = False) when you see the "waiting for you to click" log line.
    Once solved, later cycles/runs should keep reusing that trust.

This needs a machine with a display (or a virtual display like Xvfb on a
server) since HEADLESS must stay False.
"""

import asyncio
import json
import os
import sys
from datetime import datetime, timezone

from playwright.async_api import async_playwright, TimeoutError as PWTimeoutError

# ─────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────

# Each site gets its own browser tab and only checks the listed room_type
# values (the <input name="room_type" value="..."> on each room card) —
# rotating through just those, not every card on the page.
SITES = [
    {
        "name": "Karspeldreef",
        "url": "https://www.xiorstudenthousing.eu/netherlands/amsterdam/karspeldreef-student-accommodation/",
        "room_type_values": ["comfy"],
    },
    {
        "name": "Naritaweg",
        "url": "https://www.xiorstudenthousing.eu/netherlands/amsterdam/naritaweg-student-accommodation/",
        "room_type_values": ["comfy-furnished", "deluxe-furnished"],
    },
]

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

POLL_INTERVAL_SECONDS = 30  # 30 seconds, between full sweeps of all sites
HEADLESS = False  # keep False — Turnstile is likely to fail in headless mode

# Persistent browser profile directory. Using launch_persistent_context (instead
# of a throwaway context) means cookies — including Cloudflare's cf_clearance —
# survive across script restarts, so a Turnstile you solve by hand once can keep
# getting silently honored on later cycles/runs instead of prompting again.
USER_DATA_DIR = "browser_profile"

# How long to wait for a human to click the Turnstile checkbox in the visible
# browser window. We deliberately do NOT have Playwright click it itself —
# scripted clicks appear to get the browser flagged and killed by Cloudflare.
TURNSTILE_MANUAL_SOLVE_TIMEOUT_MS = 180_000  # 3 minutes

# Selectors derived from your screenshots
SEL_BOOKING_BUTTON = 'button[data-entry="booking_bar"]'
SEL_TURNSTILE_RESPONSE_INPUT = 'input[name="cf-turnstile-response"]'
SEL_ROOM_CARD = 'label.modal-room-card'  # matches all room-type cards; we filter by value
SEL_ROOM_CARD_RADIO = 'input[type="radio"][name="room_type"]'
SEL_NEXT_BUTTON = 'button.js-yardi-next[data-current-step="1"]'
SEL_MODAL_CLOSE_BUTTON = 'button.modal-error__close'  # real close button, more reliable than Escape
SEL_START_BOOKING_BUTTON = 'button.js-yardi-book'  # only present/enabled once a room is actually available

AJAX_ACTION_NAME = "yardi_room_availability"

# Cookie consent banner ("We value your privacy") — CookieYes widget
SEL_COOKIE_ACCEPT = 'button.cky-btn-accept'


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────

def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{ts}] {msg}")


async def send_discord_notification(
    context, site_name: str, site_url: str, total, room_value: str, room_id,
    is_positive: bool, success, raw_data: dict
) -> None:
    units = raw_data.get("units") or []
    units_line = f"\nUnits: `{json.dumps(units, ensure_ascii=False)}`" if units else ""

    if success is False:
        payload = {
            "content": "⚠️ **SITE ERROR**",
            "embeds": [{
                "title": f"⚠️ Site Error — {site_name}",
                "description": (
                    f"Room type: **{room_value}** (room_id={room_id})\n"
                    f"`success` = false — the booking widget may be having a problem.\n\n"
                    f"[Check now]({site_url})"
                ),
                "color": 0xFF0000,  # red
            }],
        }
    elif is_positive:
        payload = {
            "content": "@everyone 🏠 **ROOMS AVAILABLE!**",
            "embeds": [{
                "title": f"🏠 Rooms Available! — {site_name}",
                "description": (
                    f"Room type: **{room_value}** (room_id={room_id})\n"
                    f"`data.total` = **{total}**{units_line}\n\n"
                    f"[Check now]({site_url})"
                ),
                "color": 0x00CC66,  # green
            }],
        }
    else:
        content = f"[{site_name}] Checked **{room_value}** (room_id={room_id}) — `data.total` = **{total}**{units_line}"
        payload = {"content": content}
    resp = await context.request.post(
        DISCORD_WEBHOOK_URL,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
    )
    if resp.ok:
        log("Discord notification sent.")
    else:
        log(f"Discord webhook failed: {resp.status} {await resp.text()}")


async def solve_turnstile(page) -> bool:
    """
    Wait for the Cloudflare Turnstile challenge to verify.

    We do NOT click the checkbox ourselves anymore — scripted clicks were
    getting the browser flagged and killed by Cloudflare mid-attempt. Instead:
      1. Check if it's already verified. Thanks to the persistent browser
         profile, a valid cf_clearance cookie from a previous manual solve can
         let this pass silently with no checkbox interaction at all.
      2. If not verified yet, wait for a human to click the checkbox in the
         visible browser window (HEADLESS = False) and poll for it to flip.
    """
    response_input = page.locator(SEL_TURNSTILE_RESPONSE_INPUT).first

    async def is_verified() -> bool:
        try:
            value = await response_input.get_attribute("value", timeout=1_000)
            return bool(value)
        except Exception:
            return False

    if await is_verified():
        log("Turnstile already verified (reused session) — no action needed.")
        return True

    log(
        f"Waiting up to {TURNSTILE_MANUAL_SOLVE_TIMEOUT_MS // 1000}s for you to click "
        f"the Turnstile checkbox in the browser window..."
    )
    poll_interval_ms = 1_000
    waited_ms = 0
    while waited_ms < TURNSTILE_MANUAL_SOLVE_TIMEOUT_MS:
        if await is_verified():
            log("Turnstile verified.")
            return True
        await page.wait_for_timeout(poll_interval_ms)
        waited_ms += poll_interval_ms

    log("Turnstile was not verified in time — treating this cycle as failed.")
    return False


async def get_target_room_cards(page, room_type_values):
    """Return (card_locator, room_value, room_id) tuples for cards whose
    room_type value is in room_type_values, in DOM order."""
    cards = page.locator(SEL_ROOM_CARD)
    count = await cards.count()
    matches = []
    for i in range(count):
        card = cards.nth(i)
        radio = card.locator(SEL_ROOM_CARD_RADIO)
        value = await radio.get_attribute("value")
        if value in room_type_values:
            room_id = await radio.get_attribute("data-room-id")
            matches.append((card, value, room_id))
    return matches


async def run_one_check(site: dict, context) -> None:
    page = site["page"]
    name = site["name"]

    if not site["modal_open"]:
        log(f"[{name}] Opening booking modal...")
        try:
            await page.click(SEL_BOOKING_BUTTON, timeout=10_000)
        except PWTimeoutError:
            log(f"[{name}] Could not find/click booking button. Reloading page and skipping this cycle.")
            await page.reload(wait_until="domcontentloaded", timeout=60_000)
            await dismiss_cookie_banner(page)
            return

        # Solve Turnstile
        solved = await solve_turnstile(page)
        if not solved:
            log(f"[{name}] Turnstile not solved — skipping this cycle.")
            await dismiss_error_banner(page)
            return

        site["modal_open"] = True

    # Select a room type card, rotating through just this site's configured
    # room types across cycles, so each one gets checked over time.
    try:
        matches = await get_target_room_cards(page, site["room_type_values"])
        if not matches:
            raise PWTimeoutError("no matching room cards present")
        index = site["next_room_card_index"] % len(matches)
        card, room_value, room_id = matches[index]
        await card.click(timeout=10_000)
        site["next_room_card_index"] += 1
        log(f"[{name}] Selected room type card {index + 1}/{len(matches)} (value={room_value}, room_id={room_id}).")
    except PWTimeoutError:
        log(f"[{name}] None of the target room types ({site['room_type_values']}) were found. Treating as unavailable.")
        await dismiss_error_banner(page)
        return

    def is_target_response(r) -> bool:
        if r.request.method != "POST":
            return False
        try:
            # Some unrelated requests (analytics/tracking beacons) carry a
            # binary (e.g. gzip-compressed) body — post_data tries to decode
            # it as UTF-8 text and raises. Treat those as simply not a match.
            post_data = r.request.post_data
        except Exception:
            return False
        return AJAX_ACTION_NAME in (post_data or "")

    # Set up the response listener BEFORE clicking Next, so we don't miss the response.
    # We only want to actually WAIT for the response if the click itself succeeds —
    # otherwise expect_response's exit will hang around waiting for a request that
    # was never triggered, and eventually raise a confusing error.
    try:
        async with page.expect_response(
            is_target_response,
            timeout=15_000,
        ) as response_info:
            await page.wait_for_timeout(2_000)
            await page.click(SEL_NEXT_BUTTON, timeout=10_000)
            log(f"[{name}] Clicked Next.")
    except PWTimeoutError:
        log(
            f"[{name}] Could not click Next button, or no matching AJAX response followed "
            f"(Turnstile likely not verified). Reloading to reopen from scratch."
        )
        site["modal_open"] = False
        try:
            await page.reload(wait_until="domcontentloaded", timeout=60_000)
            await dismiss_cookie_banner(page)
        except Exception:
            pass
        return
    except Exception as e:
        log(f"[{name}] Unexpected error while clicking Next / waiting for response: {e}")
        await dismiss_error_banner(page)
        return

    response = await response_info.value
    try:
        body = await response.json()
    except Exception as e:
        text = await response.text()
        log(f"[{name}] Failed to parse JSON ({e}). Raw: {text[:300]}")
        await dismiss_error_banner(page)
        return

    data = body.get("data", {})
    total = data.get("total", 0)
    success = body.get("success")

    if success is False:
        log(f"[{name}] WARNING: response success=false for room_type={room_value} — the site may have a problem.")
    else:
        log(f"[{name}] Checked room_type={room_value} — data.total = {total}")
    log(f"[{name}] Full response body: {json.dumps(body, ensure_ascii=False)[:2000]}")

    is_positive = (isinstance(total, (int, float)) and total > 0) or (
        isinstance(total, str) and total.strip().isdigit() and int(total) > 0
    )
    await send_discord_notification(
        context, name, site["url"], total, room_value, room_id, is_positive, success, data
    )

    if is_positive:
        log(f"[{name}] Rooms available — clicking 'Start booking' instead of dismissing.")
        try:
            await page.click(SEL_START_BOOKING_BUTTON, timeout=10_000)
            log(f"[{name}] Clicked 'Start booking'. Pausing automated checks on this site — finish the booking manually.")
            site["stopped"] = True
        except PWTimeoutError:
            log(f"[{name}] Could not find/click 'Start booking' button.")
            await dismiss_error_banner(page)
        return

    await dismiss_error_banner(page)


async def dismiss_cookie_banner(page) -> None:
    """Click 'Accept All' on the cookie consent banner if it's present."""
    try:
        btn = page.locator(SEL_COOKIE_ACCEPT).first
        await btn.wait_for(state="visible", timeout=5_000)
        await btn.click()
        log("Dismissed cookie consent banner.")
        await page.wait_for_timeout(500)
    except PWTimeoutError:
        log("No cookie banner found (already dismissed or not shown).")
    except Exception as e:
        log(f"Error dismissing cookie banner: {e}")


async def dismiss_error_banner(page) -> None:
    """Dismiss the inline 'no rooms available' banner if present.

    This does NOT close the whole modal — the modal stays open on the room
    list underneath, which is why run_one_check only clicks the booking
    button once per site (tracked via site["modal_open"]) instead of every
    cycle. Falls back to Escape if the button isn't there.
    """
    try:
        close_btn = page.locator(SEL_MODAL_CLOSE_BUTTON).first
        await close_btn.wait_for(state="visible", timeout=2_000)
        # Pause here so the result is actually visible on screen before we
        # dismiss it, instead of flashing by instantly.
        await page.wait_for_timeout(2_000)
        await close_btn.click()
        log("Dismissed 'no rooms available' banner.")
        # Give the modal a moment to settle back into the room list before we
        # try clicking another card.
        await page.wait_for_timeout(4_000)
        return
    except Exception:
        pass

    try:
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(1_000)
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────
# Main loop
# ─────────────────────────────────────────────────────────────

async def run_session() -> None:
    """One browser lifetime: launch persistent context, load every site's page
    in its own tab, then repeatedly sweep all sites until the browser dies."""
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            USER_DATA_DIR,
            headless=HEADLESS,
            channel="chrome",  # real installed Chrome, not the bundled "Chrome for Testing" build
            args=["--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation"],
        )
        # Patch the most common automation tell before any page script runs.
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        try:
            sites = [dict(s, modal_open=False, next_room_card_index=0, page=None, stopped=False) for s in SITES]

            existing_pages = list(context.pages)
            for i, site in enumerate(sites):
                page = existing_pages[i] if i < len(existing_pages) else await context.new_page()
                site["page"] = page

                log(f"[{site['name']}] Loading page...")
                # networkidle is unreliable on sites with continuous background requests
                # (analytics, ads, chat widgets, etc.) and was timing out. domcontentloaded
                # fires much faster and is enough — we then explicitly wait for the
                # booking button to appear before doing anything else.
                await page.goto(site["url"], wait_until="domcontentloaded", timeout=60_000)

                await dismiss_cookie_banner(page)

                # Make sure the page has actually rendered the booking button before proceeding
                try:
                    await page.locator(SEL_BOOKING_BUTTON).wait_for(state="visible", timeout=20_000)
                    log(f"[{site['name']}] Page ready — booking button is visible.")
                except PWTimeoutError:
                    log(f"[{site['name']}] WARNING: booking button never became visible after initial load.")

            log(f"Starting monitor loop (every {POLL_INTERVAL_SECONDS} seconds, {len(sites)} site(s))...")
            while True:
                for site in sites:
                    if site["stopped"]:
                        continue
                    page = site["page"]
                    try:
                        await run_one_check(site, context)
                    except Exception as e:
                        log(f"[{site['name']}] Unexpected error during check: {e}")
                        if "has been closed" in str(e):
                            # The browser/page itself is dead — nothing left to recover here.
                            # Bubble up so main() relaunches a fresh browser on the same profile.
                            raise
                        # Otherwise reload to recover to a clean state before next attempt.
                        # The reload genuinely closes the modal, so clear the flag that
                        # normally keeps run_one_check from re-clicking the booking button.
                        site["modal_open"] = False
                        try:
                            await page.reload(wait_until="domcontentloaded", timeout=60_000)
                            await dismiss_cookie_banner(page)
                        except Exception:
                            raise
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
        finally:
            try:
                await context.close()
            except Exception:
                pass


async def main() -> None:
    while True:
        try:
            await run_session()
        except KeyboardInterrupt:
            log("Stopped by user.")
            return
        except Exception as e:
            log(f"Browser session died ({e}). Relaunching in 10s...")
            await asyncio.sleep(10)


if __name__ == "__main__":
    if not DISCORD_WEBHOOK_URL:
        sys.exit(
            "DISCORD_WEBHOOK_URL is not set. Set it as an environment variable before running, e.g.:\n"
            "  (PowerShell) $env:DISCORD_WEBHOOK_URL = 'https://discord.com/api/webhooks/...'\n"
            "  (bash)       export DISCORD_WEBHOOK_URL='https://discord.com/api/webhooks/...'"
        )
    asyncio.run(main())
