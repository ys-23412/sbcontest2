import asyncio
import os
import pandas as pd
from dotenv import load_dotenv
from bs4 import BeautifulSoup, NavigableString
import time
import random
import traceback
import re
import json
import shutil
import contextlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
import string

from pydoll.browser.chromium import Chrome
from pydoll.browser.options import ChromiumOptions
from pydoll.browser.tab import Tab
from pydoll.constants import ScrollPosition
from pydoll.protocol.fetch.events import FetchEvent
from pydoll.protocol.network.events import NetworkEvent
from pydoll.protocol.fetch.types import AuthChallengeResponseType
from pydoll.commands import FetchCommands

try:
    from dateutil import parser as dateutil_parser
except ImportError:
    dateutil_parser = None

from lib.bonfire_budget import ProxyBudget, looks_like_bot_check

BUNDLE_DIR = Path("./downloaded_bundles")
STATE_FILE = Path("./data/bonfire_state.json")
PROFILE_CACHE_FOLDERS = ("Cache", "Code Cache")

# User-entered dates are assumed PST (UTC-8); GitHub runners execute in UTC.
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

LOGIN_DISABLED = True


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except OSError:
            pass


def keep_only_caches(profile_dir=None):
    """Reduce the saved browser profile to Chrome's HTTP and code caches."""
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
    """Create the browser profile folder with placeholder Preferences files."""
    default_profile_dir = Path(profile_dir or BUNDLE_DIR) / "Default"
    default_profile_dir.mkdir(parents=True, exist_ok=True)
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
    Parse a date string or timestamp into a PST (UTC-8) calendar date.

    UTC/ISO timestamps and epoch numbers are shifted from UTC into PST.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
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

    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is not None:
            return dt.astimezone(PST).date()
        return dt.replace(tzinfo=default_tz).astimezone(PST).date()
    except ValueError:
        pass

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
    """Read PST/UTC date range and force-rescrape/ignore-budget options from env."""
    force_rescrape = _is_truthy_env("FORCE_RESCRAPE")
    ignore_budget = force_rescrape or _is_truthy_env("IGNORE_BUDGET")

    start_pst = _parse_date_pst(os.getenv("SCRAPE_START_DATE"), default_tz=PST)
    if start_pst is None:
        start_pst = _parse_date_pst(os.getenv("SCRAPE_START_UTC"), default_tz=timezone.utc)

    end_pst = _parse_date_pst(os.getenv("SCRAPE_END_DATE"), default_tz=PST)
    if end_pst is None:
        end_pst = _parse_date_pst(os.getenv("SCRAPE_END_UTC"), default_tz=timezone.utc)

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
    """Locate the {url: entry} dict inside data/bonfire_state.json without hardcoding its wrapper key."""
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
    if start_date_pst is None or end_date_pst is None:
        return True
    for candidate_date in _iter_entry_dates_pst(state_entry, saved, row):
        if start_date_pst <= candidate_date <= end_date_pst:
            return True
    return False


def enrich_bonfire_state(state_file, observed_dates):
    """
    Optionally attach/update open_date and/or close_date on URL entries in STATE_FILE
    after budget.finish() writes lib/bonfire_budget.py's state.
    """
    if not observed_dates:
        return 0
    path = Path(state_file)
    if not path.is_file():
        return 0
    try:
        state_data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"Could not read {state_file} to update open/close dates: {e}")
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


def generate_session_id(length=8):
    characters = string.ascii_letters + string.digits
    return ''.join(random.choices(characters, k=length))


def get_tag_on_details_page(soup, labelText="Project Description:"):
    """Finds a label tag (<b>) and extracts the text that follows it."""
    stripped_labelText = labelText.strip()
    found_b_tag = soup.find(lambda tag: tag.name == 'b' and tag.get_text(strip=True).startswith(stripped_labelText))
    if not found_b_tag:
        return ""

    description_div = found_b_tag.find_next_sibling('div')
    if description_div:
        return description_div.get_text(strip=True)

    project_text = ""
    parent_element = found_b_tag.parent
    if parent_element:
        parent_full_text = parent_element.get_text(strip=True)
        b_tag_actual_text = found_b_tag.get_text(strip=True)
        if parent_full_text.startswith(b_tag_actual_text):
            project_text = parent_full_text[len(b_tag_actual_text):].strip()
        elif parent_full_text.startswith(stripped_labelText):
            project_text = parent_full_text[len(stripped_labelText):].strip()

    if not project_text:
        next_sibling = found_b_tag.next_sibling
        if next_sibling:
            if isinstance(next_sibling, NavigableString) and next_sibling.string:
                project_text = next_sibling.string.strip()
            elif hasattr(next_sibling, 'get_text'):
                project_text = next_sibling.get_text(strip=True)

    return project_text or ""


