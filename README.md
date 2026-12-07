Scrapping sites and downloads information to upload to the apis, bcbid under progress.

## BC Bid: proxy failures and the "Browser check"

BC Bid now opens a fresh pydoll v3 browser per attempt:

1. `squid` — the shared Squid proxy on the GCP VM, read from the `PROXY_URL`
   environment variable (the `PROXY_URL_WITH_PASS` secret in GitHub Actions).
   Skipped when `PROXY_URL` is not set.
2. `direct` — no proxy. The fallback, so a dead proxy never takes the whole run down.
3. `open-proxy-1..N` — **opt-in** free proxies from `web_requests.get_proxy_list()`,
   health-checked against BC Bid first.

IPRoyal is not used for BC Bid. `IPROYAL_*` variables are ignored by this
scraper even when they are set.

A browser-check block or a proxy connection error (`ERR_PROXY_CONNECTION_FAILED`,
`ERR_TUNNEL_CONNECTION_FAILED`, `ERR_TIMED_OUT`, ...) moves on to the next attempt.
Each attempt launches Chrome on its own proxy. The proxy login stays in the URL
(`http://user:pass@host:port`): pydoll takes it off the Chrome command line and
answers the proxy itself. It is never printed or sent to Discord.

Only the first `BCBID_MAX_ATTEMPTS` entries of that list are tried. By default
that is squid, then direct (two attempts); the third slot is only filled when
open proxies are switched on. With `BCBID_MAX_ATTEMPTS=1` only squid is tried.
Only the final failure pages Discord and fails the job; evidence from that attempt
is saved to `screenshots/browser_check_blocked.html/.png`.

Tuning (all optional env vars):

| Variable | Default | Purpose |
| --- | --- | --- |
| `BCBID_MAX_ATTEMPTS` | `3` | How many attempts to make |
| `BCBID_ATTEMPT_PAUSE` | `5` | Seconds between attempts |
| `BCBID_USE_OPEN_PROXIES` | `0` | Set to `1` to try free proxies as a last resort |
| `BCBID_OPEN_PROXY_LIMIT` | `2` | Max free proxies to health-check |
| `BCBID_BROWSER_CHECK_WAIT` | `30` | Seconds to wait for the check to pass |

### reCAPTCHA v3 — what pydoll can and cannot do

BC Bid's check page is an **invisible reCAPTCHA v3**: it calls
`window.ivCaptcha.solve()` → `grecaptcha.execute()` → fills `#captcha_response`
→ submits `mainForm`. There is no puzzle to click and no answer to compute.

Pydoll v3's captcha helper is Cloudflare Turnstile **only**; its own docs say
"It does not handle reCAPTCHA or hCaptcha". The scraper therefore only waits on
the check page, with pydoll's humanized mouse/scroll input, and if the check
still refuses it the runner starts a new browser on the next connection.
Free open proxies exist (already used by `web_requests.py`) but they are slow
and widely blocked, so they are opt-in and last.

### No pydoll profiles

The scraper uses neither kind of profile:

- **Fingerprint profile** (`tab.apply_fingerprint()`): optional in pydoll, which
  ships none ("bring your own"). Its docs say a profile has to describe the real
  machine and exit IP, and that an inconsistent one is worse than an untouched
  browser. Applying one also stops pydoll answering the proxy login, so every
  navigation through the Squid proxy fails with `ERR_INVALID_AUTH_CREDENTIALS`.
- **Saved browser profile** (a Chrome user-data directory): pydoll starts each
  browser in a temporary one, and nothing here needs state between runs.

## Bonfire: paid proxy (IPRoyal) data use

`fetch_tenders_all.py` ("Scrap Sites", three runs a weekday) is the only scheduled
job that sends its browser through the paid IPRoyal proxy. BC Bid, RDN and Port
Hardy use the Squid VM.

What the logs of nine runs (2026-12-02 to 2026-12-06) showed:

- Every run loaded the 16 portal listings and then every open tender's detail page
  again: 64-76 detail pages a run.
