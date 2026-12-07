"""
Keeps the Bonfire scraper from spending paid proxy data on pages that give it nothing.

What the run logs showed (2026-12-02 to 2026-12-06, nine "Scrap Sites" runs):

- Every run loaded all 16 portal listings and then every open tender's detail
  page again: 64-76 detail pages a run, three runs a day.
- 42-57% of those detail pages came back as Cloudflare's "Just a moment..."
  bot check instead of the tender.  The same portals were checked on every page
  of every run, and the scraper kept loading the next page anyway.
- A bot-checked page has no open date, and ``upload_tenders.py`` only sends
  tenders whose open date is recent, so those page loads paid for proxy data
  and produced nothing that was uploaded.

What this module does about it:

1. ``looks_like_bot_check``  recognises the check page.
2. ``PageGate``              ends a portal's run after three failed detail pages
                             in a row; the next scheduled run is the retry.  When
                             all three were Cloudflare checks it asks for a new
                             proxy session (a new exit IP) instead, and the portal
                             goes on with its next page.  A portal that keeps failing is
                             left alone (listing included) for a while, longer
                             each time.  It does not try to get past the check.
3. ``DetailStore``           remembers the details of tenders that were read, so
                             later runs do not load the same detail page again.
4. ``TrafficMeter``          adds up what the browser downloaded per host, so
                             the job log shows where the proxy data went.
5. ``ProxyBudget``           ties these together for one run.

Environment (all optional):
  BONFIRE_FAILED_PAGE_LIMIT     failed detail pages in a row before a portal is
                                left alone for the run (default 3, 0 = never
                                stop and never rest a portal)
  BONFIRE_COOLDOWN_HOURS        how long a portal that gave no tender on two
                                runs in a row is left alone (default 12); the
                                wait doubles each time it is still so
  BONFIRE_COOLDOWN_MAX_HOURS    the longest such wait (default 48)
  BONFIRE_SESSION_SWAPS         new proxy sessions (exit IPs) per run when a
                                portal's detail pages are Cloudflare-checked
                                three times in a row (default 3, 0 = never: the
                                portal's run ends, as before)
  BONFIRE_SESSION_SWAPS_PER_PORTAL  of those, how many one portal may use
                                (default 1)
  BONFIRE_REUSE_DETAILS         set to 0 to load every detail page every run
"""
import fnmatch
import json
import os
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

STATE_VERSION = 1
# Tenders that have not been in any listing for this long are dropped from the file.
FORGET_AFTER_DAYS = 60
MEGABYTE = 1048576

# Cloudflare's interstitial ("Just a moment...") and its block pages.  A real Bonfire
# page has none of these.
BOT_CHECK_MARKERS = (
    "_cf_chl_opt", "/orchestrate/chl_page/", "<title>Just a moment",
    "<title>Attention Required! | Cloudflare", "Sorry, you have been blocked",
)
TENDER_PAGE_MARKERS = ("projectDetailContainer", "dataTables_scroll")

DETAIL_FIELDS = (
    "status", "ref", "project", "type", "project_description",
    "open_date", "close_date", "days_left", "contact_information",
)


def env_int(name, default):
    """int(os.getenv(name)) that survives unset, empty and malformed values."""
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        print(f"[bonfire] ignoring {name}={raw!r}; using {default}")
        return default


def looks_like_bot_check(page_html):
    """True when the page is Cloudflare's bot check or block page rather than a Bonfire page."""
    if not page_html:
        return False
    if any(marker in page_html for marker in TENDER_PAGE_MARKERS):
        return False
    return any(marker in page_html for marker in BOT_CHECK_MARKERS)


def _text(value):
    """CSV-safe text: None and NaN become ''."""
    if value is None or value != value:  # NaN is the only value not equal to itself
        return ""
    return str(value)


class DetailStore:
    """Tender details already read from a detail page, kept between runs in one JSON file."""

    def __init__(self, path=None, now=None, enabled=True):
        self.path = Path(path) if path else None
        self.now = time.time() if now is None else now
        self.enabled = enabled
        self.details = {}
        self.portals = {}
        self._load()

    def _load(self):
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"[bonfire] could not read {self.path.name} ({exc}); starting empty")
            return
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            return
        if isinstance(data.get("details"), dict):
            self.details = data["details"]
        if isinstance(data.get("portals"), dict):
            self.portals = data["portals"]

    def get(self, link):
        """Saved details for a tender link, or None.  Marks the tender as still listed."""
        entry = self.details.get(link)
        if not isinstance(entry, dict):
            return None
        entry["seen_at"] = self.now
        return entry if self.enabled else None

    def put(self, link, details):
        """Save details read from a real detail page.  Pages without an open date are not saved."""
        if not _text(details.get("open_date")).strip():
            return False
        entry = {field: _text(details.get(field)) for field in DETAIL_FIELDS}
        entry["saved_at"] = entry["seen_at"] = self.now
        self.details[link] = entry
        return True

    def save(self):
        if not self.path:
            return
        cutoff = self.now - FORGET_AFTER_DAYS * 86400
        self.details = {link: entry for link, entry in self.details.items()
                        if isinstance(entry, dict) and entry.get("seen_at", self.now) >= cutoff}
        payload = {"version": STATE_VERSION, "details": self.details, "portals": self.portals}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(self.path.name + ".tmp")
            temporary.write_text(json.dumps(payload, indent=1, sort_keys=True), encoding="utf-8")
            temporary.replace(self.path)
        except OSError as exc:
            print(f"[bonfire] could not save {self.path.name}: {exc}")


