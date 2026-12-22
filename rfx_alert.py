"""
rfx_alert.py
------------
Traffic / civil engineering RFx monitor. Pulls open solicitations from:

  RELIABLE (API-based, run anywhere):
    - SAM.gov            federal opportunities API
    - NYC CROL           City Record Online (Socrata Open Data API)
    - NJDOT              consultant advertisement scrape (best-effort)

  JS PORTALS (bot-detected, handled in rfx_playwright_sources.py):
    - PANYNJ Bonfire, NYC PASSPort, Suffolk County, Nassau County

Filters everything through the shared keyword list, then emails an HTML digest
via Gmail SMTP.

RUN:   py rfx_alert.py
"""

import os
import re
import sys
import time
import json
import smtplib
import datetime as dt
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests

from rfx_common import matches, result, NAICS_CODES, parse_bc_dot_ads

# ─── CONFIG ───────────────────────────────────────────────────────────────────
# Best practice: set these as environment variables. If you'd rather just paste
# them in, replace the "" fallback with your value (keep the quotes).
SAM_API_KEY       = os.environ.get("SAM_API_KEY", "")            # from sam.gov
GMAIL_ADDRESS     = os.environ.get("GMAIL_ADDRESS", "")          # you@gmail.com
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")    # 16-char app pw

# CM_MODE flips this whole run to Construction-Management / vertical work:
# CM keyword filter, CM classifier, a SEPARATE recipient and seen-file, so the
# CM digest is fully independent of the traffic digest but reuses all scrapers.
CM_MODE = bool(os.environ.get("CM_MODE"))
if CM_MODE:
    RECIPIENT = (os.environ.get("RFX_RECIPIENT_CM", "")
                 or os.environ.get("RFX_RECIPIENT", "")
                 or os.environ.get("GMAIL_ADDRESS", ""))
else:
    RECIPIENT = os.environ.get("RFX_RECIPIENT", "") or os.environ.get(
        "GMAIL_ADDRESS", "")

LOOKBACK_DAYS = 7           # SAM.gov window each run
# SAM.gov is filtered to these place-of-performance states (GPI is regional, and
# NAICS 541330 federal engineering is otherwise a national firehose). Widen or
# clear this set to see more.
SAM_STATES = {"NY", "NJ", "CT"} if CM_MODE else {"NY", "NJ"}
CROL_LOOKBACK_DAYS = 21     # CROL publishes in batches; a wider window catches more.
                           # Bump to ~120 for a one-time catch-up, then drop back.
INCLUDE_PLAYWRIGHT = True  # set False to skip the four JS portals

# The digest always shows every currently-open opportunity, with the ones that are
# NEW since the last run highlighted and sorted to the top of each source. A small
# JSON file remembers what's already been seen so "new" can be computed. The very
# first run has no history, so nothing is flagged new that time; every run after
# flags genuinely new postings.
SEEN_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "rfx_seen_cm.json" if CM_MODE else "rfx_seen.json")

# NJDOT Bureau of Professional Services — current consultant solicitations.
# This page is entirely transportation consulting, so all rows are listed
# (no keyword filter). Set to None to disable.
NJDOT_URL = "https://www.nj.gov/transportation/business/procurement/ProfServ/CurrentSolic.shtm"
# Show only solicitations still open for proposals ("Advertised"), not ones
# already closed and in "Pending Selection". Set False to see everything.
NJDOT_ADVERTISED_ONLY = True

# NYSDOT engineering consultant advertisements (server-rendered; all rows are
# transportation work, so no keyword filter). Set None to disable.
NYSDOT_URL = "https://bc.dot.ny.gov/Engineering/DetailedAds"

# NYS Contract Reporter — this is your pre-filtered search URL (category 5 +
# your counties + Status=Open). Results are listed as-is, no extra keyword
# filter, since you've already filtered server-side. Set None to disable.
# NYS Contract Reporter — filtered to your full NYSDOT Region 8/10/11 county
# footprint (15 counties), Status=Open; keyword filter narrows further. NYSCR has
# TWO filter axes, so we query THREE slices and merge/dedup by CR#:
#   Categories[]=5      — Architectural, Engineering & Surveying
#   Classifications[]=2 — Consulting & Other Services
#   Classifications[]=3 — Construction Professional Services (CEI/CM/design)
# The Classification axis catches design/CEI/CM ads filed under construction
# categories that the single AE&S category misses. Construction-contractor noise
# that rides along is greyed out by rfx_classify.
_NYSCR_COUNTIES = [31, 53, 4, 25, 32, 42, 44, 14, 15, 37, 41, 45, 54, 57, 61]


def _nyscr_url(filter_param: str) -> str:
    counties = "".join(f"&Counties%5B%5D={c}" for c in _NYSCR_COUNTIES)
    return ("https://www.nyscr.ny.gov/Ads/Search?Skip=0&Status=Open"
            f"&DateFilter=All&{filter_param}{counties}&Top=50&Sort=-DateIssued")


