"""
Keeps the Bonfire scraper from visiting the same tender page again and again, and
moves it to a new proxy session when the exit IP is the one being bot-checked.

What the run logs showed (2026-12-02 to 2026-12-06, nine "Scrap Sites" runs):

- Every run loaded all 16 portal listings and then every open tender's detail
  page again: 64-76 detail pages a run, three runs a day.
- 42-57% of those detail pages came back as Cloudflare's "Just a moment..."
  bot check instead of the tender.  The same portals were checked on every page
  of every run.
- A bot-checked page has no open date, and ``upload_tenders.py`` only sends
  tenders whose open date is recent, so those page loads paid for proxy data
  and produced nothing that was uploaded.

What this module does about it:

1. ``looks_like_bot_check``  recognises the check page.
2. ``UrlStore``              keeps one entry per normalised URL in a JSON file
                             that is committed to the repository: the tender
                             details once read, the last visit, and how many
                             visits failed.  A URL that was read is not loaded
                             again for 60 days; a failed one waits 24 h,
                             doubling to a week.  Entries not touched for 60
                             days are dropped, so the file stays clean.
3. ``PageGate``              asks for a new proxy session (a new exit IP) when a
                             portal's detail pages were bot-checked three times
                             in a row: the check is tied to the exit IP.  The
                             checked pages are not loaded again; the URL store
                             is their retry.
4. ``TrafficMeter``          adds up what the browser downloaded per host, so
                             the job log shows where the proxy data went.
5. ``ProxyBudget``           ties these together for one run.

Failures never end a portal's run: every listing is still scraped, and the URL
store is what limits repeat visits.

Environment (all optional):
  BONFIRE_URL_RETRY_HOURS      wait after a failed page before trying it again
                               (default 24, 0 = try every run)
  BONFIRE_URL_RETRY_MAX_HOURS  longest such wait as failures repeat (default 168)
  BONFIRE_REUSE_DETAILS        set to 0 to load every detail page every run
  BONFIRE_FAILED_PAGE_LIMIT    bot checks in a row before a new proxy session is
                               started (default 3, 0 = never swap)
  BONFIRE_SESSION_SWAPS        new proxy sessions (exit IPs) per run (default 3)
  BONFIRE_SESSION_SWAPS_PER_PORTAL  of those, how many one portal may use
                               (default 1)
"""
import fnmatch
import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

STATE_VERSION = 2
# Entries that have not been visited for this long are dropped from the file.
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