- 42-57% of those detail pages were Cloudflare's "Just a moment..." bot check, not
  the tender. The same seven portals (Powell River, UVic, BC Transit, City of
  Victoria, Saanich, CVRD, FNHA) were checked on every detail page of every run,
  and the scraper kept loading the next one.
- A bot-checked page has no open date, and `upload_tenders.py` only uploads tenders
  with a recent open date. Those loads cost proxy data and uploaded nothing.
  **New tenders from those seven portals are not being uploaded** while their
  detail pages are bot-checked; the changes below stop the waste, they do not get
  the tenders through.

What the scraper does now (`lib/bonfire_budget.py`):

- **Reuses tender details.** Details read once are kept in
  `downloaded_bundles/bonfire_state.json` (carried between runs by the workflow
  cache). A later run takes close date and days left from the listing, which it
  loads anyway, and does not open the detail page again.
- **Stops a portal after three failed pages.** A detail page fails when it is a
  bot check, does not load, or has no open date. A failed page is never loaded a
  second time in the same run, and after three failed pages in a row the portal
  is left alone for the rest of the run (or moves to a new proxy session, below).
  The next scheduled run is the retry, and it picks up where this one stopped. A portal that gives no tender on two runs
  in a row rests for 12 hours: its listing is not loaded either, because nothing
  from it can be uploaded. After the rest it is tried again, and each further
  failed run doubles the rest (24 h, then 48 h at most). It does not try to get
  past the check. Note that `upload_tenders.py` only takes tenders opened since
  the last successful run, so a tender whose page was put off to the next run can
  miss its upload; skipped portals are left to the manual check.
- **Swaps the proxy session after three bot checks in a row.** When all three of
  those failed pages were Cloudflare's check, the portal is not left alone: the
  check is tied to the exit IP, so the scraper moves to a new IPRoyal session id
  (a new exit IP) and goes on with the portal's next page. The listing and the rows
  read so far stay in memory, so the listing is not loaded again. Each page is still
  loaded once per run: the checked pages are not loaded again on the new IP, they
  wait for the next run like any failed page. So there is no swap when the checks
  were on a portal's last pages: nothing would be left to load. Chrome is restarted on
  the same profile for this, because a running Chrome keeps the old proxy login
  (and its connections to the proxy) and would never send the new session id.
  Between the two sessions the profile is reduced to its caches, as between runs,
  so the new IP shows no cookie issued to the old one. A portal gets one new
  session per run and a run three in all; after that the rule above applies.
  Failed loads and pages without an open date never swap: they say nothing about
  the IP. Without IPRoyal there is no IP to change, so nothing is swapped.
- **Keeps only the caches of the browser profile.** Cookies and site storage are
  the part of a profile a website sees. Every run leaves through a different proxy
  address, so the saved profile showed Cloudflare cookies issued to another
  address. Only `Default/Cache` and `Default/Code Cache` are kept now.