NYSCR_URLS = [
    _nyscr_url("Categories%5B%5D=5"),
    _nyscr_url("Classifications%5B%5D=2"),
    _nyscr_url("Classifications%5B%5D=3"),
]
NYSCR_URL = NYSCR_URLS[0]   # kept for any backward references

# Nassau County formal solicitation board (Oracle APEX, but server-rendered so
# it scrapes statically). Keeps Open + Amended, drops Closed. Set None to disable.
NASSAU_URL = "https://apex5.nassaucountyny.gov/ords/f?p=533:226"

# MTA Construction & Development — current opportunities (static Drupal page; this
# is where the real engineering/A-E work lives, vs the empty agency hubs). Each
# biddable item has a "Solicitation Notice" PDF link. Set None to disable.
MTA_URL = "https://www.mta.info/agency/construction-and-development/contracting/current-opportunities"
# NOTE: this page 403s from cloud/datacenter IPs (Akamai edge-level IP-
# reputation block — confirmed via GitHub Actions log; not fixable with
# headers or browser rendering, since Akamai denies before the request
# reaches MTA's server). The new2.mta.info mirror doesn't resolve (dead
# domain) so that's not a workaround either. Works fine from a home/
# residential IP — see README for the hybrid-run option.

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RFxMonitor/1.0"}
# NOTE: this is deliberately NOT spoofed to look like real Chrome. An earlier
# attempt to fix MTA's 403 by claiming a real Chrome UA (plus Accept/
# Accept-Language headers) may have made things worse — Python's requests
# library has a TLS/connection fingerprint that doesn't match real Chrome at
# all, so claiming to BE Chrome while not behaving like it is a classic bot-
# detection trigger. This honest, plainly-labeled UA is what MTA originally
# accepted, before any of that troubleshooting started.