def normalize_url(url):
    """
    One canonical form per page, so the same tender is stored once.

    Scheme and host are lowercased, the fragment and default port are dropped,
    the path loses duplicate/trailing slashes and a ``;jsessionid`` suffix, and
    query parameters are sorted.  Anything that is not an absolute http(s) URL
    is returned stripped but otherwise unchanged.
    """
    text = (url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if not parts.scheme or not parts.netloc:
        return text
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6
    try:
        port = parts.port
    except ValueError:
        port = None
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    path = re.sub(r";jsessionid=[^/?#]*", "", parts.path or "", flags=re.IGNORECASE)
    path = re.sub(r"/{2,}", "/", path)
    if len(path) > 1:
        path = path.rstrip("/")
    query = "&".join(sorted(piece for piece in parts.query.split("&") if piece))
    normalized = f"{scheme}://{host}{path}"
    return f"{normalized}?{query}" if query else normalized


class UrlStore:
    """
    One entry per normalised URL, kept between runs in a JSON file.

    ``urls`` maps a normalised URL to::

        {
          "first_visit_at": epoch seconds,
          "last_visit_at": epoch seconds,
          "visits": int,
          "failures": int,             # visits since the last success
          "saved_at": epoch seconds,   # only when details were saved
          "details": {...},            # only when the page gave a tender
        }

    ``get`` returns saved details; ``should_load`` also holds back a URL whose
    last visit failed, for a wait that doubles with each further failure.
    """

    def __init__(self, path=None, now=None, enabled=True, retry_hours=24, max_retry_hours=168):
        self.path = Path(path) if path else None
        self.now = time.time() if now is None else now
        self.enabled = enabled
        self.retry_seconds = max(0, retry_hours) * 3600
        self.max_retry_seconds = max(self.retry_seconds, max(0, max_retry_hours) * 3600)
        self.urls = {}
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
        if isinstance(data.get("urls"), dict):
            self.urls = {link: entry for link, entry in data["urls"].items()
                         if isinstance(entry, dict)}

    def get(self, link):
        """Saved tender details for a URL, or None."""
        entry = self.urls.get(normalize_url(link))
        if not isinstance(entry, dict):
            return None
        details = entry.get("details")
        return details if isinstance(details, dict) and self.enabled else None

    def _retry_seconds(self, entry):
        failures = entry.get("failures")
        failures = failures if isinstance(failures, int) and failures > 0 else 1
        return min(self.retry_seconds * 2 ** min(failures - 1, 8), self.max_retry_seconds)

    def retry_left(self, link):
        """Seconds before a failed URL may be tried again (0 when it may be tried now)."""
        entry = self.urls.get(normalize_url(link))
        if not isinstance(entry, dict) or not self.enabled:
            return 0
        if isinstance(entry.get("details"), dict):
            return 0
        last = entry.get("last_visit_at")
        if not isinstance(last, (int, float)):
            return 0
        return max(0, last + self._retry_seconds(entry) - self.now)

    def should_load(self, link):
        """False when the URL was read before, or failed so recently that it should wait."""
        if not self.enabled:
            return True
        if self.get(link):
            return False
        return self.retry_left(link) <= 0

    def why_not(self, link):
        """Why this URL is not loaded now, or None when it may be."""
        if self.get(link):
            return "already read"
        left = self.retry_left(link)
        if left > 0:
            return f"last try failed; retrying in {left / 3600:.1f} h"
        return None

    def record_visit(self, link, details=None):
        """Remember one detail page load: its tender details when it gave some, else a failure."""
        key = normalize_url(link)
        if not key:
            return False
        entry = self.urls.get(key)
        if not isinstance(entry, dict):
            entry = {"first_visit_at": self.now, "visits": 0, "failures": 0}
            self.urls[key] = entry
        entry["last_visit_at"] = self.now
        entry["visits"] = int(entry.get("visits") or 0) + 1
        if details and _text(details.get("open_date")).strip():
            entry["details"] = {field: _text(details.get(field)) for field in DETAIL_FIELDS}
            entry["saved_at"] = self.now
            entry["failures"] = 0
            return True
        entry["failures"] = int(entry.get("failures") or 0) + 1
        return False

    def save(self):
        """Drop entries not visited for two months, then write the file deterministically."""
        if not self.path:
            return
        cutoff = self.now - FORGET_AFTER_DAYS * 86400
        self.urls = {
            link: entry for link, entry in self.urls.items()
            if isinstance(entry, dict)
            and max(entry.get("last_visit_at") or 0, entry.get("saved_at") or 0) >= cutoff
        }
        payload = {"version": STATE_VERSION, "urls": self.urls}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(self.path.name + ".tmp")
            temporary.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
            temporary.replace(self.path)
        except OSError as exc:
            print(f"[bonfire] could not save {self.path.name}: {exc}")


class PageGate:
    """
    Asks for a new proxy session when a portal's detail pages are bot-checked in a row.

    A detail page either gave a tender (it has an open date) or it failed: a bot
    check, a failed load, or a page without an open date.  Cloudflare's check is
    tied to the exit IP, so after ``page_limit`` checks in a row ``wants_new_session``
    asks for a new IPRoyal session (a new exit IP) and the portal goes on with its
    next page.  Pages that failed in another way (did not load, no open date) say
    nothing about the IP, so they never ask for one.  Each page is still loaded
    once per run: the checked pages are not loaded again on the new IP, the URL
    store holds them for the next run.

    ``max_swaps`` new sessions per run, at most ``max_swaps_per_portal`` of them
    for one portal.  ``page_limit=0`` switches this off: the session is never
    swapped.
    """

    def __init__(self, page_limit=3, max_swaps=3, max_swaps_per_portal=1):
        self.page_limit = max(0, page_limit)
        self.max_swaps = max(0, max_swaps)
        self.max_swaps_per_portal = max(0, max_swaps_per_portal)
        self.checks_in_a_row = Counter()  # Cloudflare checks in a row, per portal
        self.swaps = Counter()    # new proxy sessions started for a portal in this run
        self.tenders_after_swap = Counter()  # tender pages read on a portal after its first swap
        self.announced_no_swap = set()

    @classmethod
    def from_env(cls):
        return cls(
            page_limit=env_int("BONFIRE_FAILED_PAGE_LIMIT", 3),
            max_swaps=env_int("BONFIRE_SESSION_SWAPS", 3),
            max_swaps_per_portal=env_int("BONFIRE_SESSION_SWAPS_PER_PORTAL", 1),
        )

    def record(self, portal, got_tender, bot_check=False):
        """One detail page: it gave a tender, or it failed (``bot_check``: it was Cloudflare's check)."""
        if got_tender:
            self.checks_in_a_row[portal] = 0
            if self.swaps[portal]:
                self.tenders_after_swap[portal] += 1
        else:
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
        """A new exit IP for ``portal``: the checks so far were the old IP's, so start counting again."""
        self.swaps[portal] += 1
        self.checks_in_a_row[portal] = 0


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
        self.store = UrlStore(
            state_path,
            now=now,
            enabled=os.getenv("BONFIRE_REUSE_DETAILS") != "0",
            retry_hours=env_int("BONFIRE_URL_RETRY_HOURS", 24),
            max_retry_hours=env_int("BONFIRE_URL_RETRY_MAX_HOURS", 168),
        )
        self.gate = PageGate.from_env()
        self.meter = TrafficMeter(bypass_patterns, uses_proxy)
        self.counts = Counter()
        self._announced = set()

    def may_load(self, link, portal=None):
        """True when the URL store says this detail page is worth loading again."""
        if self.store.should_load(link):
            return True
        name = portal or ""
        if name not in self._announced:
            self._announced.add(name)
            print(f"[bonfire] {name}: not loading more detail pages ({self.store.why_not(link)})")
        return False

    def finish(self):
        self.store.save()

    def report(self):
        counts = self.counts
        lines = [
            f"Portals: {counts['listing']} opened",
            f"Listing pages: {counts['listing']} loaded, {counts['listing_bot_check']} of them bot-checked",
            f"Detail pages: {counts['loaded']} read, {counts['bot_check']} bot-checked, "
            f"{counts['no_tender']} without a tender or failed, "
            f"{counts['reused']} reused from earlier runs, "
            f"{counts['skipped']} not loaded (waiting before a retry)",
            f"Unique URLs in the local db: {len(self.store.urls)}",
        ]
        gate = self.gate
        if gate.swaps:
            lines.append(f"New proxy sessions after {gate.page_limit} bot checks in a row: "
                         f"{sum(gate.swaps.values())} (" + ", ".join(
                             f"{portal} x{count}, {gate.tenders_after_swap[portal]} tender page(s) read after"
                             for portal, count in sorted(gate.swaps.items())) + ")")
        return lines + self.meter.report()