def tender_row(row, full_link, saved=None):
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
    global LOGIN_DISABLED
    BASE_URL = config['base_url']
    CSV_FILE_NAME = config['csv_file_name']
    CITY_NAME = config['city_name']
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
    os.makedirs(base_dir, exist_ok=True)

    print(f"\n--- Starting fetch for {CITY_NAME.capitalize()} tenders ---")

    try:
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
        except Exception:
            login_element = None
            register_element = None
        try:
            euna_supplier_network = await tab.query('//*[text()="My Euna Supplier Network]"', timeout=5, raise_exc=False)
        except Exception:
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
                        await tab.go_to(f"{initial_url}/login")
                        print(f"Current page is login for {CITY_NAME}, proceeding with login...")
                        email_input = await tab.find(tag_name="input", type="email", timeout=10)
                        await email_input.type_text(EMAIL, humanize=True)
                        submit_btn = await tab.find(tag_name="button", type="submit", timeout=5)
                        await submit_btn.click()
                        await asyncio.sleep(6)
                        pass_input = await tab.find(tag_name="input", type="password", timeout=10)
                        await pass_input.type_text(PASSWORD, humanize=True)
                        submit_btn_pass = await tab.find(tag_name="button", type="submit", timeout=5)
                        await submit_btn_pass.click()
                        LOGIN_DISABLED = True
                else:
                    print(f"The current page for {CITY_NAME} is not a login page (or 'login' is not in the URL). Assuming already logged in or direct access.")
            except Exception:
                traceback.print_exc()
                LOGIN_DISABLED = True
                await tab.go_to(initial_url)
                print(f"Failed to login for {CITY_NAME}. Skipping.")

            await asyncio.sleep(random.uniform(4, 5))
            page_source = await tab.page_source()

            # Note bot checks, stay on the page, and wait briefly if table markup isn't present yet.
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
                table_wrapper = dataTables_scroll_soup.find('div', id=lambda x: x and x.endswith('_wrapper'))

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

            all_rows_data = []
            body_table_soup = dataTables_scroll_soup.find('div', class_='dataTables_scrollBody')
            if body_table_soup:
                tbody = body_table_soup.find('tbody')
                if tbody:
                    for row_tr in tbody.find_all('tr'):
                        cells_td = row_tr.find_all('td')
                        row_data = [cell.get_text(separator=' ', strip=True) for cell in cells_td]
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
                exclude_pattern = 'closed|cancelled|awarded'
                content_df = content_df[~content_df['Status'].str.contains(exclude_pattern, case=False, na=False)]
                print(f"Filtered DataFrame: {len(content_df)} active opportunities remaining.")

            # --- 3. Scrape Detail Pages ---
            project_data = []
            portal_loads = 0
            for index, row in content_df.iterrows():
                action_link = row["Action Link"]
                if not action_link:
                    print(f"No Action Link found for row {index} in {CITY_NAME}.")
                    continue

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
                    matches_forced_window = _tender_matches_date_window(
                        state_entry, saved, row, start_date_pst, end_date_pst
                    )

                if saved and not (force_rescrape and matches_forced_window):
                    budget.counts['reused'] += 1
                    project_data.append(tender_row(row, full_link, saved))
                    continue

                if not ignore_budget and not budget.may_load(full_link, PORTAL):
                    budget.counts['skipped'] += 1
                    project_data.append(tender_row(row, full_link))
                    continue

                if force_rescrape and (matches_forced_window or not saved):
                    print(
                        f"Force scraping {full_link} (ignoring budget/backoff; "
                        f"PST window {start_date_pst or 'ANY'}..{end_date_pst or 'ANY'})."
                    )

                if session is not None and session.can_swap and budget.gate.wants_new_session(PORTAL):
                    await session.swap(f"{PORTAL}: {budget.gate.checks_in_a_row[PORTAL]} bot checks in a row")
                    budget.gate.new_session(PORTAL)
                    tab = session.tab
                    portal_loads = 0

                print(f"({index + 1}/{len(content_df)}) Navigating to detail page for {CITY_NAME}: {full_link}")
                bytes_before_page = budget.meter.proxied_bytes

                try:
                    if portal_loads < 2:
                        time_to_wait_captcha = 15
                        portal_loads += 1
                        async with tab.expect_cloudflare_turnstile(time_to_wait_captcha=time_to_wait_captcha):
                            await tab.go_to(full_link)
                    else:
                        portal_loads += 1
                        await tab.go_to(full_link)
                        await asyncio.sleep(random.uniform(3, 4))

                    new_page_source = await tab.page_source()
                    saw_bot_check = looks_like_bot_check(new_page_source)
                    if saw_bot_check:
                        print(f"Bot check detected on tender page for {CITY_NAME}: {full_link} — staying on page and attempting to scrape.")
                        if not _has_tender_markers(new_page_source):
                            await asyncio.sleep(random.uniform(4, 6))
                            new_page_source = await tab.page_source()

                    with open(f"{base_dir}/{CITY_NAME}_tender_scrap_{index}.html", "w", encoding='utf-8', errors='ignore') as f:
                        f.write(new_page_source)

                    screenshot_path = f"{base_dir}/{CITY_NAME}_tender_{index}.png"
                    await tab.take_screenshot(path=screenshot_path)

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

                    # Mechanism 2: div-based projectDetailContainer
                    project_container = detail_soup.find('div', class_='projectDetailContainer')
                    if project_container:
                        div_data = {}
                        sections = project_container.find_all('div', class_='modalSection projectDetailSection')
                        for section in sections:
                            b_tag = section.find('b')
                            if b_tag:
                                key = b_tag.get_text(strip=True).rstrip(':')
                                full_text = section.get_text(separator=' ', strip=True)
                                b_text = b_tag.get_text(separator=' ', strip=True)
                                div_data[key] = full_text.replace(b_text, '', 1).strip()

                        if not type_text: type_text = div_data.get('Type')
                        if not project_description: project_description = div_data.get('Project Description')
                        if not open_date: open_date = div_data.get('Open Date')
                        if not close_date: close_date = div_data.get('Close Date')
                        if not days_left: days_left = div_data.get('Days Left')
                        if not contact_information: contact_information = div_data.get('Contact Information')

                        if not status_val: status_val = div_data.get('Status')
                        if not ref_val: ref_val = div_data.get('Ref. #')
                        if not project_val: project_val = div_data.get('Project')

                    open_date_from_fields = open_date

                    # Mechanism 3: fallback for open_date
                    open_date_element = None
                    if not open_date:
                        open_date_element = detail_soup.find(string=lambda text: text and "Open Date" in text)
                        print("scanned for open_date_element", open_date_element)
                        if open_date_element:
                            parent_text = open_date_element.parent.get_text(strip=True)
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

                    if not open_date and (not still_bot_check or has_tender_structure):
                        date_pattern = r"(\b\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}\b|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{1,2}(?:st|nd|rd|th)?,? \d{4}(?:,?\s+\d{1,2}:\d{2}(?::\d{2})?\s*[AP]M\s*[A-Z]{1,5})?\b)"
                        all_matches = re.findall(date_pattern, new_page_source, re.IGNORECASE)
                        if all_matches:
                            first_raw_date = all_matches[0]
                            print(f"Found raw text date match: {first_raw_date}")
                            if len(first_raw_date) > 5:
                                open_date = first_raw_date
                                print(f"Successfully parsed fallback date: {open_date}")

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
                    budget.store.record_visit(full_link)
                    budget.gate.record(PORTAL, got_tender=False)
                    budget.counts['no_tender'] += 1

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
        raise
    except Exception as e:
        print(f"An error occurred during browser operation for {CITY_NAME}: {e}")
    finally:
        print("page should be safe here")


