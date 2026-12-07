"""
Live checks for the Bonfire scraper (fetch_tenders_all.py).

Run: pytest -m live -k bonfire

Bonfire draws its tables with script and sits behind Cloudflare, so plain HTTP (as in
test_live_sites.py) shows nothing the scraper uses. This module runs the scraper
itself once, in a real browser: every portal's listing, then a few tender pages per
portal. Nothing is uploaded, nobody is signed in, and the run uses its own temporary
profile and state file, not downloaded_bundles.

Some of these are expected to fail. A portal whose pages are answered with
Cloudflare's bot check fails its test, and so does one whose page no longer has the
table. The scraper skips such a portal after three failed pages and moves on; here
is where it shows which portals those are, for whoever checks them by hand.

Environment:
  TENDER_BASE_*_URL              the portals, as in the scraping workflows (.env is read
                                 too). With none set the whole module is skipped.
  BONFIRE_LIVE_PORTALS           optional, e.g. "saanich,icbc": check only these
  BONFIRE_LIVE_PAGES_PER_PORTAL  tender pages to read per portal (default 2, 0 = all)
  BONFIRE_LIVE_USE_PROXY         1 = go through the paid IPRoyal proxy like the scheduled
                                 job. Off by default, because it costs proxy data.
On Linux the browser needs a display (the scraping workflows start Xvfb on :99).
"""
import asyncio
import json
import os
from collections import Counter

import pandas as pd
import pytest
from bs4 import BeautifulSoup

pytestmark = pytest.mark.live

# What fetch_single_tender() reads from a listing and from a tender page
LISTING_COLUMNS = {"Status", "Ref. #", "Project", "Close Date", "Days Left"}
TENDER_FIELDS = ("type", "close_date", "days_left")


def portal_name(config):
    """The scraper's own name for a portal (three portals share the city name "victoria")."""
    return config["csv_file_name"].replace("bonfire_", "").replace("_with_links.csv", "")


def configured_portals():
    """Configs of the portals that have a URL, in the environment or in .env. Changes neither."""
    try:
        from dotenv import dotenv_values
        from fetch_tenders_all import TENDER_CONFIGS
    except ImportError as exc:
        pytest.skip(f"Bonfire: the scraper cannot be imported here ({exc})", allow_module_level=True)
    known = {**dotenv_values(), **os.environ}
    only = {name.strip() for name in os.environ.get("BONFIRE_LIVE_PORTALS", "").split(",") if name.strip()}
    return [config for config in TENDER_CONFIGS
            if known.get(config["base_url_env_key"]) and (not only or portal_name(config) in only)]


CONFIGS = configured_portals()
if not CONFIGS:
    pytest.skip("Bonfire: no portal URL is set (TENDER_BASE_*_URL)", allow_module_level=True)
PORTALS = [portal_name(config) for config in CONFIGS]


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    """One real run of the scraper over the configured portals, and what it did on each."""
    import fetch_tenders_all as bonfire
    from lib.bonfire_budget import PageGate, ProxyBudget, env_int

    pages_per_portal = env_int("BONFIRE_LIVE_PAGES_PER_PORTAL", 2)
    work = tmp_path_factory.mktemp("bonfire_live")
    out_dir, profile = work / "out", work / "profile"
    portals, budgets = {}, []

    class CanaryGate(PageGate):
        """The scraper's own rules, plus: a few tender pages per portal are enough here."""

        def why_not(self, portal):
            if pages_per_portal and self.tenders[portal] >= pages_per_portal:
                return f"{pages_per_portal} tender page(s) read, enough for this check"
            return super().why_not(portal)

    class CanaryBudget(ProxyBudget):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.gate = CanaryGate.from_env(self.store.portals)
            budgets.append(self)

    scrape_portal = bonfire.fetch_single_tender

    async def watched(tab, config, budget, **kwargs):
        listing_file = out_dir / f"{config['city_name']}_bonfire.html"
        listing_file.unlink(missing_ok=True)                      # three portals share a city name
        before = Counter(budget.counts)
        try:
            await scrape_portal(tab, config, budget, **kwargs)
        finally:
            portals[portal_name(config)] = {
                "counts": Counter(budget.counts) - before,
                "listing": listing_file.read_text(encoding="utf-8", errors="ignore") if listing_file.exists() else "",
                "base_url": config["base_url"],
            }

    environment = dict(os.environ)                                # main() loads .env into the process
    patch = pytest.MonkeyPatch()
    error = None
    try:
        patch.setenv("BASE_DIR", str(out_dir))
        if os.environ.get("BONFIRE_LIVE_USE_PROXY") != "1":
            patch.setenv("IPROYAL_USERNAME", "")                  # empty also keeps .env from filling it in
            patch.setenv("IPROYAL_PASSWORD", "")
        patch.setattr(bonfire, "BUNDLE_DIR", profile)
        patch.setattr(bonfire, "STATE_FILE", profile / "bonfire_state.json")
        patch.setattr(bonfire, "TENDER_CONFIGS", CONFIGS)
        patch.setattr(bonfire, "LOGIN_DISABLED", True)            # public pages only: never signs in
        patch.setattr(bonfire, "ProxyBudget", CanaryBudget)
        patch.setattr(bonfire, "fetch_single_tender", watched)
        asyncio.run(bonfire.main())
    except Exception as exc:                                      # how main() reports a browser run that broke
        error = exc
    finally:
        patch.undo()
        os.environ.clear()
        os.environ.update(environment)

    state_file = profile / "bonfire_state.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    return {"portals": portals, "budget": budgets[-1] if budgets else None, "error": error,
            "out_dir": out_dir, "profile": profile, "saved": state.get("details", {})}


