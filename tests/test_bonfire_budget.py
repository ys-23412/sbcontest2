"""
Offline tests for the Bonfire proxy savings (no browser, no network, no real waiting).

The scraper used to load every tender's detail page on every run, through the paid
proxy, and stopped a portal after three failed pages. It now keeps one entry per
normalised URL in a committed JSON db: a URL that was read is skipped for 60 days,
a failed one waits before its next try, and failures never end a portal's run.
"""
import asyncio
import json

import pandas as pd
import pytest

import fetch_tenders_all as bonfire
from lib.bonfire_budget import (
    UrlStore, ProxyBudget, TrafficMeter, env_int, looks_like_bot_check, normalize_url,
)

BASE_URL = "https://portal.example"
HOUR = 3600

BOT_CHECK_PAGE = (
    "<html><head><title>Just a moment...</title>"
    '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1?ray=abc"></script></head>'
    "<body><script>window._cf_chl_opt = {};</script></body></html>"
)
BLOCK_PAGE = "<html><head><title>Attention Required! | Cloudflare</title></head><body>Sorry, you have been blocked</body></html>"
OTHER_PAGE = "<html><head><title>Maintenance</title></head><body>Back soon</body></html>"


def listing_page(tenders):
    """A Bonfire portal listing: tenders is a list of (id, ref, close date, days left)."""
    rows = "".join(
        f"<tr><td>Open</td><td>{ref}</td><td>Project {number}</td><td>{close}</td><td>{days}</td>"
        f'<td><a href="/opportunities/{number}">View</a></td></tr>'
        for number, ref, close, days in tenders
    )
    return (
        "<html><head><title>Portal - Open Opportunities</title></head><body>"
        '<div class="dataTables_scroll"><div class="dataTables_scrollHead"><table><thead><tr>'
        "<th>Status</th><th>Ref. #</th><th>Project</th><th>Close Date</th><th>Days Left</th><th>Action</th>"
        '</tr></thead></table></div><div class="dataTables_scrollBody"><table><tbody>'
        f"{rows}</tbody></table></div></div></body></html>"
    )


def detail_page(number, open_date="Dec 1st 2026, 9:00 AM MST", close="Dec 20th 2026, 2:00 PM MST", days="14"):
    def section(label, value):
        return f'<div class="modalSection projectDetailSection"><b>{label}:</b> {value}</div>'

    return (
        "<html><head><title>Opportunity View</title></head><body>"
        '<div class="projectDetailContainer">'
        + section("Project", f"Project {number}") + section("Type", "RFP")
        + section("Open Date", open_date) + section("Close Date", close) + section("Days Left", days)
        + f'<div class="modalSection projectDetailSection"><b>Project Description:</b><div>Work for {number}</div></div>'
        + section("Contact Information", "buyer@portal.example")
        + "</div></body></html>"
    )