class PageGate:
    """
    Decides whether a portal may load another detail page in this run.

    A detail page either gave a tender (it has an open date) or it failed: a
    bot check, a failed load, or a page without an open date.
    ``upload_tenders.py`` drops tenders without an open date, so a failed page
    was paid for and gave nothing.

    - ``page_limit`` failed pages in a row (three) and the portal is left alone
      for the rest of the run.  A failed page is never loaded a second time in
      the same run; the scraper runs several times a day, so the next run is
      the retry.
    - Unless all of those pages were Cloudflare checks and the portal has pages
      left to load: the check is tied to the exit IP, so ``wants_new_session``
      asks for a new proxy session instead.  After ``new_session`` the portal
      starts counting again with its next page on the new IP; the checked pages
      are not loaded again (each page once per run).  ``max_swaps`` new sessions
      per run, at most ``max_swaps_per_portal`` of them for one portal; then the
      rule above applies.
    - After two runs in a row without a tender the portal rests: it is left
      alone, listing included, for ``cooldown_hours``, then is tried again.
      Each time it still gives no tender the rest doubles, up to
      ``max_cooldown_hours``.
    - ``page_limit=0`` switches all of this off: every page is loaded, as
      before, and the session is never swapped.

    ``portals`` is the dict kept in the state file:
    ``{portal: {"empty_runs": int, "last_empty_at": epoch seconds}}``.
    """

    def __init__(self, portals=None, page_limit=3, cooldown_hours=12, max_cooldown_hours=48, now=None,
                 max_swaps=3, max_swaps_per_portal=1):
        self.portals = portals if portals is not None else {}
        self.page_limit = max(0, page_limit)
        self.cooldown_seconds = max(0, cooldown_hours) * 3600
        self.max_cooldown_seconds = max(self.cooldown_seconds, max_cooldown_hours * 3600)
        self.max_swaps = max(0, max_swaps)
        self.max_swaps_per_portal = max(0, max_swaps_per_portal)
        self.now = time.time() if now is None else now
        self.failed_in_a_row = Counter()
        self.checks_in_a_row = Counter()  # Cloudflare checks in a row, per portal
        self.tenders = Counter()  # pages that gave a tender in this run, per portal
        self.empty = Counter()    # pages that failed in this run, per portal
        self.swaps = Counter()    # new proxy sessions started for a portal in this run
        self.tenders_after_swap = Counter()  # tender pages read on a portal after its first swap
        self.announced = set()
        self.announced_no_swap = set()

    @classmethod
    def from_env(cls, portals=None, now=None):
        return cls(
            portals,
            page_limit=env_int("BONFIRE_FAILED_PAGE_LIMIT", 3),
            cooldown_hours=env_int("BONFIRE_COOLDOWN_HOURS", 12),
            max_cooldown_hours=env_int("BONFIRE_COOLDOWN_MAX_HOURS", 48),
            now=now,
            max_swaps=env_int("BONFIRE_SESSION_SWAPS", 3),
            max_swaps_per_portal=env_int("BONFIRE_SESSION_SWAPS_PER_PORTAL", 1),
        )

    def _history(self, portal):
        entry = self.portals.get(portal)
        return entry if isinstance(entry, dict) else {}

    def rest_left(self, portal):
        """Seconds this portal is still to be left alone (0 when it is not resting)."""
        history = self._history(portal)
        empty_runs = history.get("empty_runs", 0)
        if self.page_limit == 0 or empty_runs < 2 or self.tenders[portal] + self.empty[portal]:
            return 0
        rest = min(self.cooldown_seconds * 2 ** min(empty_runs - 2, 10), self.max_cooldown_seconds)
        return max(0, history.get("last_empty_at", 0) + rest - self.now)

    def why_resting(self, portal):
        """Reason the whole portal is skipped in this run, or None when it is not."""
        left = self.rest_left(portal)
        if left <= 0:
            return None
        empty_runs = self._history(portal).get("empty_runs", 0)
        return f"no tender page on its last {empty_runs} tries; left alone for another {left / 3600:.1f} h"

    def why_not(self, portal):
        """Reason this portal may not load another detail page right now, or None when it may."""
        if self.page_limit == 0:
            return None
        resting = self.why_resting(portal)
        if resting:
            return resting
        if self.failed_in_a_row[portal] >= self.page_limit:
            return f"{self.failed_in_a_row[portal]} detail page(s) in a row failed; the next run tries again"
        return None

    def may_load(self, portal):
        reason = self.why_not(portal)
        if reason is None:
            return True
        if portal not in self.announced:
            self.announced.add(portal)
            print(f"[bonfire] {portal}: not loading more detail pages ({reason})")
        return False

    def record(self, portal, got_tender, bot_check=False):
        """One detail page: it gave a tender, or it failed (``bot_check``: it was Cloudflare's check)."""
        if got_tender:
            self.tenders[portal] += 1
            self.failed_in_a_row[portal] = 0
            self.checks_in_a_row[portal] = 0
            if self.swaps[portal]:
                self.tenders_after_swap[portal] += 1
        else:
            self.empty[portal] += 1
            self.failed_in_a_row[portal] += 1
            self.checks_in_a_row[portal] = self.checks_in_a_row[portal] + 1 if bot_check else 0

    def wants_new_session(self, portal):
        """
        True when the portal's last ``page_limit`` detail pages were all Cloudflare checks
        and a new proxy session may still be started for it.  Pages that failed in another
        way (did not load, no open date) say nothing about the exit IP, so they never
        ask for one.
        """
        if not self.page_limit or self.checks_in_a_row[portal] < self.page_limit:
            return False
        if sum(self.swaps.values()) >= self.max_swaps:
            reason = f"all {self.max_swaps} new proxy session(s) of this run are used"
        elif self.swaps[portal] >= self.max_swaps_per_portal:
            reason = f"it had {self.swaps[portal]} new proxy session(s) already"
        else:
            return True
        if portal not in self.announced_no_swap:
            self.announced_no_swap.add(portal)
            print(f"[bonfire] {portal}: {self.checks_in_a_row[portal]} bot checks in a row, "
                  f"no new proxy session ({reason})")
        return False

    def new_session(self, portal):
        """A new exit IP for ``portal``: the failures so far were the old IP's, so start counting again."""
        self.swaps[portal] += 1
        self.failed_in_a_row[portal] = 0
        self.checks_in_a_row[portal] = 0
        self.announced.discard(portal)

    def finish(self):
        """Carry what happened in this run over to the next one."""
        for portal in set(self.tenders) | set(self.empty):
            if self.tenders[portal]:
                self.portals.pop(portal, None)
            elif self.empty[portal]:
                history = dict(self._history(portal))
                history["empty_runs"] = history.get("empty_runs", 0) + 1
                history["last_empty_at"] = self.now
                self.portals[portal] = history