PROXY_HOST = 'geo.iproyal.com:12321'

PROXY_BYPASS_HOSTS = [
    "*.google.com", "*.googleapis.com", "*.googleusercontent.com", "*.gstatic.com",
    "*.gvt1.com", "*.gvt2.com", "*.google-analytics.com", "*.googletagmanager.com",
    "*.doubleclick.net", "*.pendo.io", "*.vidyard.com", "*.trackjs.com",
    "*.amazonaws.com", "assets.bonfirehub.com",
]

BANDWIDTH_FLAGS = [
    "--disable-component-update",
    "--disable-background-networking",
    "--safebrowsing-disable-auto-update",
    "--disable-features=OptimizationGuideModelDownloading,OptimizationHintsFetching,"
    "OptimizationTargetPrediction,OptimizationHints,Translate,MediaRouter,AutofillServerCommunication",
    "--disk-cache-size=104857600",
    "--password-store=basic",
]


def build_browser_options(user_data_dir, proxy_server=None):
    options = ChromiumOptions()
    if not os.environ.get("NODRIVER_HEADLESS") == "True" and os.environ.get("DISPLAY", ":99"):
        options.add_argument('--display=:99')
    options.add_argument(f"--user-data-dir={user_data_dir}")

    current_time = int(time.time())
    number_last = random.randint(3, 10)
    options.browser_preferences = {
        'profile': {
            'last_engagement_time': str(current_time - (number_last * 60 * 60)),
            'exited_cleanly': True,
            'exit_type': 'Normal',
            'password_manager_enabled': False
        },
        'safebrowsing': {'enabled': False},
    }

    for flag in BANDWIDTH_FLAGS:
        options.add_argument(flag)

    if proxy_server:
        options.add_argument(f'--proxy-server={proxy_server}')
        options.add_argument(f'--proxy-bypass-list={";".join(PROXY_BYPASS_HOSTS)}')
    return options


