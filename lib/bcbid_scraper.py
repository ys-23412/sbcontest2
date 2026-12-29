import asyncio
import os
import time
import lxml
import re
import pandas as pd
import random
import json
import sys
from io import StringIO
from pydoll.browser.chromium import Chrome
from pydoll.browser.options import ChromiumOptions
from pydoll.browser.tab import Tab
from pydoll.constants import Key
from pydoll.constants import By
from pydoll.constants import ScrollPosition
from pydoll.exceptions import FailedToStartBrowser
from lib.utils import find_bcbid_city_match, load_city_mapping, regional_districts, target_organizations, \
scan_text_for_cities, clean_technical_noise, DEFAULT_CITY
from lib.bcbid_resilience import (
    ProxyAttempt,
    build_proxy_attempts,
    env_int,
    is_proxy_failure,
)
from lib.step_summary import append_summary_section, format_markdown_table, status_badge
from datetime import datetime, timedelta


sys.stdout.reconfigure(encoding="utf-8")
FILE_DIR = "screenshots"

MAX_ATTEMPTS = max(1, env_int("BCBID_MAX_ATTEMPTS", 3))
ATTEMPT_PAUSE_SECONDS = float(os.getenv("BCBID_ATTEMPT_PAUSE") or 5)
# Only the final failed attempt should page Discord; retries are expected.
SEND_BLOCK_ALERT = True


def get_browser_options(headless=None, proxy_url=None):
    """
    Returns a configured ChromiumOptions object.

    headless: None keeps pydoll's default (headful).
    proxy_url: the proxy of *this* attempt (Squid or an open proxy) or None
               for a direct connection. BC Bid used to always use PROXY_URL,
               so a dead proxy killed every run.

    The browser's own identity is left alone: no fingerprint profile, no
    User-Agent or language override (see lib/bcbid_resilience.py).
    """
    options = ChromiumOptions()
    current_time = int(time.time())
    number_last = random.randint(3, 10)
    options.browser_preferences = {
        'profile': {
            'last_engagement_time': str(current_time - (number_last * 60 * 60)),  # 3 hours ago
            'exited_cleanly': True,
            'exit_type': 'Normal',
        },
        'safebrowsing': {'enabled': True},
    }

    if os.environ.get("NODRIVER_HEADLESS") == "True":
        headless = True
    if headless is not None:
        options.headless = headless

    if proxy_url:
        # May be http://user:pass@host:port. pydoll takes the credentials off
        # the Chrome command line and answers the proxy login itself.
        options.add_argument(f'--proxy-server={proxy_url}')

    options.browser_preferences = {
        'profile': {'exit_type': 'Normal'},
        'credentials_enable_service': False,
        'profile.password_manager_enabled': False
    }
    return options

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
        await tab.mouse.move(x, y, humanize=False) # Skip humanize for micro pixel shifts
        
        # await tab.mouse.click() # Actually execute the click!
        
        # Sometime double click fast, sometimes pause
        await asyncio.sleep(random.uniform(0.05, 0.4))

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

async def navigate_to_opportunities(tab: Tab):
    """
    Attempts to find the Opportunities link using XPath via the FindElementsMixin.
    Logic: 1. Search by Text -> 2. Search by relative href fallback.
    """
    print("Searching for 'Opportunities' link...")
    
    # 1. Attempt to find by Text using XPath
    # Using normalize-space() to handle potential whitespace in the link text
    xpath_by_text = "//a[normalize-space()='Opportunities']"
    
    # We use raise_exc=False so the script doesn't crash if the first attempt fails
    opps_link = await tab.query(xpath_by_text, raise_exc=False)

    # 2. Fallback: Search by relative href using XPath
    if not opps_link:
        print("Text-based search failed. Attempting fallback via href XPath...")
        xpath_fallback = "//a[@href='/page.aspx/en/rfp/request_browse_public']"
        opps_link = await tab.query(xpath_fallback, raise_exc=False)

    if opps_link:
        print("Link found. Clicking...")
        # if directory exists
        if not os.path.exists(FILE_DIR):
            # remove directory
            os.mkdir(FILE_DIR)
        await opps_link.click()
        await asyncio.sleep(3)
        await tab.take_screenshot(f'{FILE_DIR}/trying_to_login.png', quality=90, beyond_viewport=True)
        await asyncio.sleep(4)  # Wait for portal redirection
        # wait for page to load
        selector = "//h1[contains(@class, 'maintitle') and contains(text(), 'Opportunities')]"
        
        try:
            await tab.scroll.by(ScrollPosition.DOWN, 500, humanize=True)
            await tab.query(selector, timeout=40000)
            print("Found the Opportunities header!")
        except Exception as e:
            print(f"Timed out waiting for text: {e}")
        # take a screenshot
        await tab.take_screenshot(f'{FILE_DIR}/after_login.png', quality=90, beyond_viewport=True)
        # try:
        #     submit_button = await tab.find(id='submit-btn')
        #     await submit_button.click()
        # except Exception as e:
        #     print(f"Error clicking submit button: {e}")
    else:
        print("Error: Could not locate Opportunities link using text or href XPaths.")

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
            print(f"Action {i} failed: {e}")
            await tab.take_screenshot(f'{FILE_DIR}/action_error_{i}.png')
            
    return False