def _megabytes(size):
    return f"{size / MEGABYTE:.2f} MB"


class TrafficMeter:
    """
    Adds up what the browser downloaded, per host.

    Bytes come from the tab's Network events (``encodedDataLength``, the bytes on
    the wire; requests answered from Chrome's cache are left out).  Frames from another
    site, such as Cloudflare's widget, run in their own process and are not in
    those events, so their requests are only counted, not measured.  Uploads
    are not measured either.  Read the totals as a lower bound.
    """

    def __init__(self, bypass_patterns=(), uses_proxy=False):
        self.bypass_patterns = tuple(bypass_patterns)
        self.uses_proxy = uses_proxy
        self.bytes_by_host = Counter()
        self.requests_by_host = Counter()
        self.buckets = Counter()
        self.cache_hits = 0
        self._host_of = {}
        self._from_cache = set()

    @staticmethod
    def host(url):
        try:
            parts = urlsplit(url or "")
        except ValueError:
            return ""
        return (parts.hostname or "") if parts.scheme in ("http", "https", "ws", "wss") else ""

    def goes_through_proxy(self, host):
        if not self.uses_proxy or not host or host in ("localhost", "127.0.0.1", "::1"):
            return False
        return not any(fnmatch.fnmatch(host, pattern) for pattern in self.bypass_patterns)

    # --- event callbacks: these must never raise into the browser connection ---
    def on_request(self, event):
        try:
            params = event["params"]
            host = self.host(params["request"]["url"])
            if host:
                self._host_of[params["requestId"]] = host
        except Exception:
            pass

    def on_response(self, event):
        """Chrome reports a size for cache hits too; they cost no proxy data, so remember them."""
        try:
            params = event["params"]
            response = params.get("response", {})
            if response.get("fromDiskCache") or response.get("fromPrefetchCache"):
                self._from_cache.add(params["requestId"])
        except Exception:
            pass

    def on_served_from_cache(self, event):
        try:
            self._from_cache.add(event["params"]["requestId"])
        except Exception:
            pass

    def on_finished(self, event):
        try:
            params = event["params"]
            host = self._host_of.pop(params["requestId"], None)
            if params["requestId"] in self._from_cache:
                self._from_cache.discard(params["requestId"])
                self.cache_hits += 1
            elif host:
                self.bytes_by_host[host] += int(params.get("encodedDataLength") or 0)
        except Exception:
            pass

    def on_failed(self, event):
        try:
            self._host_of.pop(event["params"]["requestId"], None)
            self._from_cache.discard(event["params"]["requestId"])
        except Exception:
            pass

    def new_browser(self):
        """The browser was started again: drop requests the old one left unfinished (ids start over)."""
        self._host_of.clear()
        self._from_cache.clear()

    def count_request(self, url):
        """One request seen by the browser-wide handler (this one includes other-site frames)."""
        try:
            host = self.host(url)
            if host:
                self.requests_by_host[host] += 1
        except Exception:
            pass

    @property
    def proxied_bytes(self):
        return sum(size for host, size in self.bytes_by_host.items() if self.goes_through_proxy(host))

    def add_to_bucket(self, name, since):
        """Book the proxied bytes downloaded since ``since`` under ``name`` (listing, tender, bot check)."""
        self.buckets[name] += max(0, self.proxied_bytes - since)

    def report(self, top=8):
        total = sum(self.bytes_by_host.values())
        if self.uses_proxy:
            lines = [f"Downloaded by the tab: {_megabytes(total)}, "
                     f"of which through the proxy: {_megabytes(self.proxied_bytes)}"]
        else:
            lines = [f"Downloaded by the tab: {_megabytes(total)} (no proxy in use)"]
        if self.cache_hits:
            lines.append(f"Served from Chrome's cache instead of the network: {self.cache_hits} requests")
        if any(self.buckets.values()):
            lines.append("Through the proxy by page kind: " + ", ".join(
                f"{name} {_megabytes(size)}" for name, size in self.buckets.most_common()))
        for host, size in self.bytes_by_host.most_common(top):
            via = "proxy" if self.goes_through_proxy(host) else "direct"
            lines.append(f"  {_megabytes(size):>10}  {self.requests_by_host.get(host, 0):5d} req  {via:6}  {host}")
        unmeasured = [(host, count) for host, count in self.requests_by_host.most_common()
                      if host not in self.bytes_by_host and self.goes_through_proxy(host)]
        if unmeasured:
            lines.append("Requests through the proxy that the tab could not measure (other-site frames): "
                         + ", ".join(f"{host} x{count}" for host, count in unmeasured[:top]))
        return lines


