import asyncio
import os
import pandas as pd
from dotenv import load_dotenv
from io import StringIO
from bs4 import BeautifulSoup, NavigableString
import time
import random
import traceback
import re
import json
import shutil
import contextlib
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
# Pydoll Imports
from pydoll.browser.chromium import Chrome
from pydoll.browser.options import ChromiumOptions
from pydoll.browser.tab import Tab
from pydoll.constants import Key, By, ScrollPosition
from pydoll.protocol.network.types import ErrorReason
from pydoll.protocol.fetch.events import FetchEvent, RequestPausedEvent
from pydoll.protocol.network.events import NetworkEvent
from pydoll.protocol.fetch.types import AuthChallengeResponseType
from pydoll.commands import FetchCommands
import string

try:
    from dateutil import parser as dateutil_parser
except ImportError:
    dateutil_parser = None

from lib.bonfire_budget import ProxyBudget, looks_like_bot_check
# Assuming you have a captcha solving utility like the one in your example
# If not, you may need to find or create one. For this example, we will
# assume a placeholder function exists.
# copied from bc bid logic

BUNDLE_DIR = Path("./downloaded_bundles")
# The local URL db: tender details already read and when each URL was last tried.
# It is tracked in git (data/bonfire_state.json) so every run, and every runner,
# starts from the same file; the scraping workflows commit it back when it changes.
STATE_FILE = Path("./data/bonfire_state.json")


# What is kept of the saved browser profile between runs: Chrome's HTTP cache and compiled
# script cache, so pages load faster. Tender details are in STATE_FILE, not here.
PROFILE_CACHE_FOLDERS = ("Cache", "Code Cache")

# Bonfire scrape windows are supplied in PST (UTC-8) while runners run in UTC.
PST = timezone(timedelta(hours=-8), name="PST")
_TZINFOS = {
    "PST": PST,
    "PDT": timezone(timedelta(hours=-7), name="PDT"),
    "MST": timezone(timedelta(hours=-7), name="MST"),
    "MDT": timezone(timedelta(hours=-6), name="MDT"),
    "CST": timezone(timedelta(hours=-6), name="CST"),
    "CDT": timezone(timedelta(hours=-5), name="CDT"),
    "EST": timezone(timedelta(hours=-5), name="EST"),
    "EDT": timezone(timedelta(hours=-4), name="EDT"),
    "UTC": timezone.utc,
    "GMT": timezone.utc,
}


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except OSError:
            pass


def keep_only_caches(profile_dir=None):
    """
    Reduce the saved browser profile to its caches. Returns how many entries were removed.

    The profile is carried from run to run, and every run leaves through a different
    proxy address. Cookies and site storage are the part of a profile a website can see,
    so each run showed Cloudflare cookies that had been issued to another address hours
    earlier. The scraper is not logged in and those cookies had expired anyway, so they
    bought nothing. Set BONFIRE_KEEP_PROFILE=1 to keep the whole profile as before.

    The URL db (STATE_FILE) is no longer part of the profile: it is committed to the
    repository, so there is nothing to preserve here but the caches.
    """
    profile_dir = Path(profile_dir or BUNDLE_DIR)
    default_dir = profile_dir / "Default"
    if os.getenv("BONFIRE_KEEP_PROFILE") == "1" or not default_dir.is_dir():
        return 0
    removed = 0
    for entry in list(profile_dir.iterdir()):
        if entry.name != "Default":
            _remove(entry)
            removed += 1
    for entry in list(default_dir.iterdir()):
        if entry.name not in PROFILE_CACHE_FOLDERS:
            _remove(entry)
            removed += 1
    return removed


def ensure_profile_dir(profile_dir=None):
    """Create the browser profile folder with placeholder Preferences files (was done at import)."""
    # 1. Locate the expected Profile directory paths
    default_profile_dir = Path(profile_dir or BUNDLE_DIR) / "Default"

    # 2. Force create the folder tree if it doesn't exist
    default_profile_dir.mkdir(parents=True, exist_ok=True)

    # 3. Create empty placeholder files so nodriver doesn't throw a FileNotFoundError
    pref_file = default_profile_dir / "Preferences"
    pref_backup = default_profile_dir / "Preferences.backup"

    if not pref_file.exists():
        pref_file.write_text(json.dumps({}))
    if not pref_backup.exists():
        pref_backup.write_text(json.dumps({}))


