# Xior Student Housing availability monitor

Watches one or more Xior Student Housing listing pages and pings a Discord
webhook whenever a configured room type actually has availability. It drives
the real booking widget in a visible browser (not headless) so it can pass
Cloudflare Turnstile, instead of trying to fake the underlying AJAX call.

## Requirements

- Python 3.9+
- Google Chrome installed (the script drives your real Chrome via
  Playwright's `channel="chrome"`, not the Playwright-bundled Chromium —
  this avoids some Cloudflare fingerprinting)
- A display. `HEADLESS` must stay `False` — Cloudflare Turnstile reliably
  fails/flags the browser in headless mode. On a headless server you'd need
  a virtual display (e.g. Xvfb).
- A Discord webhook URL to notify (Server Settings → Integrations → Webhooks)

## Setup

```bash
# 1. Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\activate          # Windows
source .venv/bin/activate       # macOS/Linux

# 2. Install dependencies
pip install -r requirements.txt

# 3. Set your Discord webhook URL (required — the script exits without it)
$env:DISCORD_WEBHOOK_URL = "https://discord.com/api/webhooks/..."   # PowerShell
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."   # bash
```

## Running

```bash
python index.py
```

The first time it hits a booking modal, it'll open the real browser window
and print something like:

```
Waiting up to 180s for you to click the Turnstile checkbox in the browser window...
```

Click the checkbox yourself in that window. Once solved, the browser keeps a
persistent profile (`browser_profile/`, gitignored — never commit it, it
holds session cookies) so later runs should keep passing Turnstile silently
without you needing to click again, as long as that session stays valid.

Stop it with `Ctrl+C`.

## Configuring which rooms to watch

Edit the `SITES` list at the top of `index.py`:

```python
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
```

Each site gets its own browser tab and only rotates through the listed
`room_type_values` — these are the `value` attributes on the room type radio
inputs in that property's booking modal (inspect the modal in devtools to
find them for a new property).

Other knobs near the top of `index.py`:

- `POLL_INTERVAL_SECONDS` — how often to sweep all sites.
- `USER_DATA_DIR` — where the persistent Chrome profile is stored.

## What happens when a room is found

The script posts an `@here`-pinged Discord message and then clicks
**Start booking** in the widget for you, and stops touching that site's tab
for the rest of the run so it doesn't interfere with you finishing the
booking manually. Restart the script if you want monitoring to resume on
that property afterward.
