"""
Offline tests for the proxy session swap (no browser, no network, no real waiting).

A portal whose detail pages came back as Cloudflare's check three times in a row used
to be left for the next run. The check is tied to the exit IP, so the scraper now moves
to a new IPRoyal session (a new exit IP) and goes on with the same listing's next page.
The listing is not loaded again, and each page is still loaded once per run: the
checked pages wait for the next run, like any failed page.
"""
import asyncio
import json

import pandas as pd
import pytest

import fetch_tenders_all as bonfire
from lib.bonfire_budget import PageGate, ProxyBudget, TrafficMeter, normalize_url
from tests.test_bonfire_budget import (
    BASE_URL, BOT_CHECK_PAGE, TENDERS, FakeTab, portal_pages,
)

DETAIL = f"{BASE_URL}/opportunities/"
ENV = ("BONFIRE_FAILED_PAGE_LIMIT", "BONFIRE_REUSE_DETAILS",
       "BONFIRE_SESSION_SWAPS", "BONFIRE_SESSION_SWAPS_PER_PORTAL")


def links(*numbers):
    return [f"{DETAIL}{number}" for number in numbers]


class FakeSession:
    """Stands in for BrowserSession: every swap() opens a new tab on the next exit IP's pages."""

    can_swap = True

    def __init__(self, *exit_ips):
        self.exit_ips = exit_ips                                   # what each exit IP is served, in order
        self.tabs = [FakeTab(exit_ips[0])]
        self.reasons = []

    @property
    def tab(self):
        return self.tabs[-1]

    async def swap(self, reason):
        self.reasons.append(reason)
        self.tabs.append(FakeTab(self.exit_ips[min(len(self.tabs), len(self.exit_ips) - 1)]))
        return True


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Runs portals through fetch_single_tender with a session, the way main() does."""
    monkeypatch.setenv("BASE_DIR", str(tmp_path / "out"))
    for name in ENV:
        monkeypatch.delenv(name, raising=False)

    async def no_sleep(seconds):
        return None

    monkeypatch.setattr(bonfire.asyncio, "sleep", no_sleep)
    state_file = tmp_path / "profile" / "bonfire_state.json"

    def run_once(session, portals=("saanich",), now=0.0):
        budget = ProxyBudget(state_file, now=now)
        rows = {}

        async def scrape():
            for portal in portals:
                config = {"base_url": BASE_URL, "csv_file_name": f"bonfire_{portal}_with_links.csv", "city_name": portal}
                csv_path = tmp_path / "out" / config["csv_file_name"]
                csv_path.unlink(missing_ok=True)
                await bonfire.fetch_single_tender(session.tab, config, budget, session=session)
                rows[portal] = pd.read_csv(csv_path, dtype=str).fillna("") if csv_path.exists() else None

        asyncio.run(scrape())
        budget.finish()
        return budget, rows[portals[0]] if len(portals) == 1 else rows

    return run_once


BOT_CHECKED = portal_pages(TENDERS, detail=BOT_CHECK_PAGE)
CLEAN = portal_pages(TENDERS)
NINE = [(n, f"RFP-{n}", "Dec 20th 2026, 2:00 PM MST", "14") for n in range(101, 110)]


def each_page_once(session):
    loads = [url for tab in session.tabs for url in tab.detail_loads]
    return len(loads) == len(set(loads))


# ------------------------------------------------------------------ the scraper

def test_three_bot_checks_in_a_row_move_the_portal_to_a_new_exit_ip(run, tmp_path):
    session = FakeSession(BOT_CHECKED, CLEAN)
    budget, rows = run(session)

    first, second = session.tabs
    assert first.navigations == [BASE_URL] + [url for n in (101, 102, 103) for url in (f"{DETAIL}{n}", "about:blank")]
    # the listing is not loaded again, and neither are the checked pages: the new tab
    # goes on with the next tender
    assert second.navigations == links(104, 105, 106)
    assert each_page_once(session)
    assert len(session.reasons) == 1 and "3 bot checks in a row" in session.reasons[0]

    assert budget.counts["bot_check"] == 3 and budget.counts["loaded"] == 3 and budget.counts["skipped"] == 0
    assert list(rows["Link"]) == links(*range(101, 107))          # listing order, as before
    assert list(rows["Open Date"]) == [""] * 3 + ["Dec 1st 2026, 9:00 AM MST"] * 3
    assert dict(budget.gate.swaps) == {"saanich": 1}

    state = json.loads((tmp_path / "profile" / "bonfire_state.json").read_text(encoding="utf-8"))
    entries = state["urls"]
    assert len(entries) == 6
    assert all("details" in entries[normalize_url(link)] for link in links(104, 105, 106))
    assert all("details" not in entries[normalize_url(link)] for link in links(101, 102, 103))
    report = "\n".join(budget.report())
    assert "New proxy sessions after 3 bot checks in a row: 1 (saanich x1, 3 tender page(s) read after)" in report


def test_the_checked_pages_wait_in_the_url_db_before_their_retry(run):
    run(FakeSession(BOT_CHECKED, CLEAN))                          # 101-103 checked, 104-106 read
    early = FakeSession(CLEAN)
    budget, _ = run(early, now=4 * 3600)
    assert early.tabs[0].detail_loads == []                       # 24 h wait after a failure: too early
    assert budget.counts["skipped"] == 3 and budget.counts["reused"] == 3

    later = FakeSession(CLEAN)
    budget, rows = run(later, now=25 * 3600)
    assert later.tabs[0].detail_loads == links(101, 102, 103)     # the retry, and it is saved now
    assert budget.counts["reused"] == 3 and "" not in set(rows["Open Date"])


def test_the_new_exit_ip_waits_for_the_page_check_again(run):
    session = FakeSession(BOT_CHECKED, CLEAN)
    run(session)
    assert session.tabs[0].turnstile_waits == [5, 15, 15]         # listing, then its first two loads
    assert session.tabs[1].turnstile_waits == [15, 15]            # first two loads on the new IP


def test_swap_halfway_through_a_listing_keeps_what_was_read(run):
    first_ip = dict(CLEAN)
    for number in (102, 103, 104):
        first_ip[f"{DETAIL}{number}"] = BOT_CHECK_PAGE
    session = FakeSession(first_ip, CLEAN)
    budget, rows = run(session)

    assert session.tabs[0].detail_loads == links(101, 102, 103, 104)
    assert session.tabs[1].navigations == links(105, 106)
    assert budget.counts["loaded"] == 3 and budget.counts["bot_check"] == 3
    assert list(rows["Link"]) == links(*range(101, 107))
    assert [date != "" for date in rows["Open Date"]] == [True, False, False, False, True, True]


def test_a_portal_still_checked_on_the_new_ip_keeps_going(run, capsys):
    checked = portal_pages(NINE, detail=BOT_CHECK_PAGE)
    session = FakeSession(checked, checked)
    budget, rows = run(session)

    assert len(session.tabs) == 2                                 # one new IP per portal by default
    assert session.tabs[1].detail_loads == links(104, 105, 106, 107, 108, 109)  # no stop: every page once
    assert each_page_once(session)
    assert budget.counts["bot_check"] == 9 and budget.counts["skipped"] == 0
    assert budget.counts["loaded"] == 0
    assert len(rows) == 9 and set(rows["Open Date"]) == {""}
    assert "no new proxy session (it had 1 new proxy session(s) already)" in capsys.readouterr().out
    assert "saanich x1, 0 tender page(s) read after" in "\n".join(budget.report())


def test_more_new_exit_ips_per_portal_can_be_allowed(run, monkeypatch):
    monkeypatch.setenv("BONFIRE_SESSION_SWAPS_PER_PORTAL", "2")
    checked = portal_pages(NINE, detail=BOT_CHECK_PAGE)
    session = FakeSession(checked, checked, portal_pages(NINE))
    budget, rows = run(session)

    assert len(session.tabs) == 3
    assert session.tabs[1].detail_loads == links(104, 105, 106)   # checked too: a second new IP
    assert session.tabs[2].detail_loads == links(107, 108, 109)
    assert each_page_once(session)
    assert budget.counts["loaded"] == 3 and budget.counts["skipped"] == 0
    assert budget.gate.tenders_after_swap == {"saanich": 3}


def test_no_new_exit_ip_when_the_checks_were_on_the_last_pages(run):
    three = TENDERS[:3]
    session = FakeSession(portal_pages(three, detail=BOT_CHECK_PAGE))
    budget, _ = run(session)
    # 101-103 checked and nothing left to load: a new IP would have nothing to do here,
    # so the new session is kept for the portals after it
    assert len(session.tabs) == 1 and session.reasons == []
    assert budget.gate.swaps == {}


def test_new_exit_ips_per_run_are_limited(run, monkeypatch):
    monkeypatch.setenv("BONFIRE_SESSION_SWAPS", "1")
    session = FakeSession(BOT_CHECKED)
    budget, _ = run(session, portals=("saanich", "uvic"))

    assert len(session.tabs) == 2                                 # saanich used the only one
    assert budget.gate.swaps == {"saanich": 1}
    assert session.tabs[1].navigations.count(BASE_URL) == 1       # uvic's listing, in saanich's new tab
    # the URL db is shared: the tender URLs saanich just failed wait for their retry, uvic too
    assert budget.counts["skipped"] == 6
    assert budget.counts["bot_check"] == 6


def test_swaps_can_be_switched_off(run, monkeypatch):
    monkeypatch.setenv("BONFIRE_SESSION_SWAPS", "0")
    session = FakeSession(BOT_CHECKED, CLEAN)
    budget, _ = run(session)
    assert len(session.tabs) == 1 and session.reasons == []
    assert session.tabs[0].detail_loads == links(101, 102, 103, 104, 105, 106)  # every page, once
    assert budget.counts["skipped"] == 0


def test_failed_page_limit_zero_never_swaps(run, monkeypatch):
    monkeypatch.setenv("BONFIRE_FAILED_PAGE_LIMIT", "0")
    session = FakeSession(BOT_CHECKED, CLEAN)
    run(session)
    assert len(session.tabs) == 1 and len(session.tabs[0].detail_loads) == 6


def test_pages_that_fail_to_load_do_not_swap(run):
    session = FakeSession(portal_pages(TENDERS, detail=RuntimeError("net::ERR_TIMED_OUT")), CLEAN)
    budget, _ = run(session)
    assert len(session.tabs) == 1                                 # not the IP's fault: no new one
    assert len(session.tabs[0].detail_loads) == 6 and budget.counts["skipped"] == 0


def test_only_three_checks_in_a_row_swap(run):
    first_ip = dict(CLEAN)
    first_ip[f"{DETAIL}101"] = BOT_CHECK_PAGE
    first_ip[f"{DETAIL}102"] = RuntimeError("net::ERR_TIMED_OUT")
    first_ip[f"{DETAIL}103"] = BOT_CHECK_PAGE
    session = FakeSession(first_ip, CLEAN)
    budget, _ = run(session)
    assert len(session.tabs) == 1                                 # three failed, but not three checks
    assert len(session.tabs[0].detail_loads) == 6 and budget.counts["skipped"] == 0


def test_without_a_session_the_portal_keeps_going(run):
    class NoProxy(FakeSession):
        can_swap = False

    session = NoProxy(BOT_CHECKED, CLEAN)
    budget, _ = run(session)
    assert session.reasons == [] and budget.counts["skipped"] == 0
    assert len(session.tabs[0].detail_loads) == 6                 # no IP to swap: the URL db limits repeats


def test_tenders_read_on_an_earlier_run_are_not_loaded_on_the_new_ip(run):
    run(FakeSession(CLEAN), now=0)                                # 101-106 read and saved
    with_new = TENDERS + [(n, f"RFP-{n}", "Jan 5th 2027, 2:00 PM MST", "30") for n in range(201, 206)]
    first_ip = portal_pages(with_new, detail=BOT_CHECK_PAGE)
    session = FakeSession(first_ip, portal_pages(with_new))
    budget, rows = run(session, now=4 * 3600)

    assert session.tabs[0].navigations[0] == BASE_URL
    assert session.tabs[0].detail_loads == links(201, 202, 203)
    assert session.tabs[1].navigations == links(204, 205)
    assert budget.counts["reused"] == 6 and budget.counts["loaded"] == 2
    assert len(rows) == 11 and list(rows["Open Date"]).count("") == 3     # 201-203: the next run


def test_a_lost_browser_ends_the_run_instead_of_being_swallowed(run):
    class Broken(FakeSession):
        async def swap(self, reason):
            raise bonfire.BrowserLost("Chrome did not start")

    with pytest.raises(bonfire.BrowserLost):
        run(Broken(BOT_CHECKED))


# ------------------------------------------------------------------ the rule on its own

def test_gate_asks_for_a_new_session_after_three_checks_in_a_row():
    gate = PageGate()
    for _ in range(2):
        gate.record("a", got_tender=False, bot_check=True)
    assert not gate.wants_new_session("a")
    gate.record("a", got_tender=False, bot_check=True)
    assert gate.wants_new_session("a")

    gate.new_session("a")
    assert not gate.wants_new_session("a")                        # counting starts again
    for _ in range(3):
        gate.record("a", got_tender=False, bot_check=True)
    assert not gate.wants_new_session("a")                        # one new session per portal


def test_gate_counts_only_checks_that_follow_each_other():
    gate = PageGate()
    for bot_check in (True, True, False, True, True):
        gate.record("a", got_tender=False, bot_check=bot_check)
    assert not gate.wants_new_session("a")
    for got_tender in (False, True):
        gate.record("b", got_tender=got_tender, bot_check=not got_tender)
    assert gate.checks_in_a_row["b"] == 0


def test_gate_limits_new_sessions_per_run():
    gate = PageGate(max_swaps=2, max_swaps_per_portal=5)
    for portal in "abc":
        for _ in range(3):
            gate.record(portal, got_tender=False, bot_check=True)
        if gate.wants_new_session(portal):
            gate.new_session(portal)
    assert gate.swaps == {"a": 1, "b": 1}
    assert not PageGate(max_swaps=0).wants_new_session("a")


def test_gate_counts_tenders_read_after_a_swap():
    gate = PageGate()
    gate.record("a", got_tender=True)
    for _ in range(3):
        gate.record("a", got_tender=False, bot_check=True)
    gate.new_session("a")
    gate.record("a", got_tender=True)
    gate.record("a", got_tender=True)
    assert gate.tenders_after_swap == {"a": 2}


def test_gate_reads_the_swap_limits_from_the_environment(monkeypatch):
    monkeypatch.setenv("BONFIRE_SESSION_SWAPS", "7")
    monkeypatch.setenv("BONFIRE_SESSION_SWAPS_PER_PORTAL", "2")
    gate = PageGate.from_env()
    assert (gate.max_swaps, gate.max_swaps_per_portal) == (7, 2)
    monkeypatch.delenv("BONFIRE_SESSION_SWAPS")
    monkeypatch.delenv("BONFIRE_SESSION_SWAPS_PER_PORTAL")
    gate = PageGate.from_env()
    assert (gate.max_swaps, gate.max_swaps_per_portal) == (3, 1)


def test_meter_forgets_unfinished_requests_of_the_old_browser():
    meter = TrafficMeter(uses_proxy=True)
    meter.on_request({"params": {"requestId": "1000.1", "request": {"url": "https://old.example/x"}}})
    meter.new_browser()
    meter.on_finished({"params": {"requestId": "1000.1", "encodedDataLength": 500}})  # same id, new browser
    assert not meter.bytes_by_host


# ------------------------------------------------------------------ BrowserSession, with a stand-in Chrome

class FakeChrome:
    """Records what BrowserSession does with Chrome; ``fail_starts`` starts raise first."""

    started, fail_starts = [], 0

    def __init__(self, options):
        self.options = options
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False

    async def start(self):
        if FakeChrome.fail_starts:
            FakeChrome.fail_starts -= 1
            raise RuntimeError("Chrome did not answer")
        FakeChrome.started.append(self)
        return FakeTab({})


@pytest.fixture
def chrome(tmp_path, monkeypatch):
    FakeChrome.started, FakeChrome.fail_starts = [], 0
    logins = []

    async def fake_proxy_auth(browser, username, password, meter=None):
        logins.append((browser, username, password))

    async def fake_meter(tab, meter):
        return None

    async def no_sleep(seconds):
        return None

    monkeypatch.setattr(bonfire, "Chrome", FakeChrome)
    monkeypatch.setattr(bonfire, "enable_proxy_auth", fake_proxy_auth)
    monkeypatch.setattr(bonfire, "start_traffic_meter", fake_meter)
    monkeypatch.setattr(bonfire.asyncio, "sleep", no_sleep)
    monkeypatch.delenv("BONFIRE_KEEP_PROFILE", raising=False)
    profile = tmp_path / "profile"
    for folder in ("Default/Cache/Cache_Data", "Default/Network"):
        (profile / folder).mkdir(parents=True)
    for name in ("Default/Cache/Cache_Data/index", "Default/Network/Cookies", "bonfire_state.json"):
        (profile / name).write_text("x", encoding="utf-8")
    return profile, logins


def session_id(password):
    return password.split("_session-")[1].split("_")[0]


def test_session_swap_restarts_chrome_on_a_new_session_id(chrome):
    profile, logins = chrome
    meter = TrafficMeter(uses_proxy=True)
    meter._host_of["1000.1"] = "old.example"
    session = bonfire.BrowserSession(profile, "user", "secret", meter)

    async def scenario():
        first_tab = await session.start()
        assert await session.swap("saanich: 3 bot checks in a row")
        return first_tab

    first_tab = asyncio.run(scenario())
    old_chrome, new_chrome = FakeChrome.started
    assert old_chrome.closed and not new_chrome.closed            # the old Chrome is shut, not left running
    assert session.browser is new_chrome and session.tab is not first_tab
    assert [login[0] for login in logins] == [old_chrome, new_chrome]
    (_, user, first_password), (_, _, second_password) = logins
    assert user == "user" and first_password.startswith("secret_country-ca_session-")
    assert second_password.startswith("secret_country-ca_session-")
    assert session_id(first_password) != session_id(second_password)   # a new exit IP
    assert "--proxy-server=http://geo.iproyal.com:12321" in new_chrome.options.arguments
    assert not any("secret" in argument for argument in new_chrome.options.arguments)
    # cookies issued to the old IP are gone; the caches stay (the URL db is in data/, not here)
    assert not (profile / "Default" / "Network").exists()
    assert (profile / "Default" / "Cache" / "Cache_Data" / "index").exists()
    assert not (profile / "bonfire_state.json").exists()
    assert (profile / "Default" / "Preferences").exists()
    assert meter._host_of == {}
    asyncio.run(session.close())
    assert new_chrome.closed and session.browser is None


def test_session_without_a_proxy_never_swaps(chrome):
    profile, logins = chrome
    session = bonfire.BrowserSession(profile)

    async def scenario():
        await session.start()
        return await session.swap("anything")

    assert asyncio.run(scenario()) is False
    assert len(FakeChrome.started) == 1 and not FakeChrome.started[0].closed
    assert logins == [] and not session.can_swap
    assert not any(argument.startswith("--proxy-server") for argument in FakeChrome.started[0].options.arguments)


def test_session_swap_tries_chrome_twice_then_gives_up(chrome):
    profile, _ = chrome
    session = bonfire.BrowserSession(profile, "user", "secret")

    async def swap_with(failures):
        await session.start()
        FakeChrome.fail_starts = failures
        return await session.swap("saanich: 3 bot checks in a row")

    assert asyncio.run(swap_with(1)) is True                      # a second start is enough
    with pytest.raises(bonfire.BrowserLost):
        asyncio.run(swap_with(2))
    assert session.browser is None


def test_session_close_stops_chrome_when_pydoll_cannot_restore_its_preferences(chrome, monkeypatch):
    profile, _ = chrome
    stopped = []

    async def failing_exit(self, *exc):
        raise FileNotFoundError("Default/Preferences.backup")

    async def stop(self):
        stopped.append(self)

    monkeypatch.setattr(FakeChrome, "__aexit__", failing_exit)
    monkeypatch.setattr(FakeChrome, "stop", stop, raising=False)
    session = bonfire.BrowserSession(profile, "user", "secret")

    async def scenario():
        await session.start()
        await session.swap("saanich: 3 bot checks in a row")       # must not start on a profile in use
        await session.close()

    asyncio.run(scenario())
    assert stopped == FakeChrome.started                          # both Chromes were stopped


def test_session_close_is_safe_twice_and_before_start(chrome):
    profile, _ = chrome
    session = bonfire.BrowserSession(profile, "user", "secret")
    asyncio.run(session.close())

    async def scenario():
        await session.start()
        await session.close()
        await session.close()

    asyncio.run(scenario())
    assert FakeChrome.started[0].closed