class FakeTab:
    """Serves pages by URL and records every navigation."""

    def __init__(self, pages):
        self.pages = pages
        self.url = "about:blank"
        self.navigations = []
        self.turnstile_waits = []

    def expect_cloudflare_turnstile(self, time_to_wait_captcha=5):
        tab = self

        class Waiter:
            async def __aenter__(self):
                tab.turnstile_waits.append(time_to_wait_captcha)

            async def __aexit__(self, *exc):
                return False

        return Waiter()

    async def go_to(self, url, timeout=None):
        self.navigations.append(url)
        self.url = url
        page = self.pages.get(url)
        if isinstance(page, Exception):
            raise page

    async def query(self, selector, timeout=None, raise_exc=True):
        return None

    async def execute_script(self, script, return_by_value=False):
        return {"result": {"value": self.url}}

    async def page_source(self):
        return self.pages.get(self.url, "")

    async def take_screenshot(self, path=None, **kwargs):
        pass

    @property
    def detail_loads(self):
        return [url for url in self.navigations if "/opportunities/" in url]


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Runs one portal through fetch_single_tender; each call is one scheduled run."""
    monkeypatch.setenv("BASE_DIR", str(tmp_path / "out"))
    for name in ("BONFIRE_URL_RETRY_HOURS", "BONFIRE_URL_RETRY_MAX_HOURS",
                 "BONFIRE_REUSE_DETAILS"):
        monkeypatch.delenv(name, raising=False)

    async def no_sleep(seconds):
        return None

    monkeypatch.setattr(bonfire.asyncio, "sleep", no_sleep)
    state_file = tmp_path / "data" / "bonfire_state.json"

    def run_once(pages, now=0.0, portal="saanich"):
        budget = ProxyBudget(state_file, now=now)
        tab = FakeTab(pages)
        config = {"base_url": BASE_URL, "csv_file_name": f"bonfire_{portal}_with_links.csv", "city_name": portal}
        csv_path = tmp_path / "out" / config["csv_file_name"]
        csv_path.unlink(missing_ok=True)                          # every CI run starts with an empty folder
        asyncio.run(bonfire.fetch_single_tender(tab, config, budget))
        budget.finish()
        rows = pd.read_csv(csv_path, dtype=str).fillna("") if csv_path.exists() else None
        return tab, budget, rows

    return run_once


def portal_pages(tenders, detail=detail_page):
    pages = {BASE_URL: listing_page(tenders)}
    for number, *_ in tenders:
        pages[f"{BASE_URL}/opportunities/{number}"] = detail(number) if callable(detail) else detail
    return pages


TENDERS = [(n, f"RFP-{n}", "Dec 20th 2026, 2:00 PM MST", "14") for n in range(101, 107)]


def saved_state(tmp_path):
    return json.loads((tmp_path / "data" / "bonfire_state.json").read_text(encoding="utf-8"))


# ------------------------------------------------------------------ recognising the check page

def test_recognises_cloudflare_pages_but_not_bonfire_pages():
    assert looks_like_bot_check(BOT_CHECK_PAGE)
    assert looks_like_bot_check(BLOCK_PAGE)
    assert not looks_like_bot_check(detail_page(1))
    assert not looks_like_bot_check(listing_page(TENDERS))
    assert not looks_like_bot_check(OTHER_PAGE)
    assert not looks_like_bot_check("") and not looks_like_bot_check(None)


def test_a_tender_that_mentions_the_words_is_still_a_tender():
    page = detail_page(1).replace("Work for 1", "Just a moment... Sorry, you have been blocked")
    assert not looks_like_bot_check(page)


# ------------------------------------------------------------------ the scraper

def test_second_run_loads_no_detail_pages(run):
    first, _, first_rows = run(portal_pages(TENDERS))
    assert len(first.detail_loads) == 6

    later = [(n, ref, close, "13") for n, ref, close, _ in TENDERS]  # a day later on the listing
    second, budget, second_rows = run(portal_pages(later), now=4 * HOUR)

    assert second.detail_loads == []
    assert second.navigations == [BASE_URL]                       # the listing only
    assert budget.counts["reused"] == 6
    assert list(second_rows["Open Date"]) == list(first_rows["Open Date"])
    assert list(second_rows["Project Description"]) == [f"Work for {n}" for n in range(101, 107)]
    assert set(second_rows["Days Left"]) == {"13"}                # fresh, from the listing
    assert list(second_rows.columns) == list(first_rows.columns)


def test_only_a_new_tender_is_loaded(run):
    run(portal_pages(TENDERS))
    with_new = TENDERS + [(207, "RFP-207", "Jan 5th 2027, 2:00 PM MST", "30")]
    tab, budget, rows = run(portal_pages(with_new), now=4 * HOUR)

    assert tab.detail_loads == [f"{BASE_URL}/opportunities/207"]
    assert budget.counts["loaded"] == 1 and budget.counts["reused"] == 6
    assert len(rows) == 7 and rows.iloc[-1]["Open Date"] == "Dec 1st 2026, 9:00 AM MST"


def test_reuse_can_be_switched_off(run, monkeypatch):
    run(portal_pages(TENDERS))
    monkeypatch.setenv("BONFIRE_REUSE_DETAILS", "0")
    tab, _, _ = run(portal_pages(TENDERS), now=4 * HOUR)
    assert len(tab.detail_loads) == 6


def test_bot_checked_portal_keeps_scraping_all_pages(run):
    tab, budget, rows = run(portal_pages(TENDERS, detail=BOT_CHECK_PAGE))

    # every page is still tried: failures no longer end the portal's run
    assert tab.detail_loads == [f"{BASE_URL}/opportunities/{n}" for n in range(101, 107)]
    assert budget.counts["bot_check"] == 6 and budget.counts["skipped"] == 0
    assert tab.navigations.count("about:blank") == 6              # leaves the check page each time
    # every tender is still in the CSV, with what the listing shows
    assert len(rows) == 6
    assert set(rows["Open Date"]) == {""}
    assert set(rows["Close Date"]) == {"Dec 20th 2026, 2:00 PM MST"} and set(rows["Days Left"]) == {"14"}
    assert list(rows["Link"]) == [f"{BASE_URL}/opportunities/{n}" for n in range(101, 107)]
    report = "\n".join(budget.report())
    assert "Detail pages: 0 read, 6 bot-checked, 0 without a tender or failed, 0 reused from earlier runs, 0 not loaded" in report
    assert "Unique URLs in the local db: 6" in report


def test_a_failed_url_waits_before_it_is_tried_again(run, tmp_path):
    pages = portal_pages(TENDERS)
    pages[f"{BASE_URL}/opportunities/103"] = BOT_CHECK_PAGE         # only this page is checked
    tab, budget, rows = run(pages)

    # one failed page does not stop a working portal, and it is loaded once only
    assert tab.detail_loads == [f"{BASE_URL}/opportunities/{n}" for n in range(101, 107)]
    assert budget.counts["loaded"] == 5 and budget.counts["bot_check"] == 1 and budget.counts["skipped"] == 0
    assert list(rows["Open Date"]).count("") == 1
    state = saved_state(tmp_path)
    failed = state["urls"][normalize_url(f"{BASE_URL}/opportunities/103")]
    assert "details" not in failed and failed["failures"] == 1 and failed["visits"] == 1

    # the next run is too early: the failed URL waits 24 h, the read ones are reused
    pages[f"{BASE_URL}/opportunities/103"] = detail_page(103)
    early, budget, _ = run(pages, now=4 * HOUR)
    assert early.detail_loads == []
    assert budget.counts["skipped"] == 1 and budget.counts["reused"] == 5

    # after the wait the retry happens, and the successful page is saved
    later, budget, rows = run(pages, now=25 * HOUR)
    assert later.detail_loads == [f"{BASE_URL}/opportunities/103"]
    assert budget.counts["loaded"] == 1 and budget.counts["reused"] == 5
    assert "" not in set(rows["Open Date"])
    saved = saved_state(tmp_path)["urls"][normalize_url(f"{BASE_URL}/opportunities/103")]
    assert saved["failures"] == 0 and saved["details"]["open_date"] == "Dec 1st 2026, 9:00 AM MST"


def test_three_failed_pages_no_longer_end_the_portal(run):
    pages = portal_pages(TENDERS)
    for number in (102, 103, 104):
        pages[f"{BASE_URL}/opportunities/{number}"] = BOT_CHECK_PAGE
    tab, budget, _ = run(pages)

    assert tab.detail_loads == [f"{BASE_URL}/opportunities/{n}" for n in range(101, 107)]
    assert budget.counts["loaded"] == 3 and budget.counts["bot_check"] == 3 and budget.counts["skipped"] == 0


def test_failed_pages_that_are_not_in_a_row_do_not_end_the_portal(run):
    pages = portal_pages(TENDERS)
    for number in (101, 103, 105):
        pages[f"{BASE_URL}/opportunities/{number}"] = BOT_CHECK_PAGE
    tab, budget, _ = run(pages)
    assert len(tab.detail_loads) == 6 and budget.counts["loaded"] == 3 and budget.counts["bot_check"] == 3


def test_failed_url_wait_doubles_up_to_a_week(run):
    pages = portal_pages(TENDERS, detail=BOT_CHECK_PAGE)
    run(pages)                                                    # failure 1: wait 24 h
    assert run(pages, now=HOUR)[0].detail_loads == []
    assert len(run(pages, now=25 * HOUR)[0].detail_loads) == 6    # failure 2: wait 48 h
    assert run(pages, now=50 * HOUR)[0].detail_loads == []
    assert len(run(pages, now=74 * HOUR)[0].detail_loads) == 6    # failure 3: wait 96 h
    assert run(pages, now=150 * HOUR)[0].detail_loads == []
    assert len(run(pages, now=171 * HOUR)[0].detail_loads) == 6   # failure 4: capped at 168 h
    assert run(pages, now=330 * HOUR)[0].detail_loads == []


def test_the_retry_wait_can_be_switched_off(run, monkeypatch):
    pages = portal_pages(TENDERS, detail=BOT_CHECK_PAGE)
    monkeypatch.setenv("BONFIRE_URL_RETRY_HOURS", "0")
    for hours in (0, 1, 2):                                       # no wait: every page, every run
        assert len(run(pages, now=hours * HOUR)[0].detail_loads) == 6


def test_a_read_tender_recovers_from_earlier_failures(run, tmp_path):
    blocked = portal_pages(TENDERS, detail=BOT_CHECK_PAGE)
    run(blocked)
    tab, budget, rows = run(portal_pages(TENDERS), now=25 * HOUR)

    assert len(tab.detail_loads) == 6
    assert set(rows["Open Date"]) == {"Dec 1st 2026, 9:00 AM MST"}
    state = saved_state(tmp_path)
    assert len(state["urls"]) == 6
    assert all(entry["details"] and entry["failures"] == 0 for entry in state["urls"].values())


def test_bot_check_pages_are_never_saved_as_details(run, tmp_path):
    run(portal_pages(TENDERS, detail=BOT_CHECK_PAGE))
    state = saved_state(tmp_path)
    assert all("details" not in entry for entry in state["urls"].values())


def test_pages_that_fail_to_load_wait_too(run):
    pages = portal_pages(TENDERS, detail=RuntimeError("net::ERR_TIMED_OUT"))
    tab, budget, _ = run(pages)
    assert len(tab.detail_loads) == 6 and budget.counts["no_tender"] == 6

    again, budget, _ = run(pages, now=HOUR)
    assert again.detail_loads == [] and budget.counts["skipped"] == 6


def test_bot_checked_listing_loads_nothing_else(run, tmp_path):
    pages = portal_pages(TENDERS)
    pages[BASE_URL] = BOT_CHECK_PAGE
    tab, budget, rows = run(pages)

    assert tab.detail_loads == [] and rows is None
    assert budget.counts["listing_bot_check"] == 1
    assert tab.navigations == [BASE_URL, "about:blank"]
    assert saved_state(tmp_path)["urls"] == {}


def test_first_two_loaded_pages_still_wait_for_the_page_check(run):
    run(portal_pages(TENDERS[:4]))
    with_new = TENDERS[:4] + [(301, "RFP-301", "Jan 5th 2027, 2:00 PM MST", "30"),
                              (302, "RFP-302", "Jan 5th 2027, 2:00 PM MST", "30"),
                              (303, "RFP-303", "Jan 5th 2027, 2:00 PM MST", "30")]
    tab, _, _ = run(portal_pages(with_new), now=4 * HOUR)
    assert len(tab.detail_loads) == 3
    assert tab.turnstile_waits == [5, 15, 15]                     # listing, then the first two loads


def test_tender_row_without_details_uses_the_listing():
    row = pd.Series({"Status": "Open", "Ref. #": "RFP-1", "Project": "Road", "Close Date": "Dec 20th 2026", "Days Left": "14"})
    assert bonfire.tender_row(row, "https://x/1") == ["Open", "RFP-1", "Road", "", "https://x/1", "", "", "Dec 20th 2026", "14", ""]

    saved = {"type": "RFP", "project_description": "Paving", "open_date": "Dec 1st 2026",
             "close_date": "Dec 19th 2026", "days_left": "20", "contact_information": "a@b.c"}
    assert bonfire.tender_row(row, "https://x/1", saved) == [
        "Open", "RFP-1", "Road", "RFP", "https://x/1", "Paving", "Dec 1st 2026", "Dec 20th 2026", "14", "a@b.c"]


def test_importing_the_scraper_creates_no_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(bonfire, "BUNDLE_DIR", tmp_path / "profile")
    assert not (tmp_path / "profile").exists()
    bonfire.ensure_profile_dir()
    assert (tmp_path / "profile" / "Default" / "Preferences").exists()


# ------------------------------------------------------------------ the saved browser profile

def saved_profile(root):
    """A Chrome profile as the workflow cache restores it."""
    for folder in ("Default/Cache/Cache_Data", "Default/Code Cache/js", "Default/Network",
                   "Default/Local Storage/leveldb", "Default/Service Worker", "component_crx_cache"):
        (root / folder).mkdir(parents=True)
    for name in ("Default/Cache/Cache_Data/index", "Default/Code Cache/js/index", "Default/Network/Cookies",
                 "Default/Local Storage/leveldb/000003.log", "Default/Preferences", "Default/History",
                 "Local State"):
        (root / name).write_text("x", encoding="utf-8")
    return root


def remaining(root):
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def test_saved_profile_is_reduced_to_its_caches(tmp_path, monkeypatch):
    monkeypatch.delenv("BONFIRE_KEEP_PROFILE", raising=False)
    profile = saved_profile(tmp_path / "profile")

    assert bonfire.keep_only_caches(profile) > 0
    assert remaining(profile) == [
        "Default/Cache/Cache_Data/index", "Default/Code Cache/js/index"]
    assert bonfire.keep_only_caches(profile) == 0                 # nothing left to remove


def test_whole_profile_can_be_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("BONFIRE_KEEP_PROFILE", "1")
    profile = saved_profile(tmp_path / "profile")
    before = remaining(profile)
    assert bonfire.keep_only_caches(profile) == 0
    assert remaining(profile) == before


def test_a_folder_that_is_not_a_profile_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.delenv("BONFIRE_KEEP_PROFILE", raising=False)
    (tmp_path / "notes.txt").write_text("keep me", encoding="utf-8")
    assert bonfire.keep_only_caches(tmp_path) == 0
    assert bonfire.keep_only_caches(tmp_path / "missing") == 0
    assert (tmp_path / "notes.txt").exists()


# ------------------------------------------------------------------ the URL db on its own

def test_urls_are_normalised_to_one_form():
    assert normalize_url("  https://Saanich.BonfireHub.ca/opportunities/101/  ") == \
        "https://saanich.bonfirehub.ca/opportunities/101"
    assert normalize_url("https://x.example:443/a//b/?b=2&a=1#top") == "https://x.example/a/b?a=1&b=2"
    assert normalize_url("http://x.example:80/") == "http://x.example/"
    assert normalize_url("https://x.example/a;jsessionid=ABC123?q=1") == "https://x.example/a?q=1"
    assert normalize_url("") == "" and normalize_url(None) == ""
    assert normalize_url("mailto:buyer@example.com") == "mailto:buyer@example.com"


def test_store_keeps_one_entry_per_normalised_url(tmp_path):
    path = tmp_path / "state.json"
    store = UrlStore(path, now=100)
    store.record_visit("https://X.example/opportunities/1/", {"open_date": "Dec 1st 2026"})
    store.record_visit("https://x.example/opportunities/1#details", {"open_date": "Dec 1st 2026"})
    store.save()

    again = UrlStore(path, now=200)
    assert list(again.urls) == ["https://x.example/opportunities/1"]
    assert again.urls["https://x.example/opportunities/1"]["visits"] == 2
    assert again.get("https://x.example/opportunities/1")["open_date"] == "Dec 1st 2026"


def test_store_round_trip_and_rules(tmp_path):
    path = tmp_path / "state.json"
    store = UrlStore(path, now=100)
    assert store.record_visit("https://x/1", {"open_date": "Dec 1st 2026", "type": "RFP", "days_left": None})
    assert not store.record_visit("https://x/2", {"open_date": "", "type": "RFP"})      # nothing worth keeping
    assert not store.record_visit("https://x/3", {"open_date": float("nan")})
    store.save()

    again = UrlStore(path, now=200)
    assert again.get("https://x/1")["type"] == "RFP" and again.get("https://x/1")["days_left"] == ""
    assert again.get("https://x/2") is None
    assert UrlStore(path, now=200, enabled=False).get("https://x/1") is None


def test_store_waits_after_a_failure_and_doubles_the_wait(tmp_path):
    path = tmp_path / "state.json"
    store = UrlStore(path, now=0)
    store.record_visit("https://x/1")
    assert not store.should_load("https://x/1")
    assert store.retry_left("https://x/1") == 24 * HOUR

    store.urls = {"https://x/1": {"last_visit_at": 0, "failures": 2, "visits": 2}}
    assert store.retry_left("https://x/1") == 48 * HOUR            # two failures: a 48 h wait
    store.now = 24 * HOUR
    assert store.retry_left("https://x/1") == 24 * HOUR            # half of it is left
    store.urls["https://x/1"]["failures"] = 10
    assert store.retry_left("https://x/1") == 168 * HOUR - 24 * HOUR  # never more than a week

    no_wait = UrlStore(path, now=0, retry_hours=0, max_retry_hours=0)
    no_wait.urls = {"https://x/1": {"last_visit_at": 0, "failures": 3, "visits": 3}}
    assert no_wait.should_load("https://x/1")


def test_store_forgets_entries_older_than_two_months(tmp_path):
    path = tmp_path / "state.json"
    store = UrlStore(path, now=0)
    store.record_visit("https://x/old", {"open_date": "Sep 1st 2026"})
    store.save()

    later = UrlStore(path, now=50 * 86400)
    later.record_visit("https://x/current", {"open_date": "Dec 1st 2026"})
    later.save()

    last = UrlStore(path, now=61 * 86400)
    last.save()
    assert set(UrlStore(path).urls) == {"https://x/current"}


def test_store_survives_a_damaged_file(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    assert UrlStore(path).urls == {}
    path.write_text(json.dumps({"version": 99, "urls": {"x": {}}}), encoding="utf-8")
    assert UrlStore(path).urls == {}


def test_store_writes_a_stable_sorted_file(tmp_path):
    path = tmp_path / "state.json"
    store = UrlStore(path, now=1)
    store.record_visit("https://x/b", {"open_date": "Dec 1st 2026", "type": "RFP"})
    store.record_visit("https://x/a", {"open_date": "Dec 1st 2026", "type": "ITQ"})
    store.save()
    first = path.read_text(encoding="utf-8")
    UrlStore(path, now=1).save()
    assert path.read_text(encoding="utf-8") == first
    assert first.index("https://x/a") < first.index("https://x/b")
    assert first.endswith("\n")


def test_meter_separates_proxy_traffic_from_bypassed_hosts():
    meter = TrafficMeter(["*.gstatic.com", "assets.bonfirehub.com"], uses_proxy=True)

    def download(request_id, url, size):
        meter.on_request({"params": {"requestId": request_id, "request": {"url": url}}})
        meter.on_finished({"params": {"requestId": request_id, "encodedDataLength": size}})

    before = meter.proxied_bytes
    download("1", "https://saanich.bonfirehub.ca/opportunities/1", 2 * 1048576)
    download("2", "https://assets.bonfirehub.com/app.js", 5 * 1048576)
    download("3", "https://fonts.gstatic.com/font.woff2", 1048576)
    download("4", "data:text/plain,hello", 10)
    meter.add_to_bucket("tender", before)
    meter.count_request("https://challenges.cloudflare.com/turnstile/v0/api.js")

    assert meter.proxied_bytes == 2 * 1048576
    assert meter.buckets["tender"] == 2 * 1048576
    report = "\n".join(meter.report())
    assert "through the proxy: 2.00 MB" in report and "tender 2.00 MB" in report
    assert "direct  assets.bonfirehub.com" in report
    assert "challenges.cloudflare.com x1" in report


def test_meter_leaves_out_what_chrome_served_from_its_cache():
    meter = TrafficMeter(uses_proxy=True)
    for request_id in ("disk", "memory", "network"):
        meter.on_request({"params": {"requestId": request_id, "request": {"url": "https://saanich.bonfirehub.ca/logo.png"}}})
    meter.on_response({"params": {"requestId": "disk", "response": {"fromDiskCache": True}}})
    meter.on_served_from_cache({"params": {"requestId": "memory"}})
    meter.on_response({"params": {"requestId": "network", "response": {"fromDiskCache": False}}})
    for request_id in ("disk", "memory", "network"):
        meter.on_finished({"params": {"requestId": request_id, "encodedDataLength": 100000}})

    assert meter.proxied_bytes == 100000 and meter.cache_hits == 2
    assert "Served from Chrome's cache instead of the network: 2 requests" in meter.report()


def test_meter_without_a_proxy_and_with_junk_events():
    meter = TrafficMeter(uses_proxy=False)
    for junk in ({}, {"params": {}}, {"params": {"requestId": "9"}}, None):
        meter.on_request(junk), meter.on_finished(junk), meter.on_failed(junk)
        meter.on_response(junk), meter.on_served_from_cache(junk)
    meter.count_request(None)
    meter.on_request({"params": {"requestId": "1", "request": {"url": "https://a.example/x"}}})
    meter.on_failed({"params": {"requestId": "1"}})
    meter.on_finished({"params": {"requestId": "1", "encodedDataLength": 500}})   # already failed
    assert meter.proxied_bytes == 0 and not meter.bytes_by_host
    assert "no proxy in use" in meter.report()[0]


def test_env_int_survives_bad_values(monkeypatch):
    monkeypatch.setenv("BONFIRE_URL_RETRY_HOURS", "")
    assert env_int("BONFIRE_URL_RETRY_HOURS", 24) == 24
    monkeypatch.setenv("BONFIRE_URL_RETRY_HOURS", "many")
    assert env_int("BONFIRE_URL_RETRY_HOURS", 24) == 24
    monkeypatch.setenv("BONFIRE_URL_RETRY_HOURS", " 5 ")
    assert env_int("BONFIRE_URL_RETRY_HOURS", 24) == 5