class ProxyBudget:
    """Everything one Bonfire run needs to decide what is worth loading through the proxy."""

    def __init__(self, state_path=None, bypass_patterns=(), uses_proxy=False, now=None):
        self.store = DetailStore(state_path, now=now, enabled=os.getenv("BONFIRE_REUSE_DETAILS") != "0")
        self.gate = PageGate.from_env(self.store.portals, now=now)
        self.meter = TrafficMeter(bypass_patterns, uses_proxy)
        self.counts = Counter()

    def may_open_portal(self, portal):
        """False when the portal's listing should not be loaded at all in this run."""
        reason = self.gate.why_resting(portal)
        if reason:
            print(f"[bonfire] {portal}: skipped ({reason})")
        return reason is None

    def finish(self):
        self.gate.finish()
        self.store.save()

    def report(self):
        counts = self.counts
        lines = [
            f"Portals: {counts['listing']} opened, {counts['portal_skipped']} skipped",
            f"Listing pages: {counts['listing']} loaded, {counts['listing_bot_check']} of them bot-checked",
            f"Detail pages: {counts['loaded']} read, {counts['bot_check']} bot-checked, "
            f"{counts['no_tender']} without a tender or failed, "
            f"{counts['reused']} reused from earlier runs, {counts['skipped']} not loaded",
        ]
        gate = self.gate
        if gate.swaps:
            lines.append(f"New proxy sessions after {gate.page_limit} bot checks in a row: "
                         f"{sum(gate.swaps.values())} (" + ", ".join(
                             f"{portal} x{count}, {gate.tenders_after_swap[portal]} tender page(s) read after"
                             for portal, count in sorted(gate.swaps.items())) + ")")
        waiting = sorted(portal for portal, history in self.store.portals.items()
                         if isinstance(history, dict) and history.get("empty_runs"))
        if waiting:
            lines.append("Portals whose detail pages gave no tender: " + ", ".join(
                f"{portal} ({self.store.portals[portal]['empty_runs']} run(s) in a row)" for portal in waiting))
        return lines + self.meter.report()