class BrowserCheckBlocked(Exception):
    """BC Bid's "Browser check" (reCAPTCHA) page refused this browser."""


# How long to give BC Bid's check page to let us through before calling it a block
BROWSER_CHECK_WAIT_SECONDS = env_int("BCBID_BROWSER_CHECK_WAIT", 30)


def looks_like_browser_check(page_source: str) -> bool:
    """True when the HTML is BC Bid's /bas/browser_check page rather than the page we asked for."""
    if not page_source:
        return False
    return bool(
        re.search(r'<h1[^>]*class="[^"]*maintitle[^"]*"[^>]*>\s*Browser check', page_source, re.IGNORECASE)
        or re.search(r'<title[^>]*>\s*Browser check', page_source, re.IGNORECASE)
    )


def browser_check_rejected(page_source: str) -> bool:
    """True when the check page says the captcha answer was refused."""
    return bool(page_source) and "wrong captcha answer" in page_source.lower()


async def humanize_browser_check(tab: Tab):
    """
    pydoll v3's contribution to reCAPTCHA v3: real, humanized mouse/scroll input
    while Google scores the session. reCAPTCHA v3 has no puzzle to click; pydoll
    documents that its captcha helper is Turnstile-only, but its human-like
    interactions are what behavioural challenges score.
    """
    if getattr(tab, "mouse", None) is None:  # offline fake tabs in tests
        return
    action = random.choice((action_wide_mouse_sweep, action_hesitant_scroll, action_reading_pause))
    try:
        await action(tab)
    except Exception as exc:
        print(f"Browser-check humanized action failed: {exc}")


async def stop_if_browser_check(tab: Tab, selector: str, context: str) -> bool:
    """
    Call when the expected element (selector) has not shown up.

    - Not on the browser-check page: returns False and the caller carries on as before.
    - On the check page: waits (without reloading, which only triggers another check) for
      BC Bid to let the browser through, using pydoll's humanized interactions while the
      invisible reCAPTCHA v3 scores us. Returns True if the expected element appears.
    - Still on the check page after BROWSER_CHECK_WAIT_SECONDS, or the page reports a
      wrong captcha answer: saves a screenshot and the HTML, alerts Discord and raises
      BrowserCheckBlocked so the run stops and fails (or the runner rotates the IP).
    """
    page_source = await tab.page_source()
    if not looks_like_browser_check(page_source):
        return False

    print(f"BC Bid is showing its 'Browser check' page ({context}). Waiting up to {BROWSER_CHECK_WAIT_SECONDS}s "
          f"for pydoll's humanized reCAPTCHA v3 handling...")
    waited = 0
    while waited < BROWSER_CHECK_WAIT_SECONDS and not browser_check_rejected(page_source):
        await asyncio.sleep(3)
        waited += 3
        if await tab.query(selector, timeout=1, raise_exc=False):
            print("Browser check passed; continuing.")
            return True
        page_source = await tab.page_source()
        if not looks_like_browser_check(page_source):
            return False
        await humanize_browser_check(tab)

    reason = "wrong captcha answer" if browser_check_rejected(page_source) else f"still on the check page after {waited}s"
    message = f"BC Bid scraper blocked by BC Bid's browser check ({context}): {reason}."
    print(f"::error title=BC Bid browser check::{message}")
    try:
        os.makedirs(FILE_DIR, exist_ok=True)
        with open(f'{FILE_DIR}/browser_check_blocked.html', 'w', encoding='utf-8') as f:
            f.write(page_source)
        await tab.take_screenshot(f'{FILE_DIR}/browser_check_blocked.png', quality=90, beyond_viewport=True)
    except Exception as e:
        print(f"Could not save browser check evidence: {e}")

    blocked = BrowserCheckBlocked(message)
    blocked.alerted = False
    if SEND_BLOCK_ALERT:
        try:
            from lib.discord import send_discord_message
            send_discord_message(f"🚫 {message} @grandfleet", os.getenv('DISCORD_WEBHOOK_URL'))
            blocked.alerted = True
        except Exception as e:
            print(f"Could not send Discord alert: {e}")
    raise blocked