async def enable_proxy_auth(browser, username, password, meter=None):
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
    return f"{password}_country-ca_session-{session_id}_lifetime-30m_streaming-1"


class BrowserLost(Exception):
    """Chrome did not start again after a proxy session swap; the run cannot go on."""


class BrowserSession:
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
        proxy_server = None
        if self.can_swap:
            self.session_id = self._new_session_id()
            proxy_server = f'http://{PROXY_HOST}'
        options = build_browser_options(self.profile_dir.resolve().as_posix(), proxy_server)
        stack, browser = contextlib.AsyncExitStack(), None
        try:
            browser = await stack.enter_async_context(Chrome(options=options))
            tab = await browser.start()
            if proxy_server:
                await enable_proxy_auth(
                    browser,
                    self.proxy_username,
                    iproyal_password(self.proxy_password, self.session_id),
                    self.meter,
                )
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
            if browser is not None:
                with contextlib.suppress(Exception):
                    await browser.stop()

    async def close(self):
        stack, browser = self._exit_stack, self.browser
        self._exit_stack, self.browser, self.tab = None, None, None
        if stack is not None:
            await self._shut_down(stack, browser)

    async def swap(self, reason):
        if not self.can_swap:
            return False
        print(f"[bonfire] {reason}: starting a new proxy session")
        await self.close()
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
    lines = budget.report()
    print()
    print("--- Proxy usage report ---")
    for line in lines:
        print(line)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write("\n".join(["### Bonfire rescrape proxy usage", "", "```", *lines, "```", ""]))
        except OSError:
            pass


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
    from lib.step_summary import append_summary_section, status_badge

    load_dotenv()
    removed = keep_only_caches()
    if removed:
        print(f"Saved browser profile reduced to its caches ({removed} other entries removed).")
    ensure_profile_dir()
    base_dir = os.getenv('BASE_DIR', "screenshots_output")

    scrape_window = _get_scrape_window()
    print(
        f"Scrape window (PST): {scrape_window['start_date_pst'] or 'UNBOUNDED'} .. "
        f"{scrape_window['end_date_pst'] or 'UNBOUNDED'} | "
        f"force_rescrape={scrape_window['force_rescrape']} | "
        f"ignore_budget={scrape_window['ignore_budget']}"
    )

    proxy_username = os.getenv('IPROYAL_USERNAME')
    proxy_password = os.getenv('IPROYAL_PASSWORD')
    uses_proxy = bool(proxy_username and proxy_password)
    if uses_proxy:
        print(f"Using proxy {PROXY_HOST} for Bonfire/Cloudflare only; bypassing: {', '.join(PROXY_BYPASS_HOSTS)}")
    else:
        print("No proxy used")

    state_url_map = _load_state_url_map(STATE_FILE)
    observed_dates = {}

    budget = ProxyBudget(STATE_FILE, bypass_patterns=PROXY_BYPASS_HOSTS, uses_proxy=uses_proxy)
    session = BrowserSession(BUNDLE_DIR, proxy_username, proxy_password, budget.meter)

    portal_rows = []
    for cfg in TENDER_CONFIGS:
        label = cfg["base_url_env_key"].replace("TENDER_BASE_", "").replace("_URL", "")
        portal_rows.append([
            f"{label} ({cfg['city_name']})",
            f"`{cfg['csv_file_name']}`",
            "—",
            "—",
            "—",
            "—",
            "—",
            "⏭️ Not reached",
        ])

    print("--- Initializing Pydoll Browser ---")
    has_errors = False
    error_message = ""
    try:
        await session.start()
        await asyncio.sleep(5)
        for idx, config_item in enumerate(TENDER_CONFIGS):
            label = config_item["base_url_env_key"].replace("TENDER_BASE_", "").replace("_URL", "")
            portal_title = f"{label} ({config_item['city_name']})"
            csv_name = config_item["csv_file_name"]
            base_url = os.getenv(config_item['base_url_env_key'])
            if not base_url:
                print(f"Skipping {config_item['city_name']} - No URL found.")
                portal_rows[idx] = [portal_title, f"`{csv_name}`", "—", 0, 0, 0, 0, "⏭️ No URL configured"]
                continue

            current_config = {
                "base_url": base_url,
                "csv_file_name": csv_name,
                "city_name": config_item['city_name']
            }

            before = dict(budget.counts)
            await fetch_single_tender(
                session.tab,
                current_config,
                budget,
                session=session,
                scrape_window=scrape_window,
                state_url_map=state_url_map,
                observed_dates=observed_dates,
            )

            d_loaded = budget.counts["loaded"] - before.get("loaded", 0)
            d_reused = budget.counts["reused"] - before.get("reused", 0)
            d_bot = budget.counts["bot_check"] - before.get("bot_check", 0)
            d_skipped = (budget.counts["skipped"] - before.get("skipped", 0)) + (
                budget.counts["no_tender"] - before.get("no_tender", 0)
            )
            d_listing_bot = budget.counts["listing_bot_check"] - before.get("listing_bot_check", 0)

            csv_path = os.path.join(base_dir, csv_name)
            csv_count = 0
            if os.path.exists(csv_path):
                try:
                    csv_count = len(pd.read_csv(csv_path))
                except Exception:
                    csv_count = 0

            if d_listing_bot > 0:
                p_status = "🚫 Listing bot-checked"
            elif d_bot > 0 and d_loaded == 0:
                p_status = "⚠️ Detail bot-checked"
            elif csv_count > 0:
                p_status = "✅ Rescraped" if d_bot == 0 else "⚠️ Partial (some bot-checked)"
            else:
                p_status = "💤 No active tenders"

            portal_rows[idx] = [
                portal_title,
                f"`{csv_name}`",
                csv_count,
                d_loaded,
                d_reused,
                d_bot,
                d_skipped,
                p_status,
            ]
            await asyncio.sleep(random.uniform(2, 5))

    except Exception as e:
        has_errors = True
        error_message = str(e)
        print(f"An error occurred during browser initialization or main loop: {e}")
    finally:
        await session.close()
        budget.finish()
        enrich_bonfire_state(STATE_FILE, observed_dates)
        csvs_written = sum(1 for row in portal_rows if isinstance(row[2], int) and row[2] > 0)
        bullets = [
            ("Status", status_badge("failure" if has_errors else "success")),
            (
                "PST Date Range",
                f"`{scrape_window['start_date_pst'] or 'UNBOUNDED'}` to `{scrape_window['end_date_pst'] or 'UNBOUNDED'}`",
            ),
            ("Force Rescrape", f"`{scrape_window['force_rescrape']}`"),
            ("Portal CSVs Written", csvs_written),
            ("Detail Pages", f"{budget.counts['loaded']} loaded, {budget.counts['reused']} reused, {budget.counts['bot_check']} bot-checked, {budget.counts['skipped']} backoff-skipped"),
        ]
        if error_message:
            bullets.append(("Error", error_message[:200]))
        append_summary_section(
            "Bonfire Rescrape Portal Scans",
            bullets=bullets,
            table_headers=["Portal", "CSV File", "CSV Rows", "Loaded", "Reused", "Bot-Checked", "Skipped/Failed", "Status"],
            table_rows=portal_rows,
        )
        print_run_report(budget)
        try:
            keep_only_caches()
        except OSError as e:
            print(f"Could not tidy the browser profile: {e}")

    if has_errors:
        raise Exception("An error occurred during browser initialization or main loop.")


if __name__ == "__main__":
    asyncio.run(main())