- **Reports the traffic.** Each run prints a "Proxy usage report" (also on the run's
  summary page): pages read, bot-checked, reused and skipped, the new proxy
  sessions and how many tender pages each portal gave after its swap, and
  megabytes per host. Frames from other sites (Cloudflare's widget) are counted as requests but
  not measured, so read the megabytes as a lower bound. Nothing is capped: the
  report only shows what was used.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BONFIRE_FAILED_PAGE_LIMIT` | `3` | Failed detail pages in a row before a portal is left alone for the run, or moves to a new proxy session when all were bot checks (`0` = never stop, rest or swap, as before) |
| `BONFIRE_COOLDOWN_HOURS` | `12` | How long a portal that gave no tender on two runs in a row rests; doubles each time it is still so |
| `BONFIRE_COOLDOWN_MAX_HOURS` | `48` | The longest such rest |
| `BONFIRE_REUSE_DETAILS` | on | `0` loads every detail page on every run, as before |
| `BONFIRE_KEEP_PROFILE` | off | `1` keeps the whole browser profile between runs, as before |
| `BONFIRE_SESSION_SWAPS` | `3` | New proxy sessions (exit IPs) per run after three bot checks in a row (`0` = never: the portal is left alone, as before) |
| `BONFIRE_SESSION_SWAPS_PER_PORTAL` | `1` | How many of those one portal may use |

### Bonfire live check

`pytest -m live -k bonfire` (`tests/test_live_bonfire.py`) runs the scraper once in a
real browser against the portals in `TENDER_BASE_*_URL`: every listing, then two
tender pages per portal. It uploads nothing, does not sign in, and works in a
temporary folder, not `downloaded_bundles`. There is one listing test and one
tender-page test per portal, so the result names the portals that are bot-checked
or whose page layout changed. Some failing is expected while portals are
bot-checked. It goes direct unless `BONFIRE_LIVE_USE_PROXY=1` is set, because the
proxy costs data. Without portal URLs the module is skipped.

The "Weekly Scraper Tests" workflow runs it every Sunday in its own job
(`bonfire_live_check`) and posts a separate "Bonfire live check" report to Discord,
so it does not change the report for the other sites. That job goes direct too;
the lines to send it through the proxy are in the workflow, commented out.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BONFIRE_LIVE_PORTALS` | all | Check only these, e.g. `saanich,icbc` |
| `BONFIRE_LIVE_PAGES_PER_PORTAL` | `2` | Tender pages to read per portal (`0` = all) |
| `BONFIRE_LIVE_USE_PROXY` | off | `1` goes through the IPRoyal proxy like the scheduled job |


For the proxy used, we setup a free google cloud platform and the following instructions

To set up a simple authenticated proxy on Google Cloud Platform (GCP) for use with Chrome, the most reliable and "lightweight" method is deploying a **Squid Proxy** on a small Compute Engine instance. My plan is turn off the instance if it gets blocked and then turn it back on (getting a new ip address in the process), also swap between linux, windows and mac osx. 

Alternative to google cloud platform is oracle always free tier, use a new micro, signup.

### **Phase 1: Create the GCP Instance**

1.  Go to the [GCP Console](https://console.cloud.google.com/) and navigate to **Compute Engine \> VM Instances**.
2.  Click **Create Instance**.
3.  **Machine configuration:** Select **e2-micro** (this is usually enough for a personal proxy).
4.  **Boot disk:** Choose **Ubuntu 22.04 LTS** or **24.04 LTS**.
5.  **Firewall:** Check **Allow HTTP traffic** (we will manually open the proxy port later).
6.  Click **Create**.

-----

### **Phase 2: Install and Configure Squid**

Once the VM is running, click the **SSH** button next to it to open a terminal. Run the following commands:

#### **1. Install Squid and Utilities**

```bash
sudo apt-get update
sudo apt-get install squid apache2-utils -y
```

#### **2. Create the Password File**

Replace `your_username` with the name you want to use. You will be prompted to enter and confirm a password.

```bash
sudo htpasswd -c /etc/squid/passwords your_username
```

#### **3. Configure Squid for Authentication**

Open the config file:

```bash
sudo nano /etc/squid/squid.conf
```

Scroll to the very top and paste these lines **above** all other rules:

```text
auth_param basic program /usr/lib/squid/basic_ncsa_auth /etc/squid/passwords
auth_param basic realm Squid proxy
auth_param basic credentialsttl 24 hours
auth_param basic casesensitive off

acl authenticated proxy_auth REQUIRED
http_access allow authenticated
http_port 3128
```

*Press `Ctrl+O`, `Enter`, then `Ctrl+X` to save and exit.*

#### **4. Restart Squid**

```bash
sudo systemctl restart squid
```

-----

### **Phase 3: Open the Firewall in GCP**

By default, GCP blocks port `3128`. You must open it:

1.  In the GCP Console, search for **VPC Network \> Firewall**.
2.  Click **Create Firewall Rule**.
3.  **Name:** `allow-proxy`
4.  **Targets:** `All instances in the network`
5.  **Source IPv4 range:** `0.0.0.0/0` (Note: For better security, use your own home/office IP instead).
6.  **Protocols and ports:** Check **TCP** and enter `3128`.
7.  Click **Create**.

-----

### **Phase 4: Connect with Chrome with pydoll**

use the following format user:pass@external_ip_address:port in pydoll and save as a variable PROXY_URL_WITH_PASS