def _mdy_dates(text: str) -> list:
    """Extract all M/D/Y dates from text as date objects (2-digit years -> 20xx)."""
    out = []
    for mm, dd, yy in re.findall(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", text):
        y = int(yy)
        if y < 100:
            y += 2000
        try:
            out.append(dt.date(y, int(mm), int(dd)))
        except ValueError:
            pass
    return out


# ─── SAM.gov ──────────────────────────────────────────────────────────────────
def _pop_state(o: dict) -> str:
    """Pull the 2-letter state from a SAM opportunity, trying a few shapes."""
    pop = o.get("placeOfPerformance") or {}
    st = pop.get("state") if isinstance(pop, dict) else None
    if isinstance(st, dict):
        code = st.get("code") or st.get("name") or ""
    else:
        code = st or ""
    if not code:
        office = o.get("officeAddress") or {}
        code = office.get("state", "") if isinstance(office, dict) else ""
    return (code or "").strip().upper()[:2]


def fetch_samgov() -> list[dict]:
    if not SAM_API_KEY:
        print("[SAM.gov] No API key set — skipping.")
        return []

    base = "https://api.sam.gov/prod/opportunities/v2/search"
    posted_from = (dt.date.today() - dt.timedelta(days=LOOKBACK_DAYS)).strftime("%m/%d/%Y")
    posted_to   = dt.date.today().strftime("%m/%d/%Y")
    out = []

    # Loop NAICS codes; SAM filters one ncode per request.
    import os as _os
    _diag = _os.environ.get("DIAG")
    _raw_total = 0
    _pre_filter = 0
    _states_seen = {}
    for ncode in NAICS_CODES:
        offset = 0
        while True:
            params = {
                "api_key": SAM_API_KEY,
                "postedFrom": posted_from,
                "postedTo": posted_to,
                "ncode": ncode,
                "limit": 1000,   # SAM allows up to 1000; large enough that these
                                 # NAICS/date totals fit in ONE page — avoids a
                                 # SAM offset-paging quirk that returned an empty
                                 # 2nd page and silently dropped tail records.
                "offset": offset,
            }
            # SAM.gov throttles per-key in a short window (a digest + health
            # check back-to-back can trip it). A 429 isn't a dead key, so retry
            # with a short backoff rather than silently dropping all federal
            # jobs for the run. Respect Retry-After when present; cap the wait.
            r = None
            for attempt in range(3):
                try:
                    r = requests.get(base, params=params, headers=HEADERS,
                                     timeout=40)
                except Exception as e:
                    print(f"[SAM.gov] request error (ncode {ncode}): {e}")
                    r = None
                    break
                if r.status_code == 429 and attempt < 2:
                    ra = r.headers.get("Retry-After", "")
                    wait = min(int(ra) if ra.isdigit() else (attempt + 1) * 10, 30)
                    print(f"[SAM.gov] 429 rate-limited (ncode {ncode}); retrying "
                          f"in {wait}s (attempt {attempt + 1}/3)")
                    time.sleep(wait)
                    continue
                break
            if r is None:
                break
            try:
                if _diag:
                    print(f"[SAM DIAG] ncode={ncode} offset={offset} "
                          f"HTTP={r.status_code}")
                    if r.status_code != 200:
                        print(f"[SAM DIAG] body: {r.text[:300]}")
                r.raise_for_status()
                data = r.json()
            except Exception as e:
                print(f"[SAM.gov] error (ncode {ncode}): {e}")
                break

            rows = data.get("opportunitiesData", []) or []
            total = data.get("totalRecords", 0)
            if _diag:
                _raw_total = total
                _pre_filter += len(rows)
                print(f"[SAM DIAG] ncode={ncode} totalRecords={total} "
                      f"rows_this_page={len(rows)} "
                      f"window={posted_from}..{posted_to}")
            for o in rows:
                # Geo filter: keep only solicitations performed in target states.
                # (NAICS already constrains to engineering server-side, so a
                # keyword re-check here is redundant and was the source of the
                # earlier "everything matches" bug.)
                state = _pop_state(o)
                if _diag:
                    _states_seen[state or "??"] = _states_seen.get(state or "??", 0) + 1
                if SAM_STATES and state not in SAM_STATES:
                    continue
                title = o.get("title", "")
                agency = o.get("fullParentPathName", "")
                deadline = (o.get("responseDeadLine") or "")[:10] or "Unknown"
                out.append(result(
                    "SAM.gov", agency, title,
                    o.get("uiLink", ""),
                    date=o.get("postedDate", ""), due=deadline,
                    extra=f"{state or '??'} | {o.get('solicitationNumber') or ''}",
                ))
            offset += 1000
            if offset >= total or not rows:
                break

    if _diag:
        print(f"[SAM DIAG] SUMMARY: {_pre_filter} rows pre-state-filter, "
              f"{len(out)} after keeping {sorted(SAM_STATES)}. "
              f"States seen: {dict(sorted(_states_seen.items(), key=lambda x:-x[1])[:8])}")
    print(f"[SAM.gov] {len(out)} matches")
    return out


# ─── NYC City Record Online (Socrata) ─────────────────────────────────────────
def fetch_crol() -> list[dict]:
    base = "https://data.cityofnewyork.us/resource/dg92-zbpx.json"
    cutoff = (dt.date.today() - dt.timedelta(days=CROL_LOOKBACK_DAYS)).isoformat()
    # Field-agnostic full-text searches on the core terms, unioned + deduped.
    seed_terms = ["traffic", "roadway", "transportation", "intersection",
                  "pedestrian", "signal", "highway", "engineering"]
    seen, out = set(), []

    for term in seed_terms:
        try:
            r = requests.get(base, params={
                "$q": term,
                "$where": f"start_date >= '{cutoff}T00:00:00'",
                "$order": "start_date DESC",
                "$limit": 500,
            }, headers=HEADERS, timeout=40)
            r.raise_for_status()
            rows = r.json()
        except Exception as e:
            print(f"[CROL] error (term {term}): {e}")
            continue

        for row in rows:
            rid = (row.get("request_id") or row.get("requestid")
                   or row.get(":id") or str(row))
            if rid in seen:
                continue
            title = (row.get("short_title") or row.get("shorttitle")
                     or row.get("title") or "")
            agency = (row.get("agency_name") or row.get("agencyname") or "")
            notice = (row.get("type_of_notice_description")
                      or row.get("typeofnoticedescription") or "")
            date = (row.get("start_date") or row.get("startdate") or "")[:10]
            due = ((row.get("due_date") or row.get("duedate")
                    or row.get("end_date") or row.get("enddate") or "")[:10]
                   or "Unknown")
            desc = (row.get("description") or row.get("additional_description_1") or "")

            # Only actual solicitations (drops awards, personnel notices, etc.).
            if "solicit" not in notice.lower():
                continue
            # Match on TITLE + DESCRIPTION only — never the agency name, or every
            # notice from "Department of Transportation" would qualify.
            if not matches(title, desc):
                continue

            seen.add(rid)
            cr_ref = row.get("request_id") or row.get("requestid") or ""
            # CROL notices live at /RequestDetail/{request_id}.
            link = (f"https://a856-cityrecord.nyc.gov/RequestDetail/{cr_ref}"
                    if cr_ref else "https://a856-cityrecord.nyc.gov/")
            out.append(result(
                "NYC CROL", agency, title or "(no title)",
                link, date=date, due=due,
                extra=f"{notice} | Ref {cr_ref}" if cr_ref else notice,
            ))

    print(f"[CROL] {len(out)} matches (last {CROL_LOOKBACK_DAYS}d)")
    return out


# ─── NJDOT (best-effort scrape) ───────────────────────────────────────────────
def fetch_njdot() -> list[dict]:
    if not NJDOT_URL:
        return []
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        print("[NJDOT] beautifulsoup4 not installed — skipping.")
        return []
    try:
        r = requests.get(NJDOT_URL, headers=HEADERS, timeout=40)
        r.raise_for_status()
    except Exception as e:
        print(f"[NJDOT] error: {e}")
        return []

    import re
    soup = BeautifulSoup(r.text, "html.parser")
    out, seen = [], set()
    tp_re = re.compile(r"TP-?\d+", re.I)

    # Each solicitation row has a TP-#### link; the description lives in sibling
    # cells. Find the TP anchors, then read their whole table row.
    for a in soup.find_all("a"):
        label = a.get_text(strip=True)
        if not tp_re.search(label):
            continue
        tr = a.find_parent("tr")
        if tr is None:
            continue
        cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
        rowtext = " | ".join(c for c in cells if c)
        if not rowtext or rowtext in seen:
            continue
        # Skip closed/in-evaluation rows unless the user wants them.
        if NJDOT_ADVERTISED_ONLY and "advertised" not in rowtext.lower():
            continue
        seen.add(rowtext)
        href = a.get("href", "")
        if href and not href.startswith("http"):
            href = requests.compat.urljoin(NJDOT_URL, href)
        njdates = _mdy_dates(rowtext)
        due = max(njdates).strftime("%m/%d/%Y") if njdates else "Unknown"
        # No keyword filter — this page is all transportation consulting.
        out.append(result("NJDOT", "NJDOT", rowtext, href or NJDOT_URL,
                          due=due, extra=label))

    print(f"[NJDOT] {len(out)} solicitations")
    return out


# ─── NYSDOT (engineering consultant advertisements) ───────────────────────────
def fetch_nysdot() -> list[dict]:
    """NYSDOT engineering Detailed Ads (current consultant RFQs).

    NYSDOT moved these (Dec 2026) from the old eng-detailad HTML page to a JS
    app at bc.dot.ny.gov. The ad list is served as a plain HTML table fragment
    at /Engineering/DetailedAds, fetchable with requests — the parsing lives in
    rfx_common.parse_bc_dot_ads (shared with the Preliminary-Ads future feed)."""
    if not NYSDOT_URL:
        return []
    # The fragment endpoint is an AJAX view — send the XHR/Referer headers the
    # app sends, so it serves the table rather than the SPA shell.
    headers = dict(HEADERS)
    headers["X-Requested-With"] = "XMLHttpRequest"
    headers["Referer"] = "https://bc.dot.ny.gov/?category=engineering&tab=Detailed+Ads"
    try:
        r = requests.get(NYSDOT_URL, headers=headers, timeout=40)
        r.raise_for_status()
    except Exception as e:
        print(f"[NYSDOT] error: {e}")
        return []

    out = parse_bc_dot_ads(r.text, "NYSDOT", "NYSDOT", is_preliminary=False)

    if os.environ.get("DIAG"):
        for r2 in out:
            print(f"[NYSDOT DIAG]   {r2['extra']} | due {r2['due']} | {r2['title'][:70]}")
    print(f"[NYSDOT] {len(out)} ads")
    return out


# ─── NYS Contract Reporter ────────────────────────────────────────────────────
def fetch_nyscr() -> list[dict]:
    if not NYSCR_URLS:
        return []
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        print("[NYSCR] beautifulsoup4 not installed — skipping.")
        return []

    import re
    out, seen = [], set()
    for url in NYSCR_URLS:
        try:
            r = requests.get(url, headers=HEADERS, timeout=40)
            r.raise_for_status()
        except Exception as e:
            print(f"[NYSCR] error on a slice: {e}")
            continue
        soup = BeautifulSoup(r.text, "html.parser")

        # Each result card holds its title in a div whose `title` attribute
        # starts with "Full Title:". The CR# is in a sibling div under "CR#:".
        title_divs = soup.find_all(
            "div", title=lambda t: bool(t) and t.strip().lower().startswith("full title:"))
        for d in title_divs:
            title = d.get_text(" ", strip=True)
            if not title:
                continue
            # Keyword filter: the URL filter alone lets non-engineering ads
            # through, so gate on our keywords like every other source.
            if not matches(title):
                continue
            # Find the CR# in the NEAREST ancestor that contains one, so each
            # card gets its own number (a fixed walk-up landed on a shared
            # container and gave every ad the first card's CR#).
            cr = ""
            card = d
            for _ in range(8):
                card = card.parent
                if card is None:
                    break
                txt = card.get_text(" ", strip=True)
                if "CR#:" in txt:
                    m = re.search(r"CR#:\s*(\d+)", txt)
                    if m:
                        cr = m.group(1)
                    break
            # Dedup by CR# across the three slices (an ad can carry both a
            # category and a classification), falling back to title.
            key = cr or title
            if key in seen:
                continue
            seen.add(key)
            # Pull a due date from the card if one is shown, else Unknown.
            card_txt = ""
            c2 = d
            for _ in range(8):
                c2 = c2.parent
                if c2 is None:
                    break
                if "CR#:" in c2.get_text(" ", strip=True):
                    card_txt = c2.get_text(" ", strip=True)
                    break
            dm = re.search(r"(?:due date|bid due|closing)[:\s]*([0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})",
                           card_txt, re.I)
            due = dm.group(1) if dm else "Unknown"
            # Link to a CR#-keyword search so it narrows to this one ad (the full
            # ad view still needs your NYSCR login, but it lands on the record).
            link = (f"https://www.nyscr.ny.gov/Ads/Search?Status=All&Keyword={cr}"
                    if cr else url)
            out.append(result("NYS Contract Reporter", "NYS", title, link,
                              due=due, extra=f"CR# {cr}" if cr else ""))

    print(f"[NYSCR] {len(out)} ads (AE&S + Consulting + Construction Prof. Svcs)")
    return out


# ─── Nassau County (APEX formal solicitation board, server-rendered) ──────────
def fetch_nassau() -> list[dict]:
    if not NASSAU_URL:
        return []
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        print("[Nassau] beautifulsoup4 not installed — skipping.")
        return []
    try:
        r = requests.get(NASSAU_URL, headers=HEADERS, timeout=40)
        r.raise_for_status()
    except Exception as e:
        print(f"[Nassau] error: {e}")
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    out, seen = [], set()
    # Columns: Link | Department | Solicitation# | Title | Status | Issue | End
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 7:
            continue
        dept = tds[1].get_text(" ", strip=True)
        sol = tds[2].get_text(" ", strip=True)
        title = tds[3].get_text(" ", strip=True)
        status = tds[4].get_text(" ", strip=True)
        end = tds[6].get_text(" ", strip=True)
        if status.lower() not in ("open", "amended"):
            continue
        if not title or not matches(title) or title in seen:
            continue
        seen.add(title)
        out.append(result(
            "Nassau County", f"Nassau — {dept}".strip(" —"), title,
            NASSAU_URL, due=end or "Unknown", extra=f"{sol} | {status}"))

    print(f"[Nassau] {len(out)} solicitations")
    return out


# ─── MTA Construction & Development ───────────────────────────────────────────
def fetch_mta() -> list[dict]:
    """Plain requests — this is the ORIGINAL approach, and it worked fine
    locally before any of this. The Akamai 403 only ever showed up from
    GitHub's cloud (Azure datacenter IP) runs. Once running on the
    self-hosted runner (your home IP), there's no reason this shouldn't
    work exactly like it always did — and a plain requests call has a much
    less distinctive network fingerprint than an automated Chromium browser,
    which is a more plausible thing for Akamai's bot detection to flag than
    a boring HTTP client. If this DOES get denied again from the self-hosted
    runner, that would mean Akamai is blocking on something requests can't
    fix either way, at which point Playwright wasn't the answer regardless."""
    if not MTA_URL:
        return []
    try:
        r = requests.get(MTA_URL, headers=HEADERS, timeout=40)
        r.raise_for_status()
    except Exception as e:
        print(f"[MTA] error: {e}")
        return []

    try:
        from bs4 import BeautifulSoup
    except ImportError:
        print("[MTA] beautifulsoup4 not installed — skipping.")
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    today = dt.date.today()
    out, seen = [], set()

    # Every block has a "Title/description:" field and a "Current opening/due
    # date:" field. Slice the page text block-by-block off those labels (bounded
    # by the next Title label) — robust against the nested link markup.
    lines = [ln.strip() for ln in soup.get_text("\n").split("\n")]
    title_pat = re.compile(r"(?i)^title\s*/\s*desc(?:ription)?\s*:\s*(.*)$")
    idxs = [k for k, l in enumerate(lines) if title_pat.match(l)]
    for n, i in enumerate(idxs):
        end = idxs[n + 1] if n + 1 < len(idxs) else min(i + 24, len(lines))
        block = lines[i:end]
        desc = title_pat.match(lines[i]).group(1).strip()
        if not desc:  # label and value split across lines
            for l in block[1:]:
                if l:
                    desc = l
                    break
        if not desc or desc in seen:
            continue
        blocktext = " ".join(block)
        if "under review" in blocktext.lower():
            continue
        dm = re.search(r"due date[:\s]*([\d/]+)", blocktext, re.I)
        due = dm.group(1) if dm else ""
        d = _mdy_dates(due)
        if d and max(d) < today:          # past due
            continue
        if not matches(desc):
            continue
        seen.add(desc)
        out.append(result("MTA C&D", "MTA", desc, MTA_URL,
                          due=due or "Unknown"))

    print(f"[MTA] {len(out)} solicitations")
    if not out:
        preview = re.sub(r"\s+", " ", r.text).strip()[:300]
        print(f"[MTA] diag: response length={len(r.text)} chars, "
              f"title-block count={len(idxs)}")
        print(f"[MTA] diag: first 300 chars -> {preview!r}")
    return out


# ─── Email digest ─────────────────────────────────────────────────────────────
def build_html(results: list[dict]) -> str:
    if not results:
        return "<p>No matching RFx opportunities found this run.</p>"

    new_total = sum(1 for r in results if r.get("is_new"))
    n_filtered = sum(1 for r in results if r.get("relevance") == "not_relevant")
    n_main = len(results) - n_filtered
    summary = (f"<b>{n_main} opportunit" + ("y" if n_main == 1 else "ies") + "</b>"
               + (f" &mdash; {new_total} new since last run" if new_total else "")
               + (f". <span style='color:#868e96'>{n_filtered} filtered to "
                  f"'Not Design Work' below.</span>" if n_filtered else "."))
    parts = [f"<h2>RFx digest — {dt.date.today():%B %d, %Y}</h2>",
             f"<p>{summary}</p>"]

    badge = ("<span style='background:#d9480f;color:#fff;font-size:11px;"
             "font-weight:bold;padding:1px 5px;border-radius:3px;"
             "margin-right:6px;'>NEW</span>")

    # Colored status dot + label for the design-relevance classifier verdict.
    def status_tag(it: dict) -> str:
        rel = it.get("relevance")
        if rel == "relevant":
            color, label = "#2f9e44", "Potential contract"      # green
        elif rel == "not_relevant":
            color, label = "#e03131", "Unrelated"               # red
        elif rel == "unknown":
            color, label = "#f08c00", "Unknown"                 # yellow/amber
        else:
            return ""  # classifier didn't run at all
        reason = it.get("relevance_reason") or ""
        # Show what the AI based its guess on: the full solicitation/ad text when
        # it could fetch it, or just the title when it couldn't. relevance_title_
        # only is True (title only), False (read the ad), or absent (classifier
        # didn't run) — so distinguish False from absent explicitly.
        tonly = it.get("relevance_title_only")
        if tonly:
            reason = (reason + " (title only)").strip() if reason else "title only"
        elif tonly is False:
            reason = ((reason + " (solicitation was used for classification)").strip()
                      if reason else "solicitation was used for classification")
        reason_html = f" <span style='color:#868e96'>— {reason}</span>" if reason else ""
        dot = (f"<span style='display:inline-block;width:9px;height:9px;"
               f"border-radius:50%;background:{color};margin-right:5px;"
               f"vertical-align:middle;'></span>")
        # Inline (no wrapping div) so it sits tight under the meta line — Outlook
        # adds big margins around block elements, which pushed it too far down.
        return (f"<br><span style='font-size:12px;'>{dot}"
                f"<b style='color:{color}'>{label}</b>{reason_html}</span>")

    import datetime as _dt

    def _due_sort_key(it: dict):
        """Parse an item's due date to a date for sorting. Handles the several
        formats sources emit (m/d/y, 'July 29, 2026', 'Jul 24th 2026', ISO).
        Items with no parseable due date sort to the BOTTOM."""
        raw = (it.get("due") or "").strip()
        if not raw or raw.lower() in ("unknown", "n/a"):
            return _dt.date.max
        # Strip ordinal suffixes (1st, 2nd, 3rd, 24th) and extra time text.
        cleaned = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", raw, flags=re.I)
        cleaned = cleaned.split(" at ")[0].strip()
        for fmt in ("%m/%d/%Y", "%m/%d/%y", "%B %d, %Y", "%b %d %Y",
                    "%b %d, %Y", "%Y-%m-%d", "%B %d %Y"):
            try:
                return _dt.datetime.strptime(cleaned, fmt).date()
            except ValueError:
                continue
        # Last resort: find any m/d/y inside the string.
        m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", raw)
        if m:
            mm, dd, yy = (int(x) for x in m.groups())
            yy += 2000 if yy < 100 else 0
            try:
                return _dt.date(yy, mm, dd)
            except ValueError:
                pass
        return _dt.date.max

    # Split by classifier verdict: "relevant" AND "unknown" items go in the
    # main view (unknown often = real design work the classifier just couldn't
    # confirm from a title-only source like MTA — burying those would hide real
    # contracts). Only clearly "not_relevant" contractor/no-design work is moved
    # to the bottom block. Items the classifier never ran on stay in main too.
    def _is_main(it: dict) -> bool:
        return it.get("relevance") != "not_relevant"

    main_by_source: dict[str, list[dict]] = {}
    aside_items: list[dict] = []
    for r in results:
        if _is_main(r):
            main_by_source.setdefault(r["source"], []).append(r)
        else:
            aside_items.append(r)

    # ── Main view: relevant opportunities, grouped by source ──
    # Sections alphabetical, then "BidNet Alerts", then "Future RFPs" at the
    # very bottom (tiers: 0 normal, 1 BidNet, 2 Future).
    def _section_order(kv):
        name = kv[0]
        tier = 2 if name == "Future RFPs" else (1 if name == "BidNet Alerts"
                                                else 0)
        return (tier, name)
    for source, items in sorted(main_by_source.items(), key=_section_order):
        items.sort(key=_due_sort_key)
        n_new = sum(1 for x in items if x.get("is_new"))
        head = f"{source} ({len(items)}"
        head += f", {n_new} new)" if n_new else ")"
        parts.append(f"<h3 style='margin-bottom:4px'>{head}</h3>")
        parts.append("<ul style='margin-top:0'>")
        for it in items:
            link = (f"<a href='{it['url']}'>{it['title']}</a>"
                    if it["url"] else it["title"])
            meta = " &middot; ".join(x for x in [it["agency"], it["date"],
                                                 f"Due: {it.get('due', 'Unknown')}",
                                                 it["extra"]] if x)
            tag = badge if it.get("is_new") else ""
            style = (" style='background:#fff4e6;padding:2px 4px;'"
                     if it.get("is_new") else "")
            parts.append(f"<li{style}>{tag}{link}<br><small>{meta}"
                         f"{status_tag(it)}</small></li>")
        parts.append("</ul>")

    # ── "Not Design Work" block: unrelated contractor/no-design work ──
    # NOTE: a true collapsible dropdown (<details>) doesn't work in Outlook —
    # it strips the interactivity and shows it expanded with a dead toggle. So
    # this is a clean, clearly-separated, dimmed block instead: always visible
    # but obviously the "skip me" pile, easy to scroll past.
    if aside_items:
        # Sort NEW items to the top of the block, then by source/due — so newly
        # appeared filtered items are easy to spot rather than buried.
        aside_items.sort(key=lambda it: (not it.get("is_new"),
                                         it.get("source", ""),
                                         _due_sort_key(it)))
        n_aside_new = sum(1 for x in aside_items if x.get("is_new"))
        new_hdr = (f" <span style='color:#f08c00'>&mdash; {n_aside_new} new</span>"
                   if n_aside_new else "")
        parts.append("<hr style='margin:26px 0 6px;border:0;"
                     "border-top:2px solid #dee2e6'>")
        parts.append(
            f"<div style='color:#adb5bd;font-size:13px;font-weight:bold;"
            f"text-transform:uppercase;letter-spacing:0.5px;margin-bottom:2px'>"
            f"Not Design Work &mdash; {len(aside_items)} filtered out{new_hdr}"
            f"</div>")
        parts.append(
            "<div style='color:#adb5bd;font-size:12px;margin-bottom:8px'>"
            "Contractor / no-design-scope work, set aside. Skim if you want to "
            "double-check.</div>")
        parts.append("<ul style='margin-top:0'>")
        for it in aside_items:
            is_new = it.get("is_new")
            # NEW items stay legible (darker gray + orange NEW badge + tint) so
            # they stand out from the dimmed pile; older filtered items stay
            # faint.
            row_color = "#495057" if is_new else "#adb5bd"
            link = (f"<a href='{it['url']}' style='color:{row_color}'>"
                    f"{it['title']}</a>" if it["url"] else it["title"])
            meta = " &middot; ".join(x for x in [it["source"], it["agency"],
                                                 f"Due: {it.get('due', 'Unknown')}"]
                                     if x)
            reason = it.get("relevance_reason") or ""
            reason_html = (f" <span style='color:#adb5bd'>&mdash; {reason}</span>"
                           if reason else "")
            new_badge = (badge if is_new else "")
            li_style = (f"color:{row_color};"
                        + ("background:#fff4e6;padding:2px 4px;" if is_new else ""))
            parts.append(f"<li style='{li_style}'>{new_badge}{link}<br>"
                         f"<small>{meta}{reason_html}</small></li>")
        parts.append("</ul>")

    return "\n".join(parts)


def send_email(html: str, count: int) -> None:
    if not (GMAIL_ADDRESS and GMAIL_APP_PASSWORD and RECIPIENT):
        print("[email] Gmail creds/recipient missing — printing instead:\n")
        print(html)
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"RFx digest: {count} opportunities — {dt.date.today():%b %d}"
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = RECIPIENT
    msg.attach(MIMEText(html, "html"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
            s.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            s.sendmail(GMAIL_ADDRESS, [RECIPIENT], msg.as_string())
        print(f"[email] Sent digest with {count} items to {RECIPIENT}")
    except Exception as e:
        print(f"[email] send failed: {e}")


def _seen_key(r: dict) -> str:
    """Stable identity for an opportunity across runs."""
    return f"{r['source']}|{r['title'].strip().lower()}"


def load_seen() -> set:
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_seen(keys: set) -> None:
    # Test runs set SKIP_SEEN_WRITE=1 so they can send a full digest WITHOUT
    # recording what they saw — otherwise the test would "consume" the newness
    # of items and the next real run wouldn't flag them as new. The seen file is
    # still READ normally (so the test email's "new" tags look realistic); only
    # the write-back is skipped.
    if os.environ.get("SKIP_SEEN_WRITE"):
        print("[seen] SKIP_SEEN_WRITE set — not writing seen file (test run).")
        return
    try:
        with open(SEEN_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(keys), f)
    except Exception as e:
        print(f"[seen] could not save {SEEN_FILE}: {e}")


# ─── Main ─────────────────────────────────────────────────────────────────────
def main() -> None:
    if CM_MODE:
        # Flip all scrapers to the CM keyword filter BEFORE any scraping.
        try:
            import rfx_common
            from rfx_cm_common import cm_matches
            rfx_common.set_matcher(cm_matches)
            print("=== CM MODE: Construction-Management / vertical filter ===")
        except Exception as e:
            print(f"[CM] could not enable CM matcher: {e}")
    print(f"=== RFx run {dt.datetime.now():%Y-%m-%d %H:%M} "
          f"(lookback {LOOKBACK_DAYS}d) ===")
    all_results: list[dict] = []
    all_results += fetch_samgov()
    all_results += fetch_crol()
    # all_results += fetch_njdot()   # DISABLED for now — re-enable by uncommenting
    all_results += fetch_nysdot()
    all_results += fetch_nyscr()
    all_results += fetch_nassau()
    all_results += fetch_mta()

    if INCLUDE_PLAYWRIGHT:
        try:
            from rfx_playwright_sources import get_playwright_results
            all_results += get_playwright_results()
        except Exception as e:
            print(f"[playwright] module error (continuing without it): {e}")

    # Suffolk town/village portals (Brookhaven, Huntington, Smithtown static;
    # Babylon via Playwright). Islip excluded — login wall.
    try:
        from rfx_suffolk_towns import get_all_suffolk_town_results
        all_results += get_all_suffolk_town_results()
    except Exception as e:
        print(f"[suffolk towns] module error (continuing without it): {e}")

    # BidNet "New Opportunities Matching Your Profile" alert emails — the only
    # way to reach PRIVATE buyers (e.g. Newark Housing Authority) that never show
    # up in BidNet's public directory. Reads your Gmail over IMAP with the same
    # creds the digest already sends from. No keyword pre-filter: BidNet matched
    # these to your engineering profile, so the classifier sorts discipline.
    try:
        from rfx_bidnet_email import get_bidnet_email_results
        all_results += get_bidnet_email_results()
    except Exception as e:
        print(f"[bidnet email] module error (continuing without it): {e}")

    # Upcoming / not-yet-advertised opportunities (heads-up section, sorts last).
    try:
        from rfx_future import get_future_results, get_current_results
        all_results += get_current_results()   # NYC DOT currently-open RFPs
        all_results += get_future_results()    # NYSDOT prelim + NYC DOT future
    except Exception as e:
        print(f"[future] module error (continuing without it): {e}")

    # Experimental NYC-portal sources (DDC / EDC / SUNY-JAGGAER) — running
    # alongside CROL to compare coverage. Remove if they prove fully duplicative.
    try:
        from rfx_nyc_portals import get_nyc_portal_results
        all_results += get_nyc_portal_results()
    except Exception as e:
        print(f"[nyc portals] module error (continuing without it): {e}")

    # NYS Parks (OPRHP) consultant/service solicitations — the Cxxxxxx jobs that
    # live ONLY on the Parks procurement page (never on the Contract Reporter).
    # Permissive by design; the classifier does relevance + far-from-region.
    try:
        from rfx_parks import get_parks_results
        all_results += get_parks_results()
    except Exception as e:
        print(f"[parks] module error (continuing without it): {e}")

    # Final dedup by (title, url).
    seen, deduped = set(), []
    for r in all_results:
        key = (r["title"].lower(), r["url"])
        if key not in seen:
            seen.add(key)
            deduped.append(r)

    # Cross-source dedup: if a BidNet-email item has the SAME normalized title as
    # a job another source already caught, drop the email copy — the real scraper
    # has the better detail link. Exact-match only, so distinct jobs are never
    # merged (BidNet titles are often truncated, so this fires rarely and safely).
    def _norm(t: str) -> str:
        return re.sub(r"[\s\W]+", " ", t.lower()).strip()
    non_bidnet_titles = {_norm(r["title"]) for r in deduped
                         if r["source"] != "BidNet Alerts"}
    before = len(deduped)
    deduped = [r for r in deduped if r["source"] != "BidNet Alerts"
               or _norm(r["title"]) not in non_bidnet_titles]
    if before != len(deduped):
        print(f"[bidnet email] dropped {before - len(deduped)} already-seen "
              f"by another source")
    print(f"=== {len(deduped)} unique matches ===")

    # Flag which are new since last run, but always send the full current list.
    previously = load_seen()
    baseline = len(previously) == 0
    new_count = 0
    for r in deduped:
        # On the very first run there's no history, so nothing is flagged "new"
        # (otherwise everything would be). After that, new = not seen before.
        r["is_new"] = (not baseline) and (_seen_key(r) not in previously)
        if r["is_new"]:
            new_count += 1
    save_seen(previously | {_seen_key(r) for r in deduped})

    if baseline:
        print(f"=== baselining {len(deduped)} items (new flagged from next run) ===")
    else:
        print(f"=== {new_count} NEW, {len(deduped)} total open ===")

    # Optional LLM relevance pass (OpenRouter). Runs after seen-tracking so it
    # only affects the email display. Fails open — any error keeps everything.
    try:
        from rfx_llm_filter import llm_filter
        deduped = llm_filter(deduped)
    except Exception as e:
        print(f"[llm] module error (continuing without it): {e}")

    # Optional design-vs-construction classifier (OpenRouter). Fetches each
    # opportunity's detail page and tags likely-construction bids with a note
    # (never removes them). Fails open — any error leaves items unannotated.
    try:
        if CM_MODE:
            from rfx_cm_classify import classify_results
        else:
            from rfx_classify import classify_results
        deduped = classify_results(deduped)
    except Exception as e:
        print(f"[classify] module error (continuing without it): {e}")

    send_email(build_html(deduped), len(deduped))


if __name__ == "__main__":
    main()