def chunk_list(lst, n=3):
    """Splits a list into n roughly equal parts, skipping empty chunks."""
    if not lst:
        return []
    n = min(n, len(lst))  # Ensure we don't create empty slices if len < n
    k, m = divmod(len(lst), n)
    return [lst[i * k + min(i, m):(i + 1) * k + min(i + 1, m)] for i in range(n)]

async def scrape_attempt(attempt: ProxyAttempt):
    """Run one whole scrape in a fresh browser, optionally through `attempt`'s proxy."""
    opts = get_browser_options(proxy_url=attempt.proxy_url)
    print(f"Starting BC Bid browser: {attempt.describe()}")

    async with Chrome(options=opts) as browser:
        tab = await browser.start()

        # Do not call tab.apply_fingerprint() here: besides not being needed, it
        # re-enables Fetch without auth handling, which stops pydoll answering the
        # proxy login (every Squid navigation: ERR_INVALID_AUTH_CREDENTIALS).

        url = "https://bcbid.gov.bc.ca/page.aspx/en/rfp/request_browse_public"
        days_to_check = int(os.getenv('DAYS_TO_CHECK', 1))
        # Calculate consistent dates for both passes
        min_date = (datetime.now() - timedelta(days=days_to_check)).strftime('%Y-%m-%d')
        max_date = datetime.now().strftime('%Y-%m-%d')

        min_date = (datetime.now() - timedelta(days=days_to_check)).strftime('%Y-%m-%d')
        max_date = datetime.now().strftime('%Y-%m-%d')

        # -------------------------------------------------------------
        # Split target_organizations into 3 parts based on length
        # -------------------------------------------------------------
        n_val = random.randint(1, 3)
        org_chunks = chunk_list(target_organizations, n=n_val)
        print(f"Total target organizations: {len(target_organizations)} across {len(org_chunks)} batches:")
        for idx, chunk in enumerate(org_chunks, 1):
            print(f"  - Batch {idx}: {len(chunk)} organizations")

        # Build scan definitions
        scans = [
            {
                "name": "Region Scan",
                "input_id": "body_x_selRfpIdAreaLevelAreaNode_search",
                "values": regional_districts
            }
        ]

        for i, chunk in enumerate(org_chunks, 1):
            scans.append({
                "name": f"Organization Scan Part {i}",
                "input_id": "body_x_selBpmIdOrgaLevelOrgaNode_search", 
                "values": chunk
            })

        scan_stats = [
            {
                "name": s["name"],
                "targets": len(s["values"]),
                "confirmed": 0,
                "validation": "—",
                "pages": 0,
                "rows": 0,
                "status": "⏭️ Not reached",
                "notes": "",
            }
            for s in scans
        ]
        report = {
            "attempt": attempt.describe(),
            "min_date": min_date,
            "max_date": max_date,
            "org_count": len(target_organizations),
            "org_batches": len(org_chunks),
            "scans": scan_stats,
            "total_rows": 0,
            "unique_rows": 0,
            "detail_total": 0,
            "detail_visited": 0,
            "contacts_found": 0,
            "detail_errors": 0,
            "blocked_on_detail": False,
        }

        try:
            # if directory exists
            if not os.path.exists(FILE_DIR):
                # remove directory
                os.mkdir(FILE_DIR)
            global_all_table_htmls = []
            global_all_dfs = []
            print(f"Navigating to {url} to state...")
            await tab.go_to(url)
            for scan_index, scan in enumerate(scans):
                current_stat = scan_stats[scan_index]
                current_stat["status"] = "🔄 Running"
                print(f"\n========== Starting {scan['name']} ==========")

                await asyncio.sleep(random.uniform(2.0, 4.0))

                # Wait for page to load via header
                selector = "//h1[contains(@class, 'maintitle') and contains(text(), 'Opportunities')]"
                success = await perform_human_loop(tab, selector)

                if not success:
                    # Raises BrowserCheckBlocked (stops the run) if BC Bid's check page refuses us
                    try:
                        success = await stop_if_browser_check(tab, selector, scan['name'])
                    except BrowserCheckBlocked:
                        current_stat["status"] = "🚫 Browser check blocked"
                        raise

                if not success:
                    print("Target not found after actions. Forcing navigation/wait...")
                    recovered = False
                    try:
                        await tab.go_to(url)
                        await tab.query(selector, timeout=15)
                        await tab.take_screenshot(f'{FILE_DIR}/{scan["name"]}_recovery_success.png')
                        recovered = True
                    except Exception as e:
                        print(f"Final recovery failed: {e}")
                        if is_proxy_failure(e) and not global_all_dfs:
                            # Nothing collected and the connection is gone: let the
                            # runner retry on another proxy instead of "succeeding" empty.
                            current_stat["status"] = "❌ Connection failed"
                            current_stat["notes"] = str(e)[:120]
                            raise
                        await tab.take_screenshot(f'{FILE_DIR}/{scan["name"]}_final_timeout.png')
                    if not recovered:
                        # The reload may have landed on the check page
                        try:
                            await stop_if_browser_check(tab, selector, scan['name'])
                        except BrowserCheckBlocked:
                            current_stat["status"] = "🚫 Browser check blocked"
                            raise

                # 1. Set specific scan entity filters (Region or Organizations)
                try:
                    print(f"Setting text filters for {scan['name']}...")
                    control_id = scan['input_id'].replace('_search', '')
                    filter_search = await tab.find(scan['input_id'], timeout=15)

                    for value_tag in scan['values']:
                        # 1 attempt + 2 retry (2 attempts total)
                        for typing_try in range(3):
                            print(f"Typing: {value_tag}" + (" (retry)" if typing_try > 0 else ""))
                            
                            # Plain click and typing on purpose: the humanized versions
                            # broke the filter entry. Keep humanize off here.
                            await filter_search.click()
                            await filter_search.type_text(value_tag, humanize=False)
                            # api loading times, should be bigger
                            await asyncio.sleep(random.uniform(1, 1.3))
                            await tab.keyboard.press(Key.ENTER)
                            await asyncio.sleep(random.uniform(0.5, 0.7))

                            # Check if value_tag text now exists inside the dropdown values container
                            check_script = f"""
                                (() => {{
                                    const wrapper = document.querySelector('div[data-selector="{control_id}"] .values-container');
                                    return wrapper ? wrapper.innerText.toLowerCase().includes({json.dumps(value_tag.lower())}) : false;
                                }})()
                            """
                            res = await tab.execute_script(check_script, return_by_value=True, await_promise=True)
                            is_inserted = res.get('result', {}).get('result', {}).get('value', False)

                            if is_inserted:
                                print(f"✓ Confirmed: {value_tag}")
                                current_stat["confirmed"] += 1
                                break
                            
                            # If failed on first attempt, clear search box to prepare for the retry
                            if typing_try == 0:
                                print(f"⚠️ Value not found in tags, clearing and retrying: {value_tag}")
                                await tab.execute_script(f"""
                                    (() => {{
                                        const input = document.getElementById('{scan["input_id"]}');
                                        if (input) {{
                                            input.value = '';
                                            input.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                        }}
                                    }})()
                                """)
                                await asyncio.sleep(0.5)

                    await tab.keyboard.press(Key.ESCAPE)
                except Exception as e:
                    print(f"Error during {scan['name']} filtering: {e}")
                    current_stat["status"] = "❌ Filter error"
                    current_stat["notes"] = str(e)[:120]
                    break

                # 2. Set Dates filters (applied on top of current scan limits)
                try:
                    print("Setting date filters...")
                    await tab.execute_script(f"""
                        (() => {{
                            const minInput = document.getElementById('body_x_txtRfpBeginDate');
                            if (minInput) {{
                                minInput.value = '{min_date}';
                                minInput.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            }}

                            const datePickerDiv = document.getElementById('ui-datepicker-div');
                            if (datePickerDiv) {{
                                datePickerDiv.style.display = 'none';
                            }}
                        }})()
                    """)

                    await asyncio.sleep(5)

                    try:
                        search_button = await tab.find(id='body_x_prxFilterBar_x_cmdSearchBtn')
                        await search_button.click()
                    except Exception as e:
                        print(f"Error clicking search button: {e}")
                    
                    print(f"Set Issue Date filters: Min = {min_date}, Max = {max_date}")
                except Exception as e:
                    print(f"Error during date filtering: {e}")
                # ==========================================
                # FILTER VALIDATION CHECK
                # ==========================================
                print(f"Validating if {scan['name']} filters were successfully applied...")
                
                # Give the AJAX/DOM a moment to render the filter summary tags
                await asyncio.sleep(3) 

                # The summary data-id matches the input_id but without '_search'
                # e.g., 'body_x_selBpmIdOrgaLevelOrgaNode_search' -> 'body_x_selBpmIdOrgaLevelOrgaNode'
                summary_data_id = scan['input_id'].replace('_search', '')

                validation_script = f"""
                    (() => {{
                        const summaryUl = document.querySelector('ul.tag-summary[data-id="{summary_data_id}"]');
                        if (!summaryUl) return false;
                        
                        // If it has the 'hidden' class, it means no filters were applied for this category
                        if (summaryUl.classList.contains('hidden')) return false;
                        
                        // Ensure there is at least one active tag value rendered
                        return summaryUl.querySelectorAll('li.tag-value').length > 0;
                    }})()
                """
                
                validation_result = await tab.execute_script(validation_script, return_by_value=True, await_promise=True)
                
                try:
                    filters_applied = validation_result.get('result', {}).get('result', {}).get('value')
                except Exception as e:
                    print(f"Error parsing validation script result: {e}")
                    filters_applied = False

                if not filters_applied:
                    current_stat["validation"] = "❌ Failed"
                    current_stat["status"] = "⚠️ Validation failed"
                    current_stat["notes"] = "Filter tags did not appear"
                    print(f"⚠️ ERROR: Validation failed for {scan['name']}. The filter labels did not appear.")
                    # Take an error screenshot for debugging later
                    await tab.take_screenshot(f'{FILE_DIR}/{scan["name"].replace(" ", "_")}_validation_error.png', quality=90)
                    
                    # You can choose to skip to the next scan here, or continue anyway. 
                    # If you want to skip:
                    # break 
                    # If you want to just log it and continue as requested:
                    print("Continuing despite missing filter tags...")
                    from lib.discord import send_discord_message
                    discord_webhook_url = os.getenv('DISCORD_WEBHOOK_URL')
                    send_discord_message(f"BC Bid Scraper Failed to start the scan for {scan['name']} @grandfleet:", discord_webhook_url)
                    break
                else:
                    current_stat["validation"] = "✅ Passed"
                    print(f"[SUCCESS] Validation passed: {scan['name']} tags are visible in the summary.")
                # ==========================================
                # 3. Scrape current Tabular Data
                scan_rows = 0
                scan_pages = 0
                pagination_note = ""
                try:
                    print(f"Starting tabular data extraction for {scan['name']}...")
                    page = 1
                    max_pages = 10
                    
                    while page <= max_pages:
                        print(f"[{scan['name']}] Extracting data from page {page}...")
                        
                        try:
                            # Wait for AJAX table to fully load
                            await asyncio.sleep(8)
                            page_source = await tab.page_source()
                            
                            # Save the page source to an html page
                            with open(f'{FILE_DIR}/{scan["name"].replace(" ", "_")}_page_{page}.html', 'w', encoding='utf-8') as f:
                                f.write(page_source)
                                
                            dfs = pd.read_html(
                                    StringIO(page_source), 
                                    attrs={'id': 'body_x_grid_grd'}
                                )
                            df = dfs[0]

                            # Extract URLs
                            tree = lxml.html.fromstring(page_source)
                            rows = tree.xpath("//table[@id='body_x_grid_grd']//tr[td]")
                            
                            urls = []
                            for row in rows:
                                hrefs = row.xpath("./td[2]//a/@href")
                                if hrefs:
                                    urls.append(f"https://bcbid.gov.bc.ca{hrefs[0]}")
                                else:
                                    urls.append("")
                            
                            df['Opportunity Url'] = pd.Series(urls)
                            table_html = df.to_html(index=False)
                
                            global_all_table_htmls.append(table_html)
                            global_all_dfs.append(df)
                            scan_rows += len(df)
                            scan_pages += 1
                                
                            # Check pagination
                            scriptReturnResult = await tab.execute_script("""
                                (() => {
                                    const nextBtn = document.getElementById("body_x_grid_gridPagerBtnNextPage");
                                    if (!nextBtn) return true;
                                    const isClassDisabled = nextBtn.className.toLowerCase().includes('disabled');
                                    return isClassDisabled || nextBtn.disabled;
                                })()
                            """, return_by_value=True, await_promise=True)
                            print(f"Next button status: {scriptReturnResult}")

                            try:
                                is_disabled = scriptReturnResult.get('result', {}).get('result', {}).get('value')
                            except Exception as e:
                                print(f"Error checking if next button is disabled: {e}")
                                is_disabled = True
                            
                            if is_disabled:
                                print(f"Reached the last page for {scan['name']}.")
                                break
                                
                            print(f"Clicking 'Next' button to navigate to page {page + 1}...")
                            await tab.execute_script('document.getElementById("body_x_grid_gridPagerBtnNextPage").click()')
                            
                            page += 1
                            
                        except Exception as e:
                            print(f"Error encountered during pagination on page {page}: {e}")
                            pagination_note = str(e)[:120]
                            break

                    await tab.take_screenshot(f'{FILE_DIR}/{scan["name"].replace(" ", "_")}_last_page.png', quality=90, beyond_viewport=True)
                except Exception as e:
                    print(f"Error during tabular data extraction for {scan['name']}: {e}")
                    pagination_note = str(e)[:120]

                current_stat["pages"] = scan_pages
                current_stat["rows"] = scan_rows
                if scan_rows > 0:
                    current_stat["status"] = "✅ Success"
                    if pagination_note:
                        current_stat["notes"] = f"Stopped on page {scan_pages + 1}: {pagination_note}"
                elif "no tables found" in pagination_note.lower():
                    current_stat["status"] = "💤 0 rows"
                    current_stat["notes"] = "No matching opportunities table"
                elif pagination_note:
                    current_stat["status"] = "⚠️ Extraction error"
                    current_stat["notes"] = pagination_note
                else:
                    current_stat["status"] = "💤 0 rows"

                # make FILE_DIR if it doesnt exist
                if not os.path.exists(FILE_DIR):
                    os.mkdir(FILE_DIR)
                # Optional network events bundle save per scan
                await tab.save_bundle(f"{FILE_DIR}/bcbid_{scan['name'].replace(' ', '_')}.zip")

                # click the reset button to start the next scan
                # body_x_prxFilterBar_x_cmdRazBtn
                
                print(f"Clicking 'Reset' button...")

                if scan_index < len(scans) - 1:
                    try:
                        await tab.execute_script('document.getElementById("body_x_prxFilterBar_x_cmdRazBtn").click()')
                        # let reset happen
                        await asyncio.sleep(10)
                    except Exception as e:
                        print(f"Error clicking 'Reset' button: {e}")
                print(f"Scan {scan['name']} complete.")
                # save csv as temp with scan name combine global dfs
                if global_all_dfs:
                    df_temp = pd.concat(global_all_dfs, ignore_index=True)
                    df_temp.to_csv(f"{FILE_DIR}/{scan['name'].replace(' ', '_')}.csv", index=False)

            # --- END OF SCANS: Combine, Deduplicate and Save Phase ---
            print(f"\n========== Scans complete. Processing output... ==========")
            
            try:
                with open(f"{FILE_DIR}/bcbid.html", "w", encoding="utf-8") as f:
                    f.write("<html><head><meta charset='utf-8'></head><body>\n")
                    for idx, html_content in enumerate(global_all_table_htmls):
                        f.write(f"<h2>Table Page Extraction {idx + 1}</h2>\n")
                        f.write(html_content)
                        f.write("\n<hr>\n")
                    f.write("</body></html>\n")
                print(f"Successfully compiled all tables to 'bcbid.html'")
            except Exception as e:
                print(f"Failed to write combined HTML file: {e}")

            if global_all_dfs:
                try:
                    # Concatenate all DataFrames
                    final_df = pd.concat(global_all_dfs, ignore_index=True)
                    # final_df.dropna(how='all', inplace=True) 
                    
                    original_count = len(final_df)
                    # Drop duplicate URLs gathered from combining scans
                    final_df.drop_duplicates(subset=['Opportunity Url'], inplace=True, keep='first')
                    
                    report["total_rows"] = original_count
                    report["unique_rows"] = len(final_df)
                    print(f"Total rows extracted: {original_count}. Distinct unique rows after merge: {len(final_df)}")
                    
                    # Save DataFrames
                    final_df.to_csv(f"{FILE_DIR}/bid_recent_raw.csv", index=False, encoding='utf-8')
                    final_df.to_csv(f"{FILE_DIR}/bid_recent.csv", index=False, encoding='utf-8')
                    print("Successfully combined and saved merged data to CSVs.")
                except Exception as e:
                    print(f"Failed to concatenate or save CSV: {e}")
            else:
                print("No DataFrames were created across any scans. Skipping CSV generation.")


            # --- Deep Dive Link Extraction Phase ---
            csv_path = f"{FILE_DIR}/bid_recent.csv"
            
            if os.path.exists(csv_path):
                print(f"Found {csv_path}. Processing individual distinct opportunity URLs...")
                df = pd.read_csv(csv_path)
                report["detail_total"] = len(df)
                CITY_MAPPING = load_city_mapping('data/city.csv')
                
                for col in ['Name', 'Email', 'Phone', 'City']:
                    if col not in df.columns:
                        df[col] = ""

                blocked_error = None
                for index, row in df.iterrows():
                    try:
                        url = row.get('Opportunity Url')
                        if pd.isna(url) or not url:
                            continue

                        print(f"Navigating to {url}")
                        await tab.go_to(url)
                        report["detail_visited"] += 1
                        
                        await asyncio.sleep(random.uniform(1.5, 3.0))

                        selector = "//h2[contains(text(), 'RFx General Information')]"
                        success = await perform_human_loop(tab, selector, max_attempts=1)

                        if not success:
                            success = await stop_if_browser_check(tab, selector, f"detail page {url}")

                        if not success:
                            print(f"Warning: Could not definitively find general info tab on {url}")

                        page_source = await tab.page_source()
                        clean_text = re.sub(r'<[^>]+>', ' ', page_source)
                        clean_text = re.sub(r'\s+', ' ', clean_text)

                        email_match = re.search(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', clean_text)
                        email = email_match.group(0) if email_match else ""

                        name = ""
                        phone = ""
                        
                        if email:
                            report["contacts_found"] += 1
                            email_idx = clean_text.find(email)
                            start_idx = max(0, email_idx - 200)
                            end_idx = min(len(clean_text), email_idx + 200)
                            window = clean_text[start_idx:end_idx]

                            attention_match = re.search(r'Attention:\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)', window)
                            if attention_match:
                                name = attention_match.group(1).strip()
                            else:
                                pre_email_window = clean_text[max(0, email_idx - 80):email_idx]
                                name_match = re.search(r'\b([A-Z][a-z]+\s+[A-Z][a-z]+)\b', pre_email_window)
                                if name_match:
                                    name = name_match.group(1).strip()

                            phone_match = re.search(r'\(?\b\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b', window)
                            if phone_match:
                                phone = phone_match.group(0).strip()

                        row_dict = row.to_dict()
                        city = find_bcbid_city_match(row_dict, CITY_MAPPING)

                        if city.lower() == DEFAULT_CITY:
                            no_tags_clean_text = clean_technical_noise(clean_text)
                            deep_scan_city = scan_text_for_cities(no_tags_clean_text, CITY_MAPPING)
                            city = deep_scan_city

                        df.at[index, 'Email'] = email
                        df.at[index, 'Name'] = name
                        df.at[index, 'Phone'] = phone
                        df.at[index, 'City'] = city

                    except BrowserCheckBlocked as blocked:
                        # Stop visiting further pages; keep what was collected, then fail the run
                        report["blocked_on_detail"] = True
                        blocked_error = blocked
                        break
                    except Exception as e:
                        report["detail_errors"] += 1
                        print(f"Error processing {url}: {e}")

                df.to_csv(csv_path, index=False, encoding='utf-8')
                if blocked_error:
                    print(f"Saved partial contact details to {csv_path} before stopping.")
                    blocked_error.scan_report = report
                    raise blocked_error
                print(f"Successfully processed URLs and updated {csv_path} with Contact fields.")
            return report
        except Exception as exc:
            if not hasattr(exc, "scan_report"):
                exc.scan_report = report
            raise


def _write_bcbid_scraper_summary(
    *,
    succeeded: bool,
    attempt_rows: list[list],
    report: dict | None,
) -> None:
    bullets = [
        ("Status", status_badge("success" if succeeded else "failure")),
    ]
    extra_blocks = []

    if report:
        bullets.extend([
            ("Active Connection", f"`{report['attempt']}`"),
            ("Issue Date Window", f"`{report['min_date']}` to `{report['max_date']}`"),
            ("Target Organizations", f"{report['org_count']} across {report['org_batches']} batch(es)"),
            ("Rows Extracted Across Scans", f"{report['total_rows']} total -> **{report['unique_rows']}** unique opportunities"),
            (
                "Deep-Dive Detail Pages",
                f"{report['detail_visited']}/{report['detail_total']} visited, "
                f"**{report['contacts_found']}** contacts found"
                + (f", {report['detail_errors']} errors" if report["detail_errors"] else "")
                + (" (stopped by browser check)" if report["blocked_on_detail"] else ""),
            ),
        ])
        scan_table_rows = [
            [
                s["name"],
                f"{s['confirmed']}/{s['targets']}",
                s["validation"],
                s["pages"],
                s["rows"],
                s["status"],
                s["notes"] or "—",
            ]
            for s in report.get("scans", [])
        ]
        if scan_table_rows:
            extra_blocks.append(
                "#### Scan Breakdown\n\n"
                + format_markdown_table(
                    ["Scan", "Filters Confirmed", "Validation", "Pages", "Rows", "Status", "Notes"],
                    scan_table_rows,
                )
            )

    if attempt_rows:
        extra_blocks.append(
            "#### Connection Attempts\n\n"
            + format_markdown_table(
                ["Attempt", "Connection", "Outcome", "Details"],
                attempt_rows,
            )
        )

    append_summary_section(
        "BC Bid Scraper Summary",
        bullets=bullets,
        extra_markdown="\n\n".join(extra_blocks),
    )


def _alert(message):
    try:
        from lib.discord import send_discord_message
        send_discord_message(f"🚫 {message} @grandfleet", os.getenv('DISCORD_WEBHOOK_URL'))
    except Exception as e:
        print(f"Could not send Discord alert: {e}")


async def main():
    """
    Run the scrape with a fresh browser per attempt, moving to the next
    connection when BC Bid's browser check refuses us or the proxy cannot connect.

    Attempt order: Squid PROXY_URL -> direct -> (opt-in) free proxies.
    Only the final failure pages Discord and fails the job.
    """
    global SEND_BLOCK_ALERT
    attempts = build_proxy_attempts(max_attempts=MAX_ATTEMPTS)
    failures = []
    attempt_rows = []
    last_report = None
    print(f"[BC Bid] {len(attempts)} attempt(s) planned: "
          + ", ".join(attempt.describe() for attempt in attempts))
    try:
        for number, attempt in enumerate(attempts, 1):
            print(f"[BC Bid] Attempt {number}/{len(attempts)}: {attempt.describe()}")
            # Retries are expected: don't spam Discord until the last one.
            SEND_BLOCK_ALERT = number == len(attempts)
            try:
                report = await scrape_attempt(attempt)
                if isinstance(report, dict):
                    last_report = report
            except Exception as exc:
                if isinstance(getattr(exc, "scan_report", None), dict):
                    last_report = exc.scan_report
                if isinstance(exc, BrowserCheckBlocked):
                    kind = "browser check (reCAPTCHA v3) refused us"
                elif isinstance(exc, FailedToStartBrowser):
                    kind = "browser failed to start"
                elif is_proxy_failure(exc):
                    kind = "proxy failed to connect" if attempt.uses_proxy else "network error"
                else:
                    kind = "unexpected error"
                detail = f"{attempt.describe()}: {type(exc).__name__}: {exc}"
                failures.append(detail)
                attempt_rows.append([
                    f"{number}/{len(attempts)}",
                    f"`{attempt.describe()}`",
                    "❌ Failed",
                    f"{kind}: {str(exc)[:140]}",
                ])
                print(f"[BC Bid] Attempt {number} failed ({kind}): {exc}")

                if number < len(attempts):
                    print("[BC Bid] Retrying with a fresh browser / IP...")
                    await asyncio.sleep(ATTEMPT_PAUSE_SECONDS)
                    continue

                _write_bcbid_scraper_summary(
                    succeeded=False,
                    attempt_rows=attempt_rows,
                    report=last_report,
                )
                message = f"BC Bid scraper failed after {len(attempts)} attempt(s): {'; '.join(failures)}"
                print(f"::error title=BC Bid scraper failed::{message}")
                if not getattr(exc, "alerted", False):
                    _alert(message)
                raise
            else:
                attempt_rows.append([
                    f"{number}/{len(attempts)}",
                    f"`{attempt.describe()}`",
                    "✅ Succeeded",
                    "Completed scan pass",
                ])
                _write_bcbid_scraper_summary(
                    succeeded=True,
                    attempt_rows=attempt_rows,
                    report=last_report,
                )
                print(f"[BC Bid] Attempt {number} ({attempt.describe()}) succeeded.")
                return
    finally:
        SEND_BLOCK_ALERT = True


if __name__ == "__main__":
    asyncio.run(main())