def _is_truthy_env(name):
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _parse_date_pst(value, default_tz=PST):
    """
    Parse a timestamp or date string into a calendar date in PST (UTC-8).

    UTC/ISO timestamps and epoch numbers are shifted into PST automatically.
    Returns None when the value cannot be reliably parsed as a date.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        # Guard against small non-timestamp numbers (e.g., retry counters)
        if value < 1_000_000_000:
            return None
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc).astimezone(PST).date()
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    # Handle ISO-8601 strings directly first (fast path for UTC timestamps from CI)
    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is not None:
            return dt.astimezone(PST).date()
        return dt.replace(tzinfo=default_tz).astimezone(PST).date()
    except ValueError:
        pass

    # Require at least a 4-digit year or a month name so strings like "3 days" don't parse
    has_year = bool(re.search(r"\b(?:19|20)\d{2}\b", text))
    has_month = bool(re.search(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b", text, re.IGNORECASE))
    if not (has_year or has_month):
        return None

    cleaned = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", text, flags=re.IGNORECASE)
    if dateutil_parser is not None:
        try:
            dt = dateutil_parser.parse(cleaned, fuzzy=True, tzinfos=_TZINFOS)
            if dt.tzinfo is not None:
                return dt.astimezone(PST).date()
            return dt.replace(tzinfo=default_tz).astimezone(PST).date()
        except (ValueError, TypeError, OverflowError):
            return None

    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _get_scrape_window():
    """
    Read optional PST/UTC date-range and force-rescrape flags from the environment.

    Jobs run in UTC while user-supplied dates are assumed to be PST (UTC-8), so any
    UTC boundary env vars are converted into PST calendar dates for matching.
    """
    force_rescrape = _is_truthy_env("FORCE_RESCRAPE")
    ignore_budget = force_rescrape or _is_truthy_env("IGNORE_BUDGET")

    start_pst = _parse_date_pst(os.getenv("SCRAPE_START_DATE"), default_tz=PST)
    if start_pst is None:
        start_pst = _parse_date_pst(os.getenv("SCRAPE_START_UTC"), default_tz=timezone.utc)

    end_pst = _parse_date_pst(os.getenv("SCRAPE_END_DATE"), default_tz=PST)
    if end_pst is None:
        raw_end_utc = os.getenv("SCRAPE_END_UTC", "").strip()
        if raw_end_utc:
            end_pst = _parse_date_pst(raw_end_utc, default_tz=timezone.utc)
    if end_pst is None and start_pst is not None:
        end_pst = start_pst
    if start_pst is None and end_pst is not None:
        start_pst = end_pst

    return {
        "start_date_pst": start_pst,
        "end_date_pst": end_pst,
        "force_rescrape": force_rescrape,
        "ignore_budget": ignore_budget,
    }


def _find_url_map(state_data):
    """Locate the {url: entry} dict inside data/bonfire_state.json without assuming its wrapper key."""
    if not isinstance(state_data, dict):
        return None
    if any(isinstance(k, str) and k.startswith(("http://", "https://")) for k in state_data):
        return state_data
    for val in state_data.values():
        if isinstance(val, dict) and any(isinstance(k, str) and k.startswith(("http://", "https://")) for k in val):
            return val
    for key in ("urls", "entries", "tenders", "records", "visits"):
        if isinstance(state_data.get(key), dict):
            return state_data[key]
    return state_data


def _load_state_url_map(state_file):
    """Read a snapshot of STATE_FILE so forced runs can match stored timestamps and open/close dates."""
    try:
        path = Path(state_file)
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        url_map = _find_url_map(data)
        return dict(url_map) if isinstance(url_map, dict) else {}
    except Exception as e:
        print(f"Could not read {state_file} for date matching: {e}")
        return {}


def _iter_entry_dates_pst(state_entry, saved, row):
    """Yield all PST dates associated with a tender from state, saved details, and listing row."""
    candidates = []
    if isinstance(row, pd.Series) or isinstance(row, dict):
        candidates.append((row.get("Close Date"), PST))
        candidates.append((row.get("Open Date"), PST))
    if isinstance(saved, dict):
        candidates.append((saved.get("open_date"), PST))
        candidates.append((saved.get("close_date"), PST))
    if isinstance(state_entry, dict):
        candidates.append((state_entry.get("open_date"), PST))
        candidates.append((state_entry.get("close_date"), PST))
        details = state_entry.get("details")
        if isinstance(details, dict):
            candidates.append((details.get("open_date"), PST))
            candidates.append((details.get("close_date"), PST))
        # State timestamps (e.g. last_tried / visited_at) are typically recorded in UTC on CI
        for key in ("last_tried", "last_attempt", "tried_at", "visited_at", "updated_at",
                    "last_seen", "timestamp", "ts", "at", "date"):
            if key in state_entry:
                candidates.append((state_entry[key], timezone.utc))
        for key, val in state_entry.items():
            if key not in ("open_date", "close_date", "details") and any(
                tok in key.lower() for tok in ("time", "tried", "visit", "seen", "date", "at")
            ):
                candidates.append((val, timezone.utc))

    for raw_val, default_tz in candidates:
        parsed = _parse_date_pst(raw_val, default_tz=default_tz)
        if parsed is not None:
            yield parsed


def _tender_matches_date_window(state_entry, saved, row, start_date_pst, end_date_pst):
    """Return True if any known date/attempt timestamp for this tender falls in [start_date_pst, end_date_pst]."""
    if start_date_pst is None or end_date_pst is None:
        return True
    for candidate_date in _iter_entry_dates_pst(state_entry, saved, row):
        if start_date_pst <= candidate_date <= end_date_pst:
            return True
    return False


def enrich_bonfire_state(state_file, observed_dates):
    """
    Optionally attach/update open_date and/or close_date on URL entries in STATE_FILE
    after budget.finish() has saved lib/bonfire_budget.py's state.
    """
    if not observed_dates:
        return 0
    path = Path(state_file)
    if not path.is_file():
        return 0
    try:
        state_data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"Could not read {state_file} to record open/close dates: {e}")
        return 0

    url_map = _find_url_map(state_data)
    if not isinstance(url_map, dict):
        return 0

    updated = 0
    for url, dates in observed_dates.items():
        entry = url_map.get(url)
        if not isinstance(entry, dict):
            continue
        changed = False
        open_date = (dates.get("open_date") or "").strip()
        close_date = (dates.get("close_date") or "").strip()
        if open_date and entry.get("open_date") != open_date:
            entry["open_date"] = open_date
            changed = True
        if close_date and entry.get("close_date") != close_date:
            entry["close_date"] = close_date
            changed = True
        if changed:
            updated += 1

    if updated:
        path.write_text(json.dumps(state_data, indent=2) + "\n", encoding="utf-8")
        print(f"Updated {updated} entries in {state_file} with optional open_date/close_date.")
    return updated


# Global variable to track login status across different portal attempts
LOGIN_DISABLED = True


def generate_session_id(length=8):
    characters = string.ascii_letters + string.digits
    return ''.join(random.choices(characters, k=length))


async def action_scroll_and_hover(tab: Tab):
    """Simulates a user scrolling and moving the mouse naturally."""
    print("Executing: Scroll and Hover")
    for _ in range(random.randint(2, 4)):
        scroll_amount = random.randint(200, 500)
        await tab.scroll.by(ScrollPosition.DOWN, scroll_amount, smooth=True)
        await asyncio.sleep(random.uniform(0.8, 1.5))
    await tab.mouse.move(random.randint(100, 700), random.randint(100, 500), humanize=True)


async def action_random_drag(tab: Tab):
    """Simulates accidental or incidental mouse drags/selection."""
    print("Executing: Random Drag")
    await tab.mouse.drag(100, 200, 400, 300, humanize=True)
    await asyncio.sleep(random.uniform(1.0, 2.0))


async def action_reading_pause(tab: Tab):
    """Simulates a user stopping to read content."""
    print("Executing: Reading Pause")
    await tab.mouse.move(500, 300, humanize=True)
    await asyncio.sleep(random.uniform(3.0, 5.0))


async def action_hesitant_scroll(tab: Tab):
    """Simulates scrolling down then back up slightly."""
    print("Executing: Hesitant Scroll")
    await tab.scroll.by(ScrollPosition.DOWN, 600, smooth=True)
    await asyncio.sleep(1)
    await tab.scroll.by(ScrollPosition.UP, 200, smooth=True)


async def action_wide_mouse_sweep(tab):
    """Simulates a user moving the mouse across the screen arbitrarily."""
    print("Executing: Wide Mouse Sweep")
    # Determine sweeping from left-to-right or right-to-left
    if random.choice([True, False]):
        start_x, end_x = random.randint(10, 200), random.randint(700, 1100)
    else:
        start_x, end_x = random.randint(700, 1100), random.randint(10, 200)

    start_y = random.randint(50, 800)
    end_y = random.randint(50, 800)

    await tab.mouse.move(start_x, start_y, humanize=True)
    await asyncio.sleep(random.uniform(0.1, 0.5))
    await tab.mouse.move(end_x, end_y, humanize=True)
    await asyncio.sleep(random.uniform(0.5, 1.5))


async def action_micro_clicks(tab):
    """Simulates distracted clicking in neutral 'dead' areas with heavy cursor jitter."""
    print("Executing: Micro Clicks")

    # Target "dead" margin areas (far left/right or extreme top/bottom)
    x = random.choice([random.randint(10, 150), random.randint(850, 1100)])
    y = random.choice([random.randint(10, 150), random.randint(600, 900)])

    await tab.mouse.move(x, y, humanize=True)
    await asyncio.sleep(random.uniform(0.3, 1.0))

    # Perform 1 to 4 random, jittery clicks
    for _ in range(random.randint(1, 4)):
        # Apply a tiny bit of jitter between clicks (like a shaky hand)
        x += random.randint(-4, 4)
        y += random.randint(-4, 4)
        await tab.mouse.move(x, y, humanize=False)  # Skip humanize for micro pixel shifts

        # await tab.mouse.click() # Actually execute the click!

        # Sometime double click fast, sometimes pause
        await asyncio.sleep(random.uniform(0.05, 0.4))


# --- Helper Function (Unchanged) ---
async def action_read_and_highlight(tab: Tab):
    """Simulates a user highlighting a line of text while reading it."""
    print("Executing: Read and Highlight")

    # Pick a starting point vaguely in the central content area
    start_x = random.randint(200, 500)
    start_y = random.randint(300, 600)

    # Move to the start of the "sentence"
    await tab.mouse.move(start_x, start_y, humanize=True)
    await asyncio.sleep(random.uniform(0.5, 1.0))

    # Drag horizontally to the right, simulating highlighting text
    drag_length = random.randint(150, 450)
    # Add a slight vertical drift to mimic an imperfect human hand dragging across a line
    end_y = start_y + random.randint(-10, 10)

    await tab.mouse.drag(start_x, start_y, start_x + drag_length, end_y, humanize=True)

    # Pause as if finishing reading the highlighted block
    await asyncio.sleep(random.uniform(2.0, 4.0))

    # "Clear" the highlight by clicking nearby in a neutral space
    clear_x = start_x + drag_length + random.randint(20, 80)
    clear_y = end_y + random.randint(20, 80)
    await tab.mouse.move(clear_x, clear_y, humanize=True)

    # Assuming your tab object has a click method to clear the selection
    # await tab.mouse.click()


async def action_tab_switch_hesitation(tab: Tab):
    """Simulates moving toward the browser tabs/URL bar, then changing mind."""
    print("Executing: Tab Switch Hesitation")

    # Start somewhere in the middle of the screen
    await tab.mouse.move(random.randint(300, 800), random.randint(300, 600), humanize=True)
    await asyncio.sleep(random.uniform(0.2, 0.5))

    # Move rapidly to the very top edge of the screen (tab/menu bar area)
    target_x = random.randint(100, 900)
    target_y = random.randint(5, 40)

    await tab.mouse.move(target_x, target_y, humanize=True)

    # Hesitate at the top as if reading a notification or thinking
    await asyncio.sleep(random.uniform(0.8, 2.0))

    # "Nevermind" - move back down into the main content area
    return_x = target_x + random.randint(-150, 150)
    return_y = random.randint(250, 600)
    await tab.mouse.move(return_x, return_y, humanize=True)


async def perform_human_loop(tab: Tab, selector: str, max_attempts=2):
    """Loops through human actions until the selector is found."""
    actions = [
        action_scroll_and_hover, action_random_drag, action_reading_pause,
        action_hesitant_scroll, action_wide_mouse_sweep, action_micro_clicks,
        action_read_and_highlight, action_tab_switch_hesitation
    ]
    random.shuffle(actions)

    for i in range(min(max_attempts, len(actions))):
        try:
            # Execute a random unique action
            await actions[i](tab)

            # Check if element exists
            print(f"Check {i+1}: Looking for selector...")
            found = await tab.query(selector, timeout=3, raise_exc=False)
            if found:
                print("Element found during human-like actions!")
                return True
        except Exception as e:
            base_dir = os.getenv('BASE_DIR', "screenshots")
            print(f"Action {i} failed: {e}")
            await tab.take_screenshot(f'{base_dir}/action_error_{i}.png')

    return False


# This function works on the parsed HTML (soup) and does not need modification.
def get_tag_on_details_page(soup, labelText="Project Description:"):
    """
    Finds a label tag (<b>) and extracts the text that follows it.
    This function is robust enough to handle different HTML structures where the value
    might be in a sibling <div>, a following text node, or just within the parent element.
    """
    stripped_labelText = labelText.strip()
    found_b_tag = soup.find(lambda tag: tag.name == 'b' and tag.get_text(strip=True).startswith(stripped_labelText))
    project_text = ""
    if found_b_tag:
        project_text = ""

        # Case 1: The value is in a sibling <div> (e.g., "Project Description:")
        description_div = found_b_tag.find_next_sibling('div')
        if description_div:
            project_text = description_div.get_text(strip=True)
            return project_text

        # Case 2: The value is in the parent element's text, immediately following the label.
        parent_element = found_b_tag.parent
        if parent_element:
            parent_full_text = parent_element.get_text(strip=True)
            b_tag_actual_text = found_b_tag.get_text(strip=True)

            if parent_full_text.startswith(b_tag_actual_text):
                project_text = parent_full_text[len(b_tag_actual_text):].strip()

            # Fallback if stripping/spacing causes mismatches
            elif parent_full_text.startswith(stripped_labelText):
                project_text = parent_full_text[len(stripped_labelText):].strip()

        # Case 3: Fallback - the value is in the immediate next sibling (could be a string or another tag)
        if not project_text:
            next_sibling = found_b_tag.next_sibling
            if next_sibling:
                if isinstance(next_sibling, NavigableString):
                    candidate_text = next_sibling.string
                    if candidate_text:
                        project_text = candidate_text.strip()
                elif hasattr(next_sibling, 'get_text'):  # It's a tag
                    project_text = next_sibling.get_text(strip=True)
        if not project_text:
            return ""
        return project_text
    else:
        # print(f"Could not find the '{labelText}' tag.") # Optional for debugging
        return ""  # Return empty if the label itself is not found


def tender_row(row, full_link, saved=None):
    """
    A CSV row for a tender whose detail page was not loaded in this run.

    saved: details read on an earlier run (None when there are none: the listing columns
    are then all there is). Close date and days left come from the listing, which is
    loaded on every run and shows them in the same format as the detail page.
    """
    saved = saved or {}

    def pick(listing_column, saved_field):
        value = row.get(listing_column)
        return value if isinstance(value, str) and value.strip() else saved.get(saved_field, "")

    return [
        pick('Status', 'status'), pick('Ref. #', 'ref'), pick('Project', 'project'),
        saved.get('type', ''), full_link, saved.get('project_description', ''),
        saved.get('open_date', ''), pick('Close Date', 'close_date'), pick('Days Left', 'days_left'),
        saved.get('contact_information', ''),
    ]


def _has_listing_markers(html):
    """Return True if the HTML already contains Bonfire DataTables listing elements."""
    if not html:
        return False
    soup = BeautifulSoup(html, 'html.parser')
    return bool(
        soup.find('div', class_='dataTables_scroll')
        or soup.find('div', id=lambda x: x and x.endswith('_wrapper'))
        or soup.find('div', class_='dataTables_scrollHead')
        or soup.find('div', class_='dataTables_scrollBody')
    )


def _has_tender_markers(html):
    """Return True if the HTML already contains Bonfire tender detail elements."""
    if not html:
        return False
    soup = BeautifulSoup(html, 'html.parser')
    if soup.find('div', class_='projectDetailContainer'):
        return True
    labels = ("Type:", "Project Description:", "Open Date:", "Close Date:", "Days Left:", "Contact Information:")
    if soup.find(lambda tag: tag.name == 'b' and tag.get_text(strip=True).startswith(labels)):
        return True
    if soup.find(string=lambda text: text and "Open Date" in text):
        return True
    return False


def _record_observed_dates(observed_dates, full_link, open_date=None, close_date=None):
    if observed_dates is None:
        return
    entry = observed_dates.setdefault(full_link, {})
    if isinstance(open_date, str) and open_date.strip():
        entry["open_date"] = open_date.strip()
    if isinstance(close_date, str) and close_date.strip():
        entry["close_date"] = close_date.strip()


async def fetch_single_tender(
    tab: Tab,
    config: dict,
    budget: ProxyBudget = None,
    session=None,
    scrape_window: dict = None,
    state_url_map: dict = None,
    observed_dates: dict = None,
):
    """
    Asynchronously navigates to a URL using a given browser tab,
    retrieves the inner HTML, and scrapes tender data.

    Args:
        tab (Tab): the browser tab to scrape in.
        config (dict): A dictionary containing 'base_url', 'csv_file_name', and 'city_name'.
        budget (ProxyBudget): the URL wait rule, the session-swap rule and the traffic meter.
        session (BrowserSession): optional. When a portal answers three detail pages in a row
            with Cloudflare's check and fails to scrape them, the scrape moves to a new proxy
            session (a new exit IP) through it and goes on with the same listing's next pages
            in the new tab.
        scrape_window (dict): optional PST/UTC date-range and force_rescrape/ignore_budget settings.
        state_url_map (dict): optional snapshot of STATE_FILE entries for matching forced dates.
        observed_dates (dict): optional dict populated with open_date/close_date seen per URL.
    """

    global LOGIN_DISABLED
    BASE_URL = config['base_url']
    CSV_FILE_NAME = config['csv_file_name']
    CITY_NAME = config['city_name']
    # city_name is shared by three portals ("victoria"), so the CSV name identifies the portal
    PORTAL = CSV_FILE_NAME.replace('bonfire_', '').replace('_with_links.csv', '')
    if budget is None:
        budget = ProxyBudget()
    if scrape_window is None:
        scrape_window = _get_scrape_window()
    if state_url_map is None:
        state_url_map = {}

    force_rescrape = bool(scrape_window.get("force_rescrape"))
    ignore_budget = bool(scrape_window.get("ignore_budget") or force_rescrape)
    start_date_pst = scrape_window.get("start_date_pst")
    end_date_pst = scrape_window.get("end_date_pst")

    EMAIL = os.getenv('EMAIL')
    PASSWORD = os.getenv('PASSWORD')
    base_dir = os.getenv('BASE_DIR', "screenshots")

    # Create directory if it doesn't exist
    os.makedirs(base_dir, exist_ok=True)

    print(f"\n--- Starting fetch for {CITY_NAME.capitalize()} tenders ---")

    try:
        # Create a new page for each tender within the existing browser instance
        print(f"Navigating to {BASE_URL} page...")
        initial_url = f'{BASE_URL}'
        bytes_before_listing = budget.meter.proxied_bytes
        budget.counts['listing'] += 1
        async with tab.expect_cloudflare_turnstile():
            await tab.go_to(initial_url)
        login_flag = False
        try:
            login_element = await tab.query('//*[text()="Log In"]', raise_exc=False, timeout=5)
            register_element = await tab.query('//*[text()="Register"]', raise_exc=False, timeout=5)
        except Exception as e:
            login_element = None
            register_element = None
        try:
            euna_supplier_network = await tab.query('//*[text()="My Euna Supplier Network]"', timeout=5, raise_exc=False)
        except Exception as e:
            euna_supplier_network = None

        if login_element and register_element:
            print("user is not logged in, logging in...")
            login_flag = True
        elif euna_supplier_network:
            print("user is already logged in...")
            login_flag = False
        try:
            url_result = await tab.execute_script('window.location.href', return_by_value=True)
            href = url_result.get('result', {}).get('value', '')
            try:
                if "login" in href or login_flag:
                    if not LOGIN_DISABLED:
                        # go to login page
                        await tab.go_to(f"{initial_url}/login")
                        print(f"Current page is login for {CITY_NAME}, proceeding with login...")
                        print("Entering email...")
                        email_input = await tab.find(tag_name="input", type="email", timeout=10)
                        await email_input.type_text(EMAIL, humanize=True)
                        submit_btn = await tab.find(tag_name="button", type="submit", timeout=5)
                        await submit_btn.click()

                        await asyncio.sleep(6)  # Wait for password field to appear

                        print("Entering password...")
                        pass_input = await tab.find(tag_name="input", type="password", timeout=10)
                        await pass_input.type_text(PASSWORD, humanize=True)
                        submit_btn_pass = await tab.find(tag_name="button", type="submit", timeout=5)
                        await submit_btn_pass.click()

                        print("Login submitted. Waiting for opportunities page...")
                        LOGIN_DISABLED = True  # Global flag: Don't try again for other portals
                else:
                    # await page.screenshot(path=f"{base_dir}/{CITY_NAME}_no_login.png")
                    print(f"The current page for {CITY_NAME} is not a login page (or 'login' is not in the URL). Assuming already logged in or direct access.")
            except Exception as e:
                traceback.print_exc()
                LOGIN_DISABLED = True  # Global flag: Don't try again for other portals
                await tab.go_to(initial_url)
                print(f"Failed to login for {CITY_NAME}. Skipping.")

            await asyncio.sleep(random.uniform(4, 5))
            page_source = await tab.page_source()

            # Note whether a bot check was seen, but never leave the page; wait briefly if
            # the listing hasn't rendered yet, then attempt to scrape regardless.
            listing_bot_check = looks_like_bot_check(page_source)
            if listing_bot_check:
                print(f"Bot check detected on listing for {CITY_NAME}; staying on page and attempting to scrape.")
                if not _has_listing_markers(page_source):
                    await asyncio.sleep(random.uniform(3, 5))
                    page_source = await tab.page_source()

            with open(f"{base_dir}/{CITY_NAME}_bonfire.html", "w", encoding='utf-8', errors='ignore') as f:
                f.write(page_source)

            # --- 2. Scrape the Main Table ---
            print(f"Parsing opportunities table for {CITY_NAME}...")
            dataTables_scroll_soup = BeautifulSoup(page_source, 'html.parser')
            table_wrapper = dataTables_scroll_soup.find('div', class_='dataTables_scroll')
            if not table_wrapper:
                # Fallback: Sometimes if scrolling isn't triggered, DataTables just uses a wrapper ID
                table_wrapper = dataTables_scroll_soup.find('div', id=lambda x: x and x.endswith('_wrapper'))

            if not table_wrapper:
                print("this doesnt matter if it fails it fails")
            # Extract Headers
            header_list = []
            header_table_soup = dataTables_scroll_soup.find('div', class_='dataTables_scrollHead')
            if header_table_soup:
                headers_th = header_table_soup.find_all('th')
                header_list = [th.get_text(strip=True) for th in headers_th]
                if header_list and header_list[-1].lower() == "action":
                    header_list[-1] = "Action Link"
            else:
                print(f"Warning: Could not find headers for {CITY_NAME}. Using default headers.")
                header_list = ['Status', 'Ref. #', 'Project', 'Close Date', 'Days Left', 'Action Link', 'Contact Information']

            # Extract Data Rows
            all_rows_data = []
            body_table_soup = dataTables_scroll_soup.find('div', class_='dataTables_scrollBody')
            if body_table_soup:
                tbody = body_table_soup.find('tbody')
                if tbody:
                    for row_tr in tbody.find_all('tr'):
                        cells_td = row_tr.find_all('td')
                        row_data = [cell.get_text(separator=' ', strip=True) for cell in cells_td]

                        # Special handling for the last cell to get the href
                        if cells_td:
                            link_tag = cells_td[-1].find('a')
                            row_data[-1] = link_tag['href'] if link_tag and link_tag.has_attr('href') else None

                        if len(row_data) == len(header_list):
                            all_rows_data.append(row_data)

            listing_scraped = bool(
                all_rows_data
                or body_table_soup
                or header_table_soup
                or (table_wrapper and table_wrapper.find('table'))
            )

            # Label the listing page based on whether scraping actually worked, not just on
            # the initial bot-check check.
            if listing_bot_check and not listing_scraped:
                budget.counts['listing_bot_check'] += 1
                budget.meter.add_to_bucket('bot check', bytes_before_listing)
                print(f"Bot check blocked the listing for {CITY_NAME}; no listing table found.")
            else:
                if listing_bot_check and listing_scraped:
                    print(f"Note: bot check seen on listing for {CITY_NAME}, but scraping worked; labeling page as 'listing'.")
                budget.meter.add_to_bucket('listing', bytes_before_listing)

            if not all_rows_data:
                print(f"No data rows found in the table for {CITY_NAME}.")
                content_df = pd.DataFrame(columns=header_list)
            else:
                content_df = pd.DataFrame(all_rows_data, columns=header_list)
                print(f"Successfully scraped {len(content_df)} opportunities from the main table for {CITY_NAME}.")
                # filter out all entries that have closed, cancelled and awarded in the status under the status column
                # --- FILTERING LOGIC START ---
                # Combine statuses into a regex pattern separated by '|' (OR)
                exclude_pattern = 'closed|cancelled|awarded'

                # Filter out rows where 'Status' matches the pattern (case-insensitive)
                # The ~ operator inverts the boolean mask (keeps what DOES NOT match)
                # we have past opportunities table, completely pointless to parse it
                content_df = content_df[~content_df['Status'].str.contains(exclude_pattern, case=False, na=False)]

                print(f"Filtered DataFrame: {len(content_df)} active opportunities remaining.")

            # --- 3. Scrape Detail Pages ---
            project_data = []
            portal_loads = 0  # detail pages loaded for this portal on the current proxy session
            for index, row in content_df.iterrows():
                action_link = row["Action Link"]
                if action_link:
                    full_link = f"{BASE_URL}{action_link}"
                    listing_close_date = row.get('Close Date')
                    state_entry = state_url_map.get(full_link)
                    saved = budget.store.get(full_link)

                    _record_observed_dates(
                        observed_dates,
                        full_link,
                        open_date=saved.get('open_date') if isinstance(saved, dict) else None,
                        close_date=listing_close_date or (saved.get('close_date') if isinstance(saved, dict) else None),
                    )

                    matches_forced_window = False
                    if force_rescrape:
                        if start_date_pst is None and end_date_pst is None:
                            matches_forced_window = True
                        else:
                            matches_forced_window = _tender_matches_date_window(
                                state_entry, saved, row, start_date_pst, end_date_pst
                            )

                    if saved and not (force_rescrape and matches_forced_window):
                        # Read on an earlier run (and not targeted by a forced date re-scrape).
                        budget.counts['reused'] += 1
                        project_data.append(tender_row(row, full_link, saved))
                        continue

                    if not (force_rescrape and matches_forced_window):
                        # When ignoring budget concerns on a forced run, still don't let budget
                        # limits block newly seen URLs; otherwise consult budget.may_load as usual.
                        skip_budget_gate = ignore_budget and state_entry is None
                        if not skip_budget_gate and not budget.may_load(full_link, PORTAL):
                            # Tried recently and it failed (or was read): the URL db holds it back.
                            budget.counts['skipped'] += 1
                            project_data.append(tender_row(row, full_link))
                            continue

                    if force_rescrape and matches_forced_window:
                        print(
                            f"Force re-scraping {full_link} (ignoring budget/cache; "
                            f"PST window {start_date_pst or 'ANY'}..{end_date_pst or 'ANY'})."
                        )

                    if session is not None and session.can_swap and budget.gate.wants_new_session(PORTAL):
                        # The last three pages were blocked by Cloudflare's check: it is the exit IP
                        # that is being checked. Load this page through a new one instead of staying on it.
                        # The listing and the rows read so far stay in memory, so the listing is
                        # not loaded again. The checked pages are not loaded again either: every
                        # page is loaded once per run, and the URL db is their retry.
                        await session.swap(f"{PORTAL}: {budget.gate.checks_in_a_row[PORTAL]} bot checks in a row")
                        budget.gate.new_session(PORTAL)
                        tab = session.tab
                        portal_loads = 0  # the new IP meets the page check again

                    print(f"({index + 1}/{len(content_df)}) Navigating to detail page for {CITY_NAME}: {full_link}")
                    bytes_before_page = budget.meter.proxied_bytes

                    try:
                        # The first two pages loaded for a portal wait for its page check, as before
                        if portal_loads < 2:
                            time_to_wait_captcha = 15 if 'fraserhealth' in full_link else 15
                            portal_loads += 1

                            async with tab.expect_cloudflare_turnstile(time_to_wait_captcha=time_to_wait_captcha):
                                await tab.go_to(full_link)
                        else:
                            # Direct navigation for everything else
                            portal_loads += 1
                            await tab.go_to(full_link)
                            await asyncio.sleep(random.uniform(3, 4))

                        new_page_source = await tab.page_source()
                        # Note if a bot check appeared, but stay on the page and attempt to scrape.
                        saw_bot_check = looks_like_bot_check(new_page_source)
                        if saw_bot_check:
                            print(f"Bot check detected on tender page for {CITY_NAME}: {full_link} — staying on page and attempting to scrape.")
                            if not _has_tender_markers(new_page_source):
                                await asyncio.sleep(random.uniform(4, 6))
                                new_page_source = await tab.page_source()

                        with open(f"{base_dir}/{CITY_NAME}_tender_scrap_{index}.html", "w", encoding='utf-8', errors='ignore') as f:
                            f.write(new_page_source)

                        # Take screenshot
                        screenshot_path = f"{base_dir}/{CITY_NAME}_tender_{index}.png"
                        await tab.take_screenshot(path=screenshot_path)

                        # Parse details from the page
                        detail_soup = BeautifulSoup(new_page_source, 'html.parser')

                        type_text = get_tag_on_details_page(detail_soup, labelText="Type:")
                        project_description = get_tag_on_details_page(detail_soup, labelText="Project Description:")
                        open_date = get_tag_on_details_page(detail_soup, labelText="Open Date:")
                        close_date = get_tag_on_details_page(detail_soup, labelText="Close Date:")
                        days_left = get_tag_on_details_page(detail_soup, labelText="Days Left:")
                        contact_information = get_tag_on_details_page(detail_soup, labelText="Contact Information:")

                        status_val = row.get('Status')
                        ref_val = row.get('Ref. #')
                        project_val = row.get('Project')

                        # Mechanism 2: Fallback to checking the new div-based layout inside the details page
                        project_container = detail_soup.find('div', class_='projectDetailContainer')
                        if project_container:
                            # Build a dictionary of all available fields from the container
                            div_data = {}
                            sections = project_container.find_all('div', class_='modalSection projectDetailSection')

                            for section in sections:
                                b_tag = section.find('b')
                                if b_tag:
                                    # Extract Key (e.g., "Open Date") and remove trailing colon
                                    key = b_tag.get_text(strip=True).rstrip(':')

                                    # Extract Value by stripping the <b> tag's text out of the full section text
                                    full_text = section.get_text(separator=' ', strip=True)
                                    b_text = b_tag.get_text(separator=' ', strip=True)
                                    value = full_text.replace(b_text, '', 1).strip()

                                    div_data[key] = value

                            # Fill in any missing details from Mechanism 1 using the extracted div_data
                            if not type_text: type_text = div_data.get('Type')
                            if not project_description: project_description = div_data.get('Project Description')
                            if not open_date: open_date = div_data.get('Open Date')
                            if not close_date: close_date = div_data.get('Close Date')
                            if not days_left: days_left = div_data.get('Days Left')
                            if not contact_information: contact_information = div_data.get('Contact Information')

                            # Fill in row values if they were missing from the initial main table scrape
                            if not status_val: status_val = div_data.get('Status')
                            if not ref_val: ref_val = div_data.get('Ref. #')
                            if not project_val: project_val = div_data.get('Project')

                        # Only an open date read from the tender's own fields is worth remembering;
                        # the fallbacks below can pick up any date on any page.
                        open_date_from_fields = open_date

                        # Mechanism 3: Final emergency fallback for open_date
                        open_date_element = None
                        if not open_date:
                            # Search the entire soup for an element containing "Open Date:"
                            open_date_element = detail_soup.find(string=lambda text: text and "Open Date" in text)
                            print("scanned for open_date_element", open_date_element)
                            if open_date_element:
                                # Get the parent container's full text
                                parent_text = open_date_element.parent.get_text(strip=True)
                                # Strip out the "Open Date:" label to isolate just the date value
                                open_date = parent_text.replace("Open Date:", "").strip()

                        still_bot_check = looks_like_bot_check(new_page_source)
                        has_tender_structure = bool(
                            project_container
                            or open_date_from_fields
                            or open_date_element
                            or type_text
                            or project_description
                            or close_date
                            or days_left
                            or contact_information
                        )

                        # Do not run raw-HTML date regex on a page that still looks like a bot check
                        # and contains no tender structure, or JS/challenge strings may match as dates.
                        if not open_date and (not still_bot_check or has_tender_structure):
                            date_pattern = r"(\b\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}\b|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}(?:st|nd|rd|th)?,? \d{4}(?:,?\s+\d{1,2}:\d{2}(?::\d{2})?\s*[AP]M\s*[A-Z]{1,5})?\b)"
                            all_matches = re.findall(date_pattern, new_page_source, re.IGNORECASE)

                            if all_matches:
                                first_raw_date = all_matches[0]
                                print(f"Found raw text date match: {first_raw_date}")

                                try:
                                    if len(first_raw_date) > 5:
                                        open_date = first_raw_date
                                        print(f"Successfully parsed fallback date: {open_date}")
                                    else:
                                        print("failed to parse date")
                                except (ValueError, TypeError) as e:
                                    print(f"Could not parse the found date string: {e}")

                        got_tender = bool(open_date)
                        blocked_by_bot_check = still_bot_check and not got_tender and not has_tender_structure

                        _record_observed_dates(
                            observed_dates,
                            full_link,
                            open_date=open_date_from_fields or (open_date if open_date_element else None),
                            close_date=close_date or listing_close_date,
                        )

                        if got_tender:
                            if saw_bot_check:
                                print(f"Note: bot check seen on tender page for {CITY_NAME} ({full_link}), but scraping worked; labeling page as 'tender'.")
                            page_data = [
                                status_val, ref_val, project_val,
                                type_text, full_link, project_description,
                                open_date, close_date, days_left, contact_information
                            ]
                            project_data.append(page_data)
                            budget.store.record_visit(full_link, {
                                'status': status_val, 'ref': ref_val, 'project': project_val,
                                'type': type_text, 'project_description': project_description,
                                'open_date': open_date, 'close_date': close_date,
                                'days_left': days_left, 'contact_information': contact_information,
                            } if open_date_from_fields else None)
                            budget.gate.record(PORTAL, got_tender=True)
                            budget.counts['loaded'] += 1
                            budget.meter.add_to_bucket('tender', bytes_before_page)
                        elif blocked_by_bot_check:
                            # Scraping failed and the page is still a bot check: record so
                            # consecutive failures still trigger a proxy session swap.
                            print(f"Bot check blocked the tender page for {CITY_NAME}: {full_link}")
                            project_data.append(tender_row(row, full_link))
                            budget.store.record_visit(full_link)
                            budget.gate.record(PORTAL, got_tender=False, bot_check=True)
                            budget.counts['bot_check'] += 1
                            budget.meter.add_to_bucket('bot check', bytes_before_page)
                        else:
                            if saw_bot_check:
                                print(f"Note: bot check cleared on tender page for {CITY_NAME} ({full_link}), but no open date was found; labeling as 'no_tender'.")
                            page_data = [
                                status_val, ref_val, project_val,
                                type_text, full_link, project_description,
                                open_date, close_date, days_left, contact_information
                            ]
                            project_data.append(page_data)
                            budget.store.record_visit(full_link)
                            budget.gate.record(PORTAL, got_tender=False)
                            budget.counts['no_tender'] += 1
                            budget.meter.add_to_bucket('tender', bytes_before_page)

                        if "fraserhealth" in full_link or "icbc" in full_link:
                            await asyncio.sleep(random.uniform(5, 8))

                    except Exception as e:
                        traceback.print_exc()
                        print(f"Error processing link {full_link} for {CITY_NAME}: {e}")
                        # Count the failed visit so this URL waits before it is tried again;
                        # the portal's remaining tenders are still scraped.
                        budget.store.record_visit(full_link)
                        budget.gate.record(PORTAL, got_tender=False)
                        budget.counts['no_tender'] += 1
                else:
                    print(f"No Action Link found for row {index} in {CITY_NAME}.")

            # --- 4. Save Final Data ---
            if project_data:
                final_header_list = ['Status', 'Ref', 'Project', 'Type', "Link", 'Project Description', 'Open Date', 'Close Date', 'Days Left', 'Contact Information']
                final_df = pd.DataFrame(project_data, columns=final_header_list)

                output_path = os.path.join(base_dir, f"{CSV_FILE_NAME}")
                final_df.to_csv(output_path, index=False)
                print(f"Scraping complete for {CITY_NAME}. Data saved to {output_path}")
                print(final_df)
            else:
                print(f"No project detail data was collected for {CITY_NAME}.")

        except BrowserLost:
            raise
        except Exception as e:
            print(f"Error during main scraping process for {CITY_NAME}: {e}")

    except BrowserLost:
        raise  # no browser to go on with: main() ends the run
    except Exception as e:
        print(f"An error occurred during browser operation for {CITY_NAME}: {e}")
    finally:
        print("page should be safe here")
        pass


# --- Browser / proxy bandwidth settings ---
# Measured locally (2 portals, 18 tenders) through a byte-counting proxy:
#   fresh profile, old settings ........ 71.6 MB, ~92% of it Chrome's own background
#                                        downloads (optimization-guide models, component
#                                        updates, Safe Browsing lists), not Bonfire
#   reused profile, old settings ........ 9.6 MB
# Everything Chrome fetches goes through the paid proxy, so: keep the profile between
# runs (workflow cache), switch off Chrome's background downloads, and send hosts that
# don't need a Canadian residential IP around the proxy.
PROXY_HOST = 'geo.iproyal.com:12321'

# Only Bonfire (*.bonfirehub.ca) and the Cloudflare challenge need to come from the proxy IP.
PROXY_BYPASS_HOSTS = [
    "*.google.com", "*.googleapis.com", "*.googleusercontent.com", "*.gstatic.com",
    "*.gvt1.com", "*.gvt2.com", "*.google-analytics.com", "*.googletagmanager.com",
    "*.doubleclick.net", "*.pendo.io", "*.vidyard.com", "*.trackjs.com",
    "*.amazonaws.com", "assets.bonfirehub.com",
]

# Chrome features that download data in the background (not needed for scraping)
BANDWIDTH_FLAGS = [
    "--disable-component-update",
    "--disable-background-networking",
    "--safebrowsing-disable-auto-update",
    "--disable-features=OptimizationGuideModelDownloading,OptimizationHintsFetching,"
    "OptimizationTargetPrediction,OptimizationHints,Translate,MediaRouter,AutofillServerCommunication",
    "--disk-cache-size=104857600",  # cap the HTTP cache at 100 MB so the saved profile stays small
    "--password-store=basic",       # cookies stay readable when the profile moves between runners
]


def build_browser_options(user_data_dir, proxy_server=None):
    """Chrome options for the Bonfire scrape. proxy_server may embed user:pass (pydoll handles auth)."""
    options = ChromiumOptions()
    if not os.environ.get("NODRIVER_HEADLESS") == "True" and os.environ.get("DISPLAY", ":99"):
        options.add_argument('--display=:99')

    # Reuse the persisted profile: cookies (Cloudflare clearance) and cached Bonfire assets
    options.add_argument(f"--user-data-dir={user_data_dir}")

    current_time = int(time.time())
    number_last = random.randint(3, 10)
    options.browser_preferences = {
        'profile': {
            'last_engagement_time': str(current_time - (number_last * 60 * 60)),  # 3 hours ago
            'exited_cleanly': True,
            'exit_type': 'Normal',
            'password_manager_enabled': False
        },
        # Safe Browsing list updates were ~9 MB per run through the proxy
        'safebrowsing': {'enabled': False},
    }

    for flag in BANDWIDTH_FLAGS:
        options.add_argument(flag)

    if proxy_server:
        options.add_argument(f'--proxy-server={proxy_server}')
        options.add_argument(f'--proxy-bypass-list={";".join(PROXY_BYPASS_HOSTS)}')
    return options


async def enable_proxy_auth(browser, username, password, meter=None):
    """
    Answer the proxy's login prompt for the whole session.

    meter: optional TrafficMeter; every request passes through here (frames from other
    sites included), so this is where requests per host are counted.

    pydoll's built-in handling (credentials embedded in --proxy-server) pauses every
    request until the first login prompt but only releases the *first* paused request.
    That used to work because Chrome's own background traffic hit the proxy first; with
    that traffic now switched off/bypassed, page loads stayed paused and every Page.navigate
    timed out on CI. These handlers stay registered, so nothing is left paused.
    """
    await browser.enable_fetch_events(handle_auth_requests=True)

    async def release(event):
        if meter is not None:
            meter.count_request(event.get('params', {}).get('request', {}).get('url'))
        try:
            await browser.continue_request(event['params']['requestId'])
        except Exception as e:
            print(f"⚠️ Could not release paused request: {e}")

    async def answer_login(event):
        params = event['params']
        from_proxy = params.get('authChallenge', {}).get('source') == 'Proxy'
        try:
            await browser._execute_command(FetchCommands.continue_request_with_auth(
                params['requestId'],
                auth_challenge_response=(AuthChallengeResponseType.PROVIDE_CREDENTIALS if from_proxy
                                         else AuthChallengeResponseType.DEFAULT),
                proxy_username=username if from_proxy else None,
                proxy_password=password if from_proxy else None,
            ))
        except Exception as e:
            print(f"⚠️ Could not answer auth challenge: {e}")

    await browser.on(FetchEvent.REQUEST_PAUSED, release)
    await browser.on(FetchEvent.AUTH_REQUIRED, answer_login)


async def start_traffic_meter(tab, meter):
    """Count what the tab downloads per host. Measuring only: a failure here must not stop the scrape."""
    try:
        await tab.enable_network_events()
        await tab.on(NetworkEvent.REQUEST_WILL_BE_SENT, meter.on_request)
        await tab.on(NetworkEvent.RESPONSE_RECEIVED, meter.on_response)
        await tab.on(NetworkEvent.REQUEST_SERVED_FROM_CACHE, meter.on_served_from_cache)
        await tab.on(NetworkEvent.LOADING_FINISHED, meter.on_finished)
        await tab.on(NetworkEvent.LOADING_FAILED, meter.on_failed)
    except Exception as e:
        print(f"Traffic meter not started: {e}")


def iproyal_password(password, session_id):
    """IPRoyal reads the targeting options from the password: a Canadian IP, kept for 30 minutes per session id."""
    return f"{password}_country-ca_session-{session_id}_lifetime-30m_streaming-1"


class BrowserLost(Exception):
    """Chrome did not start again after a proxy session swap; the run cannot go on."""


class BrowserSession:
    """
    The Chrome the scrape runs in, and the IPRoyal session (exit IP) it goes out through.

    IPRoyal gives every session id in the password its own exit IP, and Cloudflare's
    check is tied to that IP. When a portal answers three detail pages in a row with the
    check, swap() moves the scrape to a new session id, so a new IP:

    - Chrome is closed and started again. Chrome keeps the proxy login, and its open
      connections to the proxy, for as long as it runs, so a running Chrome would never
      send the new password.
    - The profile keeps its caches and loses its cookies and site storage, exactly as
      between two runs (keep_only_caches). The new IP shows no Cloudflare cookie issued
      to the old one, and Bonfire's scripts and styles are not downloaded again.
    - The scraper keeps the listing and everything it has read in memory, and goes on
      in the new tab with the next page: the listing is not loaded again, and neither
      are the checked pages (each page is loaded once per run).

    Without a proxy there is no IP to change, so it never swaps.
    """

    def __init__(self, profile_dir, proxy_username=None, proxy_password=None, meter=None):
        self.profile_dir = Path(profile_dir)
        self.proxy_username = proxy_username
        self.proxy_password = proxy_password
        self.meter = meter
        self.browser = None
        self.tab = None
        self.session_id = None
        self.sessions_started = 0
        self._exit_stack = None

    @property
    def can_swap(self):
        return bool(self.proxy_username and self.proxy_password)

    def _new_session_id(self):
        while True:
            session_id = generate_session_id()
            if session_id != self.session_id:
                return session_id

    async def start(self):
        """Start Chrome on the saved profile, through a new proxy session when a proxy is set. Returns the tab."""
        proxy_server = None
        if self.can_swap:
            self.session_id = self._new_session_id()
            # No credentials in the URL: enable_proxy_auth() answers the login prompt instead
            proxy_server = f'http://{PROXY_HOST}'
        options = build_browser_options(self.profile_dir.resolve().as_posix(), proxy_server)
        stack, browser = contextlib.AsyncExitStack(), None
        try:
            # entered like "async with Chrome(...)", so close() shuts it down the same way
            browser = await stack.enter_async_context(Chrome(options=options))
            tab = await browser.start()
            if proxy_server:
                await enable_proxy_auth(browser, self.proxy_username,
                                        iproyal_password(self.proxy_password, self.session_id), self.meter)
            if self.meter is not None:
                await start_traffic_meter(tab, self.meter)
        except BaseException:
            await self._shut_down(stack, browser)
            raise
        self._exit_stack, self.browser, self.tab = stack, browser, tab
        self.sessions_started += 1
        if proxy_server and self.sessions_started > 1:
            print(f"[bonfire] proxy session {self.sessions_started} started (new exit IP)")
        return tab

    @staticmethod
    async def _shut_down(stack, browser):
        try:
            await stack.aclose()
        except Exception as e:
            print(f"Could not close the browser cleanly: {e}")
            # pydoll restores the Preferences file before it stops Chrome; when that fails,
            # stop it here, or a swap would start the next Chrome on a profile still in use
            if browser is not None:
                with contextlib.suppress(Exception):
                    await browser.stop()

    async def close(self):
        """Shut Chrome down. Never raises: what was read must still be saved."""
        stack, browser = self._exit_stack, self.browser
        self._exit_stack, self.browser, self.tab = None, None, None
        if stack is not None:
            await self._shut_down(stack, browser)

    async def swap(self, reason):
        """Go on through a new proxy session (a new exit IP). Raises BrowserLost if Chrome does not come back."""
        if not self.can_swap:
            return False
        print(f"[bonfire] {reason}: starting a new proxy session")
        await self.close()
        # Between two sessions as between two runs: caches stay, cookies and site storage go
        keep_only_caches(self.profile_dir)
        ensure_profile_dir(self.profile_dir)
        if self.meter is not None:
            self.meter.new_browser()
        await asyncio.sleep(random.uniform(2, 4))
        try:
            await self.start()
        except Exception as first:
            print(f"Chrome did not start on the new proxy session ({first}); trying once more")
            await asyncio.sleep(5)
            try:
                await self.start()
            except Exception as e:
                raise BrowserLost(f"Chrome did not start again after a proxy session swap: {e}") from e
        await asyncio.sleep(random.uniform(3, 5))
        return True


def print_run_report(budget):
    """Print what the run loaded and downloaded; also shown on the GitHub Actions run page."""
    lines = budget.report()
    print()
    print("--- Proxy usage report ---")
    for line in lines:
        print(line)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write("\n".join(["### Bonfire proxy usage", "", "```", *lines, "```", ""]))
        except OSError:
            pass


# Bonfire portals to scrape, in order
TENDER_CONFIGS = [
    {"base_url_env_key": "TENDER_BASE_PRYCE_URL", "csv_file_name": "bonfire_pyrce_with_links.csv", "city_name": "powell river"},
    {"base_url_env_key": "TENDER_BASE_UVIC_URL", "csv_file_name": "bonfire_uvic_with_links.csv", "city_name": "uvic"},
    {"base_url_env_key": "TENDER_BASE_BCTRANSIT_URL", "csv_file_name": "bonfire_bc_transit_with_links.csv", "city_name": "bctransit"},
    {"base_url_env_key": "TENDER_BASE_VIC_URL", "csv_file_name": "bonfire_victoria_with_links.csv", "city_name": "victoria"},
    {"base_url_env_key": "TENDER_BASE_SAANICH_URL", "csv_file_name": "bonfire_saanich_with_links.csv", "city_name": "saanich"},
    {"base_url_env_key": "TENDER_BASE_NORTHCOW_URL", "csv_file_name": "bonfire_north_cowichan_with_links.csv", "city_name": "north cowichan"},
    {"base_url_env_key": "TENDER_BASE_CVRD_URL", "csv_file_name": "bonfire_cvrd_with_links.csv", "city_name": "cvrd"},
    {"base_url_env_key": "TENDER_BASE_FNHA_URL", "csv_file_name": "bonfire_fnha_with_links.csv", "city_name": "fnha"},
    {"base_url_env_key": "TENDER_BASE_COURTENAY_URL", "csv_file_name": "bonfire_courtenay_with_links.csv", "city_name": "courtenay"},
    {"base_url_env_key": "TENDER_BASE_CENTRALSAANICH_URL", "csv_file_name": "bonfire_central_saanich_with_links.csv", "city_name": "central saanich"},
    {"base_url_env_key": "TENDER_BASE_FRASERHEALTH_URL", "csv_file_name": "bonfire_fraserhealth_with_links.csv", "city_name": "fraser health"},
    {"base_url_env_key": "TENDER_BASE_ICBC_URL", "csv_file_name": "bonfire_icbc_with_links.csv", "city_name": "icbc"},
    {"base_url_env_key": "TENDER_BASE_PHSA_URL", "csv_file_name": "bonfire_phsa_with_links.csv", "city_name": "phsa"},
    {"base_url_env_key": "TENDER_BASE_COMOX_URL", "csv_file_name": "bonfire_comox_with_links.csv", "city_name": "comox"},
    {"base_url_env_key": "TENDER_BASE_ISLANDHEALTH_URL", "csv_file_name": "bonfire_islandhealth_with_links.csv", "city_name": "victoria"},
    {"base_url_env_key": "TENDER_BASE_VIU_URL", "csv_file_name": "bonfire_viu_with_links.csv", "city_name": "victoria"},
]


async def main():
    load_dotenv()  # Load environment variables from .env file
    removed = keep_only_caches()
    if removed:
        print(f"Saved browser profile reduced to its caches ({removed} other entries removed).")
    ensure_profile_dir()

    scrape_window = _get_scrape_window()
    print(
        f"Scrape window (PST): {scrape_window['start_date_pst'] or 'UNBOUNDED'} .. "
        f"{scrape_window['end_date_pst'] or 'UNBOUNDED'} | "
        f"force_rescrape={scrape_window['force_rescrape']} | "
        f"ignore_budget={scrape_window['ignore_budget']}"
    )

    tender_configs = TENDER_CONFIGS

    proxy_username = os.getenv('IPROYAL_USERNAME')
    proxy_password = os.getenv('IPROYAL_PASSWORD')
    uses_proxy = bool(proxy_username and proxy_password)
    if uses_proxy:
        print(f"Using proxy {PROXY_HOST} for Bonfire/Cloudflare only; bypassing: {', '.join(PROXY_BYPASS_HOSTS)}")
    else:
        print("No proxy used")

    # Snapshot existing STATE_FILE before ProxyBudget mutates it, so we can match UTC/PST dates
    state_url_map = _load_state_url_map(STATE_FILE)
    observed_dates = {}

    # The local URL db, the swap rule and the traffic meter (lib/bonfire_budget.py)
    budget = ProxyBudget(STATE_FILE, bypass_patterns=PROXY_BYPASS_HOSTS, uses_proxy=uses_proxy)
    # Chrome and the proxy session; swapped for a new exit IP when a portal keeps being bot-checked
    session = BrowserSession(BUNDLE_DIR, proxy_username, proxy_password, budget.meter)

    print("--- Initializing Pydoll Browser ---")
    has_errors = False
    try:
        await session.start()
        await asyncio.sleep(5)
        for config_item in tender_configs:
            base_url = os.getenv(config_item['base_url_env_key'])
            if not base_url:
                print(f"Skipping {config_item['city_name']} - No URL found.")
                continue

            current_config = {
                "base_url": base_url,
                "csv_file_name": config_item['csv_file_name'],
                "city_name": config_item['city_name']
            }

            # session.tab: a swap on an earlier portal replaced the tab
            await fetch_single_tender(
                session.tab,
                current_config,
                budget,
                session=session,
                scrape_window=scrape_window,
                state_url_map=state_url_map,
                observed_dates=observed_dates,
            )
            # Short rest between different portals
            await asyncio.sleep(random.uniform(2, 5))

    except Exception as e:
        has_errors = True
        print(f"An error occurred during browser initialization or main loop: {e}")
    finally:
        await session.close()
        # Keep what was learned even when the run stops early, then say where the data went
        budget.finish()
        enrich_bonfire_state(STATE_FILE, observed_dates)
        print_run_report(budget)
        # The workflow saves this folder for the next run: the caches only (the URL db is committed in data/)
        try:
            keep_only_caches()
        except OSError as e:
            print(f"Could not tidy the browser profile: {e}")

    # if has_errors raise exception
    if has_errors:
        raise Exception("An error occurred during browser initialization or main loop.")


# Run the asynchronous main function
if __name__ == "__main__":
    asyncio.run(main())