def outcome_of(run, portal):
    outcome = run["portals"].get(portal)
    assert outcome is not None, f"{portal}: the scraper run stopped before this portal ({run['error']})"
    return outcome


# The messages of the per-portal tests are kept short: the Discord report has room for
# about 1000 characters, and several portals can fail in the same week.

@pytest.mark.parametrize("portal", PORTALS)
def test_bonfire_listing(run, portal):
    outcome = outcome_of(run, portal)
    assert not outcome["counts"]["listing_bot_check"], f"{portal}: bot check instead of the listing"
    soup = BeautifulSoup(outcome["listing"], "html.parser")
    # div.dataTables_scroll is what the scraper reads the listing from
    assert soup.find("div", class_="dataTables_scroll"), f"{portal}: no listing table - page did not load or layout changed"
    if soup.find("td", class_="dataTables_empty"):
        return                                                    # "There are no open projects at this time."
    head = soup.find("div", class_="dataTables_scrollHead")
    headers = [th.get_text(strip=True) for th in head.find_all("th")] if head else []
    assert LISTING_COLUMNS <= set(headers) and headers[-1].lower() == "action", f"{portal}: listing columns changed: {headers}"
    links = soup.select("div.dataTables_scrollBody tbody tr td:last-child a[href]")
    assert links, f"{portal}: no tender links in the listing's Action column"


@pytest.mark.parametrize("portal", PORTALS)
def test_bonfire_tender_pages(run, portal):
    outcome = outcome_of(run, portal)
    counts = outcome["counts"]
    if not counts["loaded"] + counts["bot_check"] + counts["no_tender"]:
        pytest.skip(f"{portal}: no tender page was opened (no open tenders, or see test_bonfire_listing)")
    # the scraper skipped this portal after its failed pages and moved on
    assert counts["loaded"], f"{portal}: no tender page read ({counts['bot_check']} bot-checked, {counts['no_tender']} failed)"
    saved = [entry for link, entry in run["saved"].items() if link.startswith(outcome["base_url"])]
    assert saved, f"{portal}: 'Open Date' is not where the scraper reads it - tender page layout changed"
    missing = [field for field in TENDER_FIELDS if not any(entry.get(field) for entry in saved)]
    assert not missing, f"{portal}: fields no longer found on the tender page: {missing}"
    rows = pd.read_csv(run["out_dir"] / f"bonfire_{portal}_with_links.csv", dtype=str).fillna("")
    assert (rows["Open Date"] != "").sum() >= len(saved), f"{portal}: tenders that were read are missing from the CSV"


def test_bonfire_moves_on_after_three_failed_pages(run):
    """
    Three failed tender pages in a row and the scraper leaves the portal for this run.
    When all three were bot checks it first goes on through a new proxy session (only
    with BONFIRE_LIVE_USE_PROXY=1), and each new session allows three more.
    """
    budget = run["budget"]
    assert budget is not None and run["portals"], f"Bonfire: the scraper did not run ({run['error']})"
    limit = budget.gate.page_limit
    if not limit:
        pytest.skip("BONFIRE_FAILED_PAGE_LIMIT=0: the scraper is set never to stop")
    failed = {portal: outcome["counts"]["bot_check"] + outcome["counts"]["no_tender"]
              for portal, outcome in run["portals"].items() if not outcome["counts"]["loaded"]}
    over = {portal: count for portal, count in failed.items()
            if count > limit * (1 + budget.gate.swaps[portal])}
    assert not over, f"Bonfire: more than {limit} failed pages per proxy session were loaded on {over}"
    assert sum(budget.gate.swaps.values()) <= budget.gate.max_swaps
    assert all(count <= limit for count in budget.gate.failed_in_a_row.values())


def test_bonfire_keeps_what_the_next_run_needs(run):
    """Tenders that were read are saved for the next run; of the browser profile only the caches stay."""
    assert run["budget"] is not None, f"Bonfire: the scraper did not run ({run['error']})"
    read = sum(outcome["counts"]["loaded"] for outcome in run["portals"].values())
    if read:
        assert run["saved"], "Bonfire: tender pages were read but none was saved for the next run"
    assert all(entry.get("open_date") for entry in run["saved"].values())
    profile = run["profile"]
    if os.environ.get("BONFIRE_KEEP_PROFILE") == "1" or not (profile / "Default").is_dir():
        return
    kept = {path.name for path in profile.iterdir()} | {f"Default/{path.name}" for path in (profile / "Default").iterdir()}
    assert kept <= {"Default", "bonfire_state.json", "Default/Cache", "Default/Code Cache"}, (
        f"Bonfire: left in the browser profile besides the caches: {sorted(kept)}")
