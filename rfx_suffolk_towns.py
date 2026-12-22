"""
rfx_suffolk_towns.py
Scrapers for Suffolk County town procurement sites.

Western towns:
  - Town of Brookhaven     (BidNet Direct — static HTML)
  - Town of Huntington     (own site — static HTML)
  - Town of Smithtown      (News Flash RSS feed — static XML)
  - Town of Babylon        (Bid Portal app — JS-rendered, Playwright)

East End towns:
  - Town of Riverhead      (CivicEngage Bids.aspx — static HTML)
  - Town of East Hampton   (CivicEngage Bids.aspx — static HTML)
  - Town of Southold       (CivicEngage Bids.aspx — static HTML)
  - Town of Shelter Island (CivicEngage Bids.aspx — static HTML)
  - Town of Southampton    (ProcureWare portal — JS-rendered, Playwright)

NOT covered:
  - Town of Islip — login-only portal (bids.islipny.gov); the old public
    site (bids.townofislip-ny.gov) is a dead domain (DNS does not resolve).
    If Islip matters: register a free vendor account there for email alerts.

Filtering: uses the SHARED keyword filter from rfx_common (same as MTA,
NYSDOT, etc.), so tuning the keyword list in one place covers the towns too.
Results use the shared result() shape, so the main digest's dedupe and
NEW-tracking treat these like every other source.

SETUP:
  pip install requests beautifulsoup4 feedparser playwright
  python -m playwright install chromium

Usage:
  from rfx_suffolk_towns import get_all_suffolk_town_results
  results = get_all_suffolk_town_results()   # synchronous, returns combined list
"""

import asyncio
import re
import time
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright, TimeoutError as PWTimeout

from rfx_common import matches, result

SOURCE = "Suffolk Towns"          # digest section for Suffolk town bids
SOURCE_NASSAU = "Nassau Towns"    # digest section for Nassau town bids
# (agency = the specific town, shown under whichever section)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}


# ─── 1. Town of Brookhaven (BidNet Direct, static) ────────────────────────────

SOURCE_WESTCHESTER = "Westchester"   # digest section for Westchester bids

# Westchester County municipalities on BidNet / Empire State Purchasing Group.
# All use the same BidNet platform as Brookhaven/Suffolk, so one parser handles
# them. (name, bidnet slug). Slugs confirmed or following BidNet's standard
# pattern; a wrong slug just yields 0 and prints an error — it can't break the
# others.
WESTCHESTER_BIDNET = [
    # Confirmed working (page loads on BidNet):
    ("Westchester County",        "westchester-county-purchasing"),
    ("Westchester County DPW",    "westchester-county-public-works"),
    ("Village of Mamaroneck",     "villageofmamaroneck"),
    ("Town of Mamaroneck",        "townofmamaroneck"),
    ("City of White Plains",      "cityofwhiteplains"),
    ("Port Chester IDA",          "portchesternyida"),
    # Added Nov 2026 — slugs confirmed against live BidNet solicitation URLs
    # (the buyer slug in a solicitation path is the landing-page slug). These
    # are the non-obvious slugs that made the earlier guesses 404.
    ("Village of Port Chester",   "village-of-port-chester"),             # dashed, not "villageofportchester"
    ("Village of Tarrytown",      "villageoftarrytown"),                  # had On-Call Transportation Planning RFP open
    ("City of Yonkers",           "city-of-yonkersyonkers-public-schools"),  # combined buyer w/ school district; matches() drops the school-supply noise
    ("City of Mount Vernon",      "cmvnymanagementservices"),             # posts as "City of Mount Vernon NY Management Services"
    # STILL MISSING / NOT ON BIDNET:
    #  - Village of Hastings-on-Hudson: IS on BidNet (joined Empire State
    #    Purchasing Group) but its exact slug wasn't confirmable from a
    #    solicitation URL. Grab it from bidnetdirect.com/new-york/participating-buyers
    #    and add a line here — don't guess (guessing is what 404'd the others).
    #  - City of New Rochelle: NOT on BidNet — runs its own portal (bids show up
    #    on constructconnect/bidpulsar, not Empire). Would need a dedicated scraper.
    #  - Town of Greenburgh: NOT on BidNet — uses the CivicIQ portal (civiciq.com).
    #    Would need a dedicated scraper. Has real traffic work (pavement markings,
    #    milling/resurfacing, engineering consultant services).
]

# ─── New Jersey Purchasing Group (BidNet) ────────────────────────────────────
SOURCE_NEWJERSEY = "New Jersey (BidNet)"   # digest section for NJ BidNet bids

# FALLBACK seed list for the NJ Purchasing Group. scrape_newjersey_all() now
# walks the WHOLE group by enumerating the public participating-buyers directory
# (~50 agencies), so this list is only used if that directory fetch fails — it
# guarantees NJ never silently drops to zero. (name, bidnet slug.)
NEWJERSEY_BIDNET = [
    ("Newark Housing Authority",  "newarkhousingauthority"),   # RFQ-Civil Engineer open Dec 2026
]

# Slugs that appear in /{region}/<slug> links on BidNet but are NOT agencies
# (site nav, auth, marketing). Excluded when enumerating the buyer directory.
_BIDNET_NON_AGENCY = {
    "participating-buyers", "solicitations", "login", "logout", "register",
    "registration", "about", "about-us", "contact", "contact-us", "help",
    "support", "search", "buyer-demo", "vendors", "buyers", "resources",
    "home", "terms", "privacy", "sitemap", "faq", "news", "press-releases",
    "advertising", "pricing", "new-jersey", "new-york",
}


# Extra keywords that count ONLY for the small Westchester/village sources. At
# the village level these phrases are reliably roadway/drainage/sidewalk civil
# work (e.g. "Franklin Courts Infrastructure Improvements"), but they are too
# broad for the big agencies (PANYNJ "Marine Infrastructure", etc.), so they are
# scoped here and NOT added to the shared rfx_common keyword list.
WESTCHESTER_EXTRA_KEYWORDS = (
    "infrastructure improvement", "street reconstruction",
    "road reconstruction", "street improvement", "roadway improvement",
)


def _westchester_matches(*parts: str) -> bool:
    """Shared keyword filter, plus the village-scoped extras above."""
    if matches(*parts):
        return True
    blob = " ".join(p for p in parts if p).lower()
    return any(k in blob for k in WESTCHESTER_EXTRA_KEYWORDS)


def _bidnet_sol_type(title: str, row_text: str = "") -> str:
    """Classify a BidNet listing by solicitation TYPE so the AI classifier can
    tell a professional-services RFP from a construction Bid even when the title
    only names the project (e.g. "Rehabilitation of X Bridge" with no "design"
    word). BidNet pages are title-only to us (bot-blocked), so this type is the
    only reliable design-vs-construction signal we get. Returns 'RFP', 'Bid', ''.
      RFP/RFQ  = professional services (design, engineering, consulting) -> a lead
      IFB/Bid  = sealed low-bid construction -> contractor work"""
    blob = f"{title} {row_text}"
    if re.search(r"\b(RFP|RFQ|request for proposals?|request for qualifications?|"
                 r"request for expressions?)\b", blob, re.I):
        return "RFP"
    if re.search(r"\b(IFB|invitations? for bids?|invitations? to bids?|"
                 r"sealed bids?|notices? to bidders?)\b", blob, re.I):
        return "Bid"
    return ""


def scrape_bidnet_agency(name: str, slug: str, source: str,
                         region: str = "new-york") -> list[dict]:
    """Generic BidNet scraper for one agency landing page. `region` is the
    BidNet purchasing-group path segment: "new-york" (Empire State Purchasing
    Group, the default) or "new-jersey" (New Jersey Purchasing Group). Same
    platform/HTML across groups, so one parser serves Westchester, Suffolk/
    Brookhaven and NJ agencies alike."""
    out = []
    url = f"https://www.bidnetdirect.com/{region}/{slug}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for row in soup.find_all("tr"):
            link = row.find("a", href=True)
            if not link:
                continue
            title = link.get_text(strip=True)
            href = link["href"]
            if href.startswith("/"):
                href = "https://www.bidnetdirect.com" + href
            if not title or len(title) < 5:
                continue
            if _westchester_matches(title):
                row_text = row.get_text(" ", strip=True)
                due = "Unknown"
                dm = re.search(
                    r"clos\w*(?:\s+date)?\s*[:\-]?\s*"
                    r"(\d{1,2}/\d{1,2}/\d{2,4}"
                    r"|[A-Z][a-z]{2,8}\.?\s+\d{1,2},?\s+\d{4})",
                    row_text, re.I)
                if dm:
                    due = dm.group(1)
                r = result(source, name, title, href,
                           due=due, extra=row_text[:160])
                st = _bidnet_sol_type(title, row_text)
                if st:
                    r["sol_type"] = st
                out.append(r)
    except Exception as e:
        print(f"[{name}] Error: {e}")
    import os as _os
    if _os.environ.get("DIAG"):
        print(f"[Westchester DIAG] {name}: {len(out)} match(es) from {url}")
        for r in out:
            print(f"[Westchester DIAG]   type={r.get('sol_type','?')} | "
                  f"{r['title'][:62]}")
    return out


def scrape_westchester_county_portal() -> list[dict]:
    """Westchester County's OWN RFP portal (rfp.westchestergov.com) — a
    separate, official feed from BidNet that carries County RFPs (including
    transportation/transit work) that may not appear on BidNet. Clean table:
    each posting has a 'TYPE : Title' header, description, and Due Date."""
    out = []
    url = "https://rfp.westchestergov.com/rfp/rfps"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=25)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        import datetime as _dt
        today = _dt.date.today()

        for cell in soup.find_all("td"):
            text = cell.get_text(" ", strip=True)
            if not text or "Due Date" not in text:
                continue
            # Title is the leading "REQUEST FOR ... : <name>" up to the first
            # sentence/description break.
            title = ""
            b = cell.find(["b", "strong"])
            if b:
                title = b.get_text(" ", strip=True)
            if not title:
                m = re.match(r"(REQUEST FOR [A-Z ]+:\s*[^.]{5,120})", text)
                title = m.group(1).strip() if m else text[:120]
            title = re.sub(r"\s+", " ", title).strip()

            # Due date
            dm = re.search(
                r"Due Date\s*:?\s*"
                r"([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})", text)
            due = "Unknown"
            keep_date = True
            if dm:
                due = dm.group(1)
                try:
                    d = _dt.datetime.strptime(due, "%b %d, %Y").date()
                    if d < today:
                        keep_date = False   # expired (portal keeps old ones)
                except ValueError:
                    pass
            if not keep_date:
                continue

            if _westchester_matches(title) or _westchester_matches(text):
                r = result(SOURCE_WESTCHESTER, "Westchester County",
                           title, url, due=due)
                # The County portal is an RFP board (titles lead with "REQUEST
                # FOR PROPOSALS/QUALIFICATIONS : …") — mark it so a project-named
                # RFP isn't mistaken for construction.
                st = _bidnet_sol_type(title, text) or "RFP"
                r["sol_type"] = st
                out.append(r)
    except Exception as e:
        print(f"[Westchester County Portal] Error: {e}")

    import os as _os
    if _os.environ.get("DIAG"):
        print(f"[Westchester DIAG] County Portal: {len(out)} match(es) from {url}")
    return out


# How many days back a Tarrytown village-site posting can be and still be
# treated as "probably open" when it shows no inline due date. Tunable.
TARRYTOWN_LOOKBACK_DAYS = 90

# The village site (Granicus/govAccess) 403s a bare request — it wants a full
# browser-looking header set. This is a best-effort attempt to look like a real
# Chrome navigation; if the site uses a JS challenge (Imperva/Incapsula), this
# won't be enough and the source would need to move to Playwright instead.
TARRYTOWN_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tarrytownny.gov/",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
}


TARRYTOWN_URL = "https://www.tarrytownny.gov/home/pages/bids-rfps-rfqs"


def _parse_tarrytown(html: str, diag: bool = False) -> list[dict]:
    """Parse the Village of Tarrytown bids page HTML.

    The page (Granicus/CivicPlus) is a single chronological list with one entry
    per line, formatted 'MM/DD/YYYY: Title' where the leading date is the POSTING
    date. There are no Open/Closed labels and due dates are inconsistent, so:
      - inline due date in the past  -> skip (closed)
      - inline due date today/future -> keep (open)
      - no due date -> keep only if posted within TARRYTOWN_LOOKBACK_DAYS
    Dedup against the BidNet feed happens in rfx_alert's final (title, url) pass.
    """
    import datetime as _dt
    out = []
    today = _dt.date.today()
    n_entries = n_recent = 0
    soup = BeautifulSoup(html, "html.parser")

    # Anchor text -> absolute href, to attach each entry's PDF/detail link.
    anchors = []
    for a in soup.find_all("a", href=True):
        atext = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        href = a["href"]
        if href.startswith("/"):
            href = "https://www.tarrytownny.gov" + href
        if atext:
            anchors.append((atext, href))

    entry_re = re.compile(r"^\s*(\d{1,2}/\d{1,2}/\d{2,4})\s*[:\-]\s*(.+)$")
    due_re = re.compile(
        r"due[:\s]*((?:[A-Z][a-z]{2,8}\.?\s+\d{1,2},?\s*\d{4})"
        r"|(?:\d{1,2}/\d{1,2}/\d{2,4}))", re.I)
    seen = set()
    for raw in soup.get_text("\n").split("\n"):
        line = re.sub(r"\s+", " ", raw).strip()
        m = entry_re.match(line)
        if not m:
            continue
        n_entries += 1
        posted_str, title = m.group(1), m.group(2).strip()
        title = re.split(r"\s+(?:bids?\s+)?due\b", title, maxsplit=1,
                         flags=re.I)[0].strip(" -–—·:,")
        if not title or len(title) < 6:
            continue

        posted = None
        for fmt in ("%m/%d/%Y", "%m/%d/%y"):
            try:
                posted = _dt.datetime.strptime(posted_str, fmt).date()
                break
            except ValueError:
                continue

        due, due_date = "Unknown", None
        dm = due_re.search(line)
        if dm:
            due = dm.group(1).strip()
            for fmt in ("%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y",
                        "%m/%d/%Y", "%m/%d/%y"):
                try:
                    due_date = _dt.datetime.strptime(
                        due.replace(",", ""), fmt.replace(",", "")).date()
                    break
                except ValueError:
                    continue

        if due_date is not None:
            if due_date < today:
                continue                      # closed
        else:
            if posted is None or (today - posted).days > TARRYTOWN_LOOKBACK_DAYS:
                continue                      # too old to assume still open
        n_recent += 1

        if not _westchester_matches(title):
            continue
        key = title.lower()
        if key in seen:
            continue
        seen.add(key)

        link = TARRYTOWN_URL
        for atext, href in anchors:
            if atext in title or title in atext:
                link = href
                break
        out.append(result(SOURCE_WESTCHESTER, "Village of Tarrytown",
                          title, link, date=posted_str, due=due))

    if diag:
        print(f"[Westchester DIAG] Tarrytown Village site: {len(out)} match(es) "
              f"| {n_entries} dated entries parsed, {n_recent} open/recent "
              f"before keyword filter")
        for r in out[:5]:
            print(f"    - {r['title']}  (posted {r['date']}, due {r['due']})")
    return out


async def scrape_tarrytown_village(pw, diag: bool = False) -> list[dict]:
    """Village of Tarrytown's OWN bids page — backstop to the BidNet
    'villageoftarrytown' feed, for anything the village posts only to its own
    site. The site (Granicus) sits behind Cloudflare, so plain requests get a
    'Just a moment...' JS challenge; this loads it in a real browser and waits
    for Cloudflare to clear before parsing."""
    browser = await pw.chromium.launch(headless=True)
    ctx = await browser.new_context(user_agent=HEADERS["User-Agent"],
                                    locale="en-US")
    page = await ctx.new_page()
    html = ""
    try:
        await page.goto(TARRYTOWN_URL, timeout=45000,
                        wait_until="domcontentloaded")
        # Wait out Cloudflare's interstitial: it runs a JS check then swaps in
        # the real page. Poll until the challenge text is gone and real content
        # has loaded (or we run out of tries).
        CHALLENGE = ("just a moment", "security verification",
                     "verify you are human", "checking your browser",
                     "enable javascript and cookies")
        for _ in range(8):
            try:
                await page.wait_for_load_state("networkidle", timeout=6000)
            except Exception:
                pass
            body = (await page.inner_text("body")) or ""
            low = body[:500].lower()
            if (not any(c in low for c in CHALLENGE)
                    and len(body.strip()) > 120):
                break
            await page.wait_for_timeout(2500)
        html = await page.content()
        if diag:
            head = re.sub(r"\s+", " ", (await page.inner_text("body")))[:160]
            cleared = not any(c in head.lower() for c in CHALLENGE)
            print(f"[Tarrytown Village] loaded {len(html)} chars; "
                  f"cloudflare_cleared={cleared}; head={head!r}")
    except PWTimeout:
        print("[Tarrytown Village] Timed out")
    except Exception as e:
        print(f"[Tarrytown Village] Error: {e}")
    finally:
        await browser.close()
    return _parse_tarrytown(html, diag=diag) if html else []


def scrape_westchester_all() -> list[dict]:
    out = []
    for name, slug in WESTCHESTER_BIDNET:
        out += scrape_bidnet_agency(name, slug, SOURCE_WESTCHESTER)
    out += scrape_westchester_county_portal()
    out += scrape_sleepy_hollow()
    out += scrape_greenburgh()
    # NOTE: the Village of Tarrytown and Town of Yorktown sites are
    # Cloudflare-protected, so they're scraped via Playwright in
    # _fetch_playwright_towns (not here).
    return out


def _dedupe_name(s: str) -> str:
    """Clean a BidNet buyer-directory link label. The link text is the logo alt
    plus the visible name, so it arrives like 'Organization logo of Borough of
    Alpha Borough of Alpha' — strip the prefix and collapse the doubling."""
    s = re.sub(r"^\s*Organization logo of\s*", "", s, flags=re.I).strip()
    words = s.split()
    n = len(words)
    if n >= 2 and n % 2 == 0 and words[:n // 2] == words[n // 2:]:
        words = words[:n // 2]
    return " ".join(words)


def _bidnet_group_agencies(region: str) -> list[tuple]:
    """Enumerate (name, slug) for EVERY agency in a BidNet state purchasing group
    from the PUBLIC participating-buyers directory — no login. This is how the NJ
    group is walked in full instead of a hand-picked list."""
    url = f"https://www.bidnetdirect.com/{region}/participating-buyers"
    out, seen = [], set()
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for a in soup.find_all("a", href=True):
            m = re.search(rf"/{re.escape(region)}/([a-z0-9][a-z0-9\-]+)",
                          a["href"], re.I)
            if not m:
                continue
            slug = m.group(1).lower().rstrip("/")
            if slug in _BIDNET_NON_AGENCY or slug in seen:
                continue
            seen.add(slug)
            name = _dedupe_name(re.sub(r"\s+", " ", a.get_text(" ", strip=True)))
            out.append((name or slug, slug))
    except Exception as e:
        print(f"[{region} BidNet] directory error: {e}")
    return out


def scrape_newjersey_all() -> list[dict]:
    """New Jersey Purchasing Group — walk the WHOLE group. Enumerate every agency
    from the public participating-buyers directory (no login) and scrape each
    one's landing page. Falls back to the NEWJERSEY_BIDNET seed list if the
    directory can't be read, so a bad directory fetch can't zero out NJ."""
    import os as _os
    agencies = _bidnet_group_agencies("new-jersey")
    if not agencies:
        agencies = list(NEWJERSEY_BIDNET)
        print("[NJ BidNet] directory unavailable — using seed list")
    if _os.environ.get("DIAG"):
        print(f"[NJ BidNet DIAG] {len(agencies)} agencies enumerated")
    out = []
    for name, slug in agencies:
        out += scrape_bidnet_agency(name, slug, SOURCE_NEWJERSEY,
                                    region="new-jersey")
        time.sleep(0.4)   # polite pacing across ~50 sequential agency fetches
    print(f"[NJ BidNet] {len(agencies)} agencies walked, {len(out)} matched")
    return out


def scrape_suffolk_county() -> list[dict]:
    """Suffolk County's OPEN bids live on BidNet / Empire State Purchasing
    Group (same platform as Brookhaven), NOT on the county's own site. The
    old Playwright scraper hit an informational DPW page and grabbed nav links
    like 'Highway Maintenance' — this replaces it with the real bid feed."""
    out = []
    url = "https://www.bidnetdirect.com/new-york/suffolkcounty"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for row in soup.find_all("tr"):
            link = row.find("a", href=True)
            if not link:
                continue
            title = link.get_text(strip=True)
            href = link["href"]
            if href.startswith("/"):
                href = "https://www.bidnetdirect.com" + href
            if not title or len(title) < 5:
                continue
            if matches(title):
                row_text = row.get_text(" ", strip=True)
                due = "Unknown"
                dm = re.search(
                    r"clos\w*(?:\s+date)?\s*[:\-]?\s*"
                    r"(\d{1,2}/\d{1,2}/\d{2,4}"
                    r"|[A-Z][a-z]{2,8}\.?\s+\d{1,2},?\s+\d{4})",
                    row_text, re.I)
                if dm:
                    due = dm.group(1)
                out.append(result("Suffolk County", "Suffolk County DPW",
                                  title, href, due=due, extra=row_text[:120]))
    except Exception as e:
        print(f"[Suffolk County] Error: {e}")
    return out


def scrape_brookhaven() -> list[dict]:
    out = []
    url = "https://www.bidnetdirect.com/new-york/townofbrookhaven"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        # Bid rows are table rows with a solicitation link
        for row in soup.find_all("tr"):
            link = row.find("a", href=True)
            if not link:
                continue
            title = link.get_text(strip=True)
            href = link["href"]
            if href.startswith("/"):
                href = "https://www.bidnetdirect.com" + href
            if not title or len(title) < 5:
                continue
            if matches(title):
                row_text = row.get_text(" ", strip=True)
                # BidNet rows include the closing date in the row text, e.g.
                # "...Closing 07/14/2026" — pull it into the due field so the
                # digest doesn't show "Unknown". Accept a couple date formats.
                due = "Unknown"
                dm = re.search(
                    r"clos\w*(?:\s+date)?\s*[:\-]?\s*"
                    r"(\d{1,2}/\d{1,2}/\d{2,4}"
                    r"|[A-Z][a-z]{2,8}\.?\s+\d{1,2},?\s+\d{4})",
                    row_text, re.I)
                if dm:
                    due = dm.group(1)
                r = result(SOURCE, "Town of Brookhaven", title, href,
                           due=due, extra=row_text[:160])
                st = _bidnet_sol_type(title, row_text)
                if st:
                    r["sol_type"] = st
                out.append(r)
    except Exception as e:
        print(f"[Brookhaven] Error: {e}")
    return out


# ─── 2. Town of Huntington (own site, static) ─────────────────────────────────

def scrape_huntington() -> list[dict]:
    out = []
    url = "https://www.huntingtonny.gov/Bids/RFPs"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        for link in soup.find_all("a", href=True):
            text = link.get_text(strip=True)
            href = link["href"]
            # Huntington bid links contain "bid=" in the query string
            if "bid=" not in href.lower() and "rfp" not in href.lower():
                continue
            if not text or len(text) < 5:
                continue
            if matches(text):
                # Due date is embedded in the title text, e.g. "(Due Date: 07/17/26)"
                out.append(result(SOURCE, "Town of Huntington", text, href))
    except Exception as e:
        print(f"[Huntington] Error: {e}")
    return out


# ─── 3. Town of Smithtown (News Flash RSS feed, static) ───────────────────────

async def scrape_smithtown(pw, diag: bool = False) -> list[dict]:
    """Smithtown posts bids to its CivicPlus 'News Flash' RSS feed. The whole
    site now sits behind a Cloudflare managed challenge, so plain requests (and
    feedparser) get a 'Just a moment...' JS page instead of XML and silently
    return nothing. So clear Cloudflare in a real browser, then fetch the RSS
    in-page so it rides the cleared cf_clearance cookie and returns raw XML.
    NOTE: this feed is a GENERAL news feed (bids + advisories + announcements),
    so non-solicitation news items are filtered out — otherwise things like
    'Traffic Advisory: Overnight Bridge Maintenance' (a road-closure notice,
    not a bid) leak in as fake opportunities."""
    import feedparser
    feed_url = "https://www.smithtownny.gov/RSSFeed.aspx?ModID=1&CID=All-newsflash.xml"
    # Phrases that mark a NEWS/ADVISORY post rather than a solicitation.
    NEWS_MARKERS = (
        "traffic advisory", "road closure", "lane closure", "detour",
        "advisory:", "press release", "announcement", "reminder",
        "now open", "grand opening", "ribbon cutting", "public hearing",
        "town board", "recap", "celebrat", "award ceremony", "proclamation",
        "holiday", "schedule change", "office closed", "will be closed",
    )
    SOLICIT_MARKERS = ("bid", "rfp", "rfq", "request for", "proposal",
                       "invitation to", "solicitation", "ifb", "rfi",
                       "notice to bidders", "sealed")
    CHALLENGE = ("just a moment", "security verification",
                 "verify you are human", "checking your browser",
                 "enable javascript and cookies")
    raw = ""
    browser = await pw.chromium.launch(headless=True)
    ctx = await browser.new_context(user_agent=HEADERS["User-Agent"],
                                    locale="en-US")
    page = await ctx.new_page()
    try:
        await page.goto("https://www.smithtownny.gov/", timeout=45000,
                        wait_until="domcontentloaded")
        for _ in range(8):
            try:
                await page.wait_for_load_state("networkidle", timeout=6000)
            except Exception:
                pass
            body = (await page.inner_text("body")) or ""
            if (not any(c in body[:500].lower() for c in CHALLENGE)
                    and len(body.strip()) > 120):
                break
            await page.wait_for_timeout(2500)
        # Cloudflare cleared — fetch the RSS in-page (reuses cf_clearance cookie).
        raw = await page.evaluate(
            """async (u) => { try {
                 const r = await fetch(u, {credentials:'include'});
                 return await r.text();
               } catch (e) { return ''; } }""", feed_url)
    except Exception as e:
        print(f"[Smithtown] Error: {e}")
    finally:
        await browser.close()
    if diag:
        head = re.sub(r"\s+", " ", raw)[:120]
        looks_xml = ("<item" in raw.lower() or "<rss" in raw.lower())
        print(f"[Smithtown] fetched {len(raw)} chars; looks_xml={looks_xml}; "
              f"head={head!r}")
    out = []
    if raw:
        feed = feedparser.parse(raw)
        for entry in feed.entries:
            title = entry.get("title", "").strip()
            link = entry.get("link", feed_url)
            summary = entry.get("summary", "")
            blob = f"{title} {summary}".lower()
            # Skip news/advisory posts — they aren't solicitations.
            if any(m in blob for m in NEWS_MARKERS):
                continue
            # Require some solicitation signal so only real bids pass.
            if not any(s in blob for s in SOLICIT_MARKERS):
                continue
            if title and matches(title, summary):
                out.append(result(SOURCE, "Town of Smithtown", title, link,
                                  date=entry.get("published", "")))
    return out


# ─── 4. CivicEngage towns (Riverhead, East Hampton, Southold, Shelter Island) ─
# All four use the identical CivicPlus "Bid Postings" module at /Bids.aspx,
# server-rendered. Bid items are links whose href contains "bidID=".

CIVICENGAGE_TOWNS = [
    ("Town of Riverhead",      "https://www.townofriverheadny.gov/bids.aspx", SOURCE),
    ("Town of East Hampton",   "https://ehamptonny.gov/Bids.aspx", SOURCE),
    ("Town of Southold",       "https://www.southoldtownny.gov/Bids.aspx", SOURCE),
    ("Town of Shelter Island", "https://www.shelterislandtown.gov/Bids.aspx", SOURCE),
    ("Town of Hempstead",      "https://hempsteadny.gov/Bids.aspx", SOURCE_NASSAU),
]


def scrape_civicengage_town(town_name: str, url: str, source: str = SOURCE) -> list[dict]:
    out = []
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        base = url.split("/Bids.aspx")[0].split("/bids.aspx")[0]
        seen_ids = set()
        for link in soup.find_all("a", href=True):
            href = link["href"]
            if "bidid=" not in href.lower():
                continue
            title = link.get_text(strip=True)
            # Skip "Read on" style helper links and dupes of the same bid
            if not title or len(title) < 8:
                continue
            bid_id = href.lower().split("bidid=")[1].split("&")[0]
            if bid_id in seen_ids:
                continue
            if not href.startswith("http"):
                href = base + ("/" if not href.startswith("/") else "") + href.lstrip("/")
            if matches(title):
                seen_ids.add(bid_id)
                out.append(result(source, town_name, title, href))
    except Exception as e:
        print(f"[{town_name}] Error: {e}")
    return out


def scrape_civicengage_all() -> list[dict]:
    out = []
    for name, url, source in CIVICENGAGE_TOWNS:
        out += scrape_civicengage_town(name, url, source)
    return out


# ─── CivicPlus own-site /Bids.aspx scraper (own site, NOT BidNet) ─────────────
# Reusable for any municipality on the CivicPlus "Bid Postings" module. It
# catches BOTH link styles the module uses: standard bidID= posting links, and
# RFPs linked straight to DocumentCenter PDFs.
# CivicPlus shows each bid's deadline below the title as "Closes: <date>"
# (sometimes "Closing:" / "Bid Opening:" / "Due:"). Walk up from the title link
# to the bid's container and pull that date.
_CIVICPLUS_DUE_RE = re.compile(
    r"(?:clos(?:es?|ing)(?:\s+date)?|bid\s+opening|due(?:\s+date)?|deadline)"
    r"\s*:?\s*(\d{1,2}/\d{1,2}/\d{2,4})", re.I)


def _civicplus_due(link) -> str:
    # CivicPlus shows the deadline as "Closes: <date>" just after the title in
    # the bid entry, but the exact nesting varies (ancestor vs sibling block).
    # Primary: scan the text that FOLLOWS the title link in document order (the
    # first Closes/Closing/Due date after it belongs to this bid). Fallback:
    # walk up the ancestors.
    after = ""
    for t in link.find_all_next(string=True):
        after += " " + str(t)
        if len(after) > 1500:
            break
    m = _CIVICPLUS_DUE_RE.search(after)
    if m:
        return m.group(1)
    node = link.parent
    for _ in range(12):
        if node is None:
            break
        m = _CIVICPLUS_DUE_RE.search(node.get_text(" ", strip=True))
        if m:
            return m.group(1)
        node = node.parent
    return "Unknown"


def scrape_civicplus_bids(name: str, base: str, source: str) -> list[dict]:
    out, seen = [], set()
    url = f"{base}/Bids.aspx"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for link in soup.find_all("a", href=True):
            href = link["href"]
            low = href.lower()
            is_bid = "bidid=" in low
            is_doc = "/documentcenter/view/" in low
            if not (is_bid or is_doc):
                continue
            title = link.get_text(" ", strip=True)
            if not title or len(title) < 8:
                continue
            key = low.split("bidid=")[1].split("&")[0] if is_bid else low
            if key in seen:
                continue
            seen.add(key)
            href = urljoin(url, href)
            if matches(title):
                out.append(result(source, name, title, href,
                                  due=_civicplus_due(link)))
    except Exception as e:
        print(f"[{name}] Error: {e}")
    # "N match(es) of M bids" — M=0 means the page had no bid links (empty or
    # parse miss); M>0 with N=0 means bids exist but none hit our keywords.
    print(f"[{name}] {len(out)} match(es) of {len(seen)} bids from {url}")
    return out


# Tarrytown's neighbor — a steady source of civil/traffic/environmental design
# RFPs (streetscapes, RiverWalk, sewer studies).
def scrape_sleepy_hollow() -> list[dict]:
    return scrape_civicplus_bids("Village of Sleepy Hollow",
                                 "https://www.sleepyhollowny.gov",
                                 SOURCE_WESTCHESTER)


# Town of Greenburgh — CONTAINS Tarrytown/Sleepy Hollow. Posts to its own
# CivicPlus Bids page (greenburghny.com/Bids.aspx), with heavy civil/traffic
# work: roadway/intersection studies, sidewalk design, water, pump stations.
def scrape_greenburgh() -> list[dict]:
    return scrape_civicplus_bids("Town of Greenburgh",
                                 "https://greenburghny.com",
                                 SOURCE_WESTCHESTER)


# ─── Town of Yorktown (own site — custom bids table, behind Cloudflare) ──────
# yorktownny.gov/bids_rfps renders one HTML table (Title | Closing Date |
# Status | Files | View). The site sits behind a Cloudflare challenge, so plain
# requests get a "Just a moment..." page — load it in a real browser and wait
# the challenge out, then parse the table. Keep only rows whose Status says Open.
def _parse_yorktown(html: str, diag: bool = False) -> list[dict]:
    # Yorktown groups its bids table under collapsible section HEADERS (OPEN /
    # CLOSED / AWARDED / CANCELLED), so a row does NOT carry its own "Open"
    # label. Instead, treat a row as OPEN when its closing date is today or
    # later. Closed/awarded rows have past dates; rows with no date aren't live
    # solicitations.
    import datetime as _dt
    out = []
    base = "https://yorktownny.gov"
    today = _dt.date.today()
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.find_all("tr")
    for row in rows:
        cells = row.find_all(["td", "th"])
        if len(cells) < 2:
            continue
        texts = [c.get_text(" ", strip=True) for c in cells]
        title = texts[0].strip()
        if not title or len(title) < 8:
            continue
        full = " ".join(texts)
        dm = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", full)
        if not dm:
            continue                        # no closing date -> not a live row
        mo, da, yr = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
        yr += 2000 if yr < 100 else 0
        try:
            close = _dt.date(yr, mo, da)
        except ValueError:
            continue
        if close < today:                   # past deadline -> closed
            continue
        due = f"{dm.group(1)}/{dm.group(2)}/{dm.group(3)}"
        link = row.find("a", href=True)
        href = urljoin(base + "/bids_rfps", link["href"]) if link \
            else base + "/bids_rfps"
        if matches(title):
            out.append(result(SOURCE_WESTCHESTER, "Town of Yorktown",
                              title, href, due=due))
    if diag:
        print(f"[Yorktown] parsed {len(rows)} table rows, {len(out)} open match(es)")
    return out


async def scrape_yorktown(pw, diag: bool = False) -> list[dict]:
    url = "https://yorktownny.gov/bids_rfps"
    CHALLENGE = ("just a moment", "security verification",
                 "verify you are human", "checking your browser",
                 "enable javascript and cookies")
    browser = await pw.chromium.launch(headless=True)
    ctx = await browser.new_context(user_agent=HEADERS["User-Agent"],
                                    locale="en-US")
    page = await ctx.new_page()
    html = ""
    try:
        await page.goto(url, timeout=45000, wait_until="domcontentloaded")
        for _ in range(8):
            try:
                await page.wait_for_load_state("networkidle", timeout=6000)
            except Exception:
                pass
            body = (await page.inner_text("body")) or ""
            if (not any(c in body[:500].lower() for c in CHALLENGE)
                    and len(body.strip()) > 120):
                break
            await page.wait_for_timeout(2500)
        html = await page.content()
        if diag:
            head = re.sub(r"\s+", " ", (await page.inner_text("body")))[:160]
            cleared = not any(c in head.lower() for c in CHALLENGE)
            print(f"[Yorktown] loaded {len(html)} chars; "
                  f"cloudflare_cleared={cleared}")
    except Exception as e:
        print(f"[Yorktown] Error: {e}")
    finally:
        await browser.close()
    results = _parse_yorktown(html, diag=diag) if html else []
    print(f"[Yorktown] {len(results)} match(es)")
    return results


# ─── Town of Oyster Bay (WordPress "Doing Business" page, static) ─────────────
# The page carries two HTML tables: "Available Bids" (bid no. -> PDF link,
# description, due/opening date) and "RFPs for Professional Services".

def scrape_oyster_bay() -> list[dict]:
    out = []
    url = "https://oysterbaytown.com/doing-business-with-the-town/"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        import datetime as _dt
        today = _dt.date.today()
        date_pat = re.compile(r"([A-Z][a-z]{2,8})\s+(\d{1,2}),?\s+(\d{4})")

        for row in soup.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) < 2:
                continue
            texts = [c.get_text(" ", strip=True) for c in cells]
            link = row.find("a", href=True)
            href = link["href"] if link else url
            if href.startswith("/"):
                href = "https://oysterbaytown.com" + href

            # Bids table: [bid_no, description, due/opening] — RFP table:
            # [rfp title, department, release, due]. Due date is the LAST
            # date in the row; title is the longest descriptive cell.
            full = " ".join(texts)
            dm = date_pat.findall(full)
            due = f"{dm[-1][0]} {dm[-1][1]}, {dm[-1][2]}" if dm else ""
            # Skip rows whose due date already passed
            if due:
                try:
                    d = _dt.datetime.strptime(due, "%B %d, %Y").date()
                    if d < today:
                        continue
                except ValueError:
                    pass
            title = max(texts, key=len).strip()
            title = date_pat.sub("", title).strip(" -–·")
            if not title or len(title) < 8:
                continue
            bid_no = texts[0][:40] if texts[0] != title else ""
            if matches(title):
                out.append(result(SOURCE_NASSAU, "Town of Oyster Bay", title, href,
                                  due=due or "Unknown", extra=bid_no))
    except Exception as e:
        print(f"[Oyster Bay] Error: {e}")
    return out


# ─── Town of Islip (login portal, Playwright + stored credentials) ────────────
# bids.islipny.gov requires a (free) vendor account even to VIEW the bid list.
# Register at https://bids.islipny.gov -> Create an Account, then provide the
# credentials via environment variables (locally with setx, on GitHub as
# repository secrets — never in code):
#   ISLIP_EMAIL     your registered email
#   ISLIP_PASSWORD  your portal password
# If the credentials are absent, this source skips itself silently.
# Post-login page structure is a first pass — run with DIAG=1 if it returns 0
# to dump what the logged-in page actually shows.

async def scrape_islip(pw, diag: bool = False) -> list[dict]:
    import os as _os
    email = _os.environ.get("ISLIP_EMAIL", "")
    password = _os.environ.get("ISLIP_PASSWORD", "")
    if not email or not password:
        print("[Islip] ISLIP_EMAIL/ISLIP_PASSWORD not set — skipping.")
        return []

    out = []
    browser = await pw.chromium.launch(headless=True)
    ctx = await browser.new_context(user_agent=HEADERS["User-Agent"])
    page = await ctx.new_page()
    try:
        await page.goto("https://bids.islipny.gov/", timeout=35000,
                        wait_until="domcontentloaded")
        await page.wait_for_timeout(1500)

        # Log in (AJAX auth -> authenticateAPI.php sets a session cookie).
        email_box = await page.query_selector("input[type='email']")
        pass_box = await page.query_selector("input[type='password']")
        if not (email_box and pass_box):
            print("[Islip] login form not found — skipping.")
            return []

        auth_ok = {"v": False}

        async def _on_response(resp):
            if "authenticate" in resp.url.lower():
                try:
                    import json as _json
                    data = _json.loads(await resp.text())
                    auth_ok["v"] = str(data.get("status")) == "1"
                except Exception:
                    pass
        page.on("response", lambda r: asyncio.create_task(_on_response(r)))

        await email_box.click()
        await email_box.type(email, delay=25)
        await pass_box.click()
        await pass_box.type(password, delay=25)
        btn = await page.query_selector("button[type='submit'], "
                                        "button:has-text('Login')")
        if btn:
            await btn.click()
        else:
            await pass_box.press("Enter")
        await page.wait_for_timeout(3500)

        if not auth_ok["v"]:
            print("[Islip] login failed — check ISLIP_EMAIL/ISLIP_PASSWORD.")
            return []

        # After login, the Bids and RFP/RFQ tabs load bidView links.
        # ?page=main&type=bids and &type=rfp are the two listings.
        seen_ids = set()
        for list_url in ("https://bids.islipny.gov/?page=main&type=bids",
                         "https://bids.islipny.gov/?page=main&type=rfp"):
            try:
                await page.goto(list_url, timeout=25000,
                                wait_until="domcontentloaded")
                await page.wait_for_timeout(2500)
            except Exception:
                continue

            for link in await page.query_selector_all("a[href*='bidView']"):
                text = (await link.inner_text()).strip()
                href = await link.get_attribute("href") or ""
                m = re.search(r"id=(\d+)", href)
                bid_id = m.group(1) if m else href
                if bid_id in seen_ids:
                    continue
                if not href.startswith("http"):
                    href = "https://bids.islipny.gov/" + href.lstrip("/")
                # First line of the link text is the bid title; the rest is
                # posted/closes dates and description.
                title = text.split("\n")[0].strip()
                # Pull the closing date if present.
                dm = re.search(r"closes?:\s*(\d{1,2}/\d{1,2}/\d{2,4})",
                               text, re.I)
                due = dm.group(1) if dm else "Unknown"
                if title and matches(text):
                    seen_ids.add(bid_id)
                    out.append(result(SOURCE, "Town of Islip", title, href,
                                      due=due))

        if diag:
            print(f"[Islip DIAG] logged in OK, harvested {len(out)} matches")

    except PWTimeout:
        print("[Islip] Timed out")
    except Exception as e:
        print(f"[Islip] Error: {e}")
    finally:
        await browser.close()
    print(f"[Islip] {len(out)} matches")
    return out


# ─── Town of North Hempstead (Revize CMS bids page, static) ───────────────────
# Rows pair a bid-number link (usually a PDF) with a description and two dates.
# The page lists both open and long-closed bids, so we keep only rows whose Due
# Date is today or later.

def scrape_north_hempstead() -> list[dict]:
    out = []
    url = "https://www.northhempsteadny.gov/departments/purchasing/bids___rfps/index.php"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        import datetime as _dt
        today = _dt.date.today()

        for li in soup.find_all("li"):
            link = li.find("a", href=True)
            if not link:
                continue
            full = li.get_text(" ", strip=True)
            # Real bid rows carry release+due dates; nav-menu <li> blobs don't.
            # Requiring 2+ dates (and a sane length) excludes the site menus.
            dates = re.findall(r"[A-Z][a-z]{2,8}\s+\d{1,2},\s+\d{4}", full)
            if len(dates) < 2 or len(full) > 400:
                continue
            bid_no = link.get_text(strip=True)
            desc = full
            if bid_no and full.startswith(bid_no):
                desc = full[len(bid_no):].strip()
            due = dates[-1]
            # Skip closed bids (due date in the past)
            if due:
                try:
                    d = _dt.datetime.strptime(due, "%B %d, %Y").date()
                    if d < today:
                        continue
                except ValueError:
                    pass
            # Title = the description with dates/times stripped off the end.
            title = re.split(r"\s+[A-Z][a-z]{2,8}\s+\d{1,2},\s+\d{4}", desc)[0].strip()
            if not title or len(title) < 6:
                continue
            href = link["href"]
            if href.startswith("/"):
                href = "https://www.northhempsteadny.gov" + href
            elif not href.startswith("http"):
                href = "https://www.northhempsteadny.gov/" + href
            if matches(title):
                out.append(result(SOURCE_NASSAU, "Town of North Hempstead", title, href,
                                  due=due or "Unknown", extra=bid_no))
    except Exception as e:
        print(f"[North Hempstead] Error: {e}")
    return out


# ─── 5. Town of Babylon (Bid Portal, Playwright) ──────────────────────────────

async def scrape_babylon(pw) -> list[dict]:
    out = []
    browser = await pw.chromium.launch(headless=True)
    ctx = await browser.new_context(user_agent=HEADERS["User-Agent"])
    page = await ctx.new_page()
    try:
        await page.goto("https://bidsapp.townofbabylon.com/Bid?statusId=2", timeout=30000)
        await page.wait_for_load_state("networkidle", timeout=20000)
        # Babylon uses a DevExtreme list widget — wait for the bid links to appear
        try:
            await page.wait_for_selector("a[href*='/Bid/Bid/']", timeout=15000)
        except PWTimeout:
            pass
        await page.wait_for_timeout(1500)

        # Bid links are plain anchors: /Bid/Bid/NNN with title text
        for link in await page.query_selector_all("a[href*='/Bid/Bid/']"):
            title = (await link.inner_text()).strip()
            href = await link.get_attribute("href") or ""
            if not href.startswith("http"):
                href = "https://bidsapp.townofbabylon.com" + href
            if title and len(title) >= 5 and matches(title):
                out.append(result(SOURCE, "Town of Babylon", title, href))
    except PWTimeout:
        print("[Babylon] Timed out waiting for bid app")
    except Exception as e:
        print(f"[Babylon] Error: {e}")
    finally:
        await browser.close()
    return out


# ─── 6. Town of Southampton (ProcureWare, Playwright) ─────────────────────────
# ProcureWare is a JS single-page app; the public bid list renders client-side.
# Selectors here are a first pass — if this returns 0 with bids visibly open on
# the site, run this file with DIAG=1 to dump what Playwright sees:
#   set DIAG=1 && py rfx_suffolk_towns.py      (Windows cmd)

async def scrape_southampton(pw, diag: bool = False) -> list[dict]:
    out = []
    browser = await pw.chromium.launch(headless=True)
    ctx = await browser.new_context(user_agent=HEADERS["User-Agent"])
    page = await ctx.new_page()
    try:
        # NOTE: do NOT wait for networkidle here — ProcureWare polls constantly
        # and never goes idle, which made the old version time out every run.
        await page.goto("https://southampton.procureware.com/bids",
                        timeout=45000, wait_until="domcontentloaded")
        # Wait for the bid table if it shows up; proceed either way.
        try:
            await page.wait_for_selector("table tbody tr", timeout=20000)
        except PWTimeout:
            pass
        await page.wait_for_timeout(4000)  # SPA — give the XHR data time to render

        # ProcureWare typically renders bids as table rows with a detail link.
        rows = await page.query_selector_all("table tbody tr")
        if not rows:
            rows = await page.query_selector_all("tr")

        for row in rows:
            full_text = (await row.inner_text()).strip()
            if not full_text or len(full_text) < 8:
                continue
            # Skip closed/awarded bids — the table lists bid history, not just
            # open opportunities, and a bid's DEPARTMENT column (e.g. "Highway
            # Department") was matching keywords even for unrelated bulkhead/
            # building jobs. So: match on the TITLE cell only, and skip if the
            # row shows a closed/awarded status anywhere.
            if re.search(r"awarded|closed to bidding|cancel(?:l)?ed", full_text, re.I):
                continue

            link_el = await row.query_selector("a")
            href = (await link_el.get_attribute("href")) if link_el else ""
            if href and not href.startswith("http"):
                href = "https://southampton.procureware.com" + href

            cells = await row.query_selector_all("td")
            # First cell is usually the bid number (the link); title is
            # typically the next non-empty cell.
            title = ""
            for cell in cells[1:4]:
                t = (await cell.inner_text()).strip()
                if t and not re.match(r"^BP\d", t):
                    title = t
                    break
            if not title:
                title = full_text.split("\n")[0][:160]

            if matches(title):
                out.append(result(SOURCE, "Town of Southampton", title,
                                  href or "https://southampton.procureware.com/bids"))

    except PWTimeout:
        print("[Southampton] Timed out waiting for ProcureWare")
    except Exception as e:
        print(f"[Southampton] Error: {e}")
    finally:
        # Diagnostic dump runs even if scraping above failed, so a timeout
        # still tells us what (if anything) rendered.
        if diag:
            try:
                n_tables = len(await page.query_selector_all("table"))
                n_rows = len(await page.query_selector_all("tr"))
                links = await page.query_selector_all("a[href]")
                body_len = len(await page.inner_text("body"))
                print(f"[Southampton DIAG] tables={n_tables} rows={n_rows} "
                      f"links={len(links)} body_chars={body_len}")
                count = 0
                for link in links:
                    t = (await link.inner_text()).strip().replace("\n", " ")
                    h = await link.get_attribute("href") or ""
                    if len(t) >= 8 and count < 30:
                        print(f"  [{count:02d}] {t[:80]} -> {h[:90]}")
                        count += 1
            except Exception as de:
                print(f"[Southampton DIAG] dump failed: {de}")
        await browser.close()
    return out


# ─── Runner ───────────────────────────────────────────────────────────────────

async def _fetch_playwright_towns(diag: bool = False) -> list[dict]:
    async with async_playwright() as pw:
        (babylon, southampton, islip, tarrytown, smithtown,
         yorktown) = await asyncio.gather(
            scrape_babylon(pw),
            scrape_southampton(pw, diag=diag),
            scrape_islip(pw, diag=diag),
            scrape_tarrytown_village(pw, diag=diag),
            scrape_smithtown(pw, diag=diag),
            scrape_yorktown(pw, diag=diag),
        )
    return (babylon + southampton + islip + tarrytown + smithtown
            + yorktown)


def get_all_suffolk_town_results() -> list[dict]:
    """Call this from rfx_alert.py — returns combined results from all towns."""
    import os
    diag = bool(os.environ.get("DIAG"))
    static_results = (
        scrape_suffolk_county()
        + scrape_westchester_all()
        # NJ BidNet disabled — focusing on NY BidNet (private NY work comes via
        # the BidNet alert emails). To re-enable, uncomment the line below.
        # + scrape_newjersey_all()
        + scrape_brookhaven()
        + scrape_huntington()
        + scrape_civicengage_all()
        + scrape_north_hempstead()
        + scrape_oyster_bay()
    )
    playwright_results = asyncio.run(_fetch_playwright_towns(diag=diag))
    all_results = static_results + playwright_results
    print(f"[Suffolk Towns] static (Brookhaven/Huntington/4x CivicEngage"
          f"+Hempstead/NorthHempstead/OysterBay/Westchester-BidNet/"
          f"SleepyHollow/Greenburgh): {len(static_results)} | "
          f"Playwright (Babylon/Southampton/Islip/Tarrytown-village/"
          f"Smithtown/Yorktown): {len(playwright_results)}")
    return all_results


# ─── Standalone test ──────────────────────────────────────────────────────────

if __name__ == "__main__":
    results = get_all_suffolk_town_results()
    print(f"\nTotal keyword-matched results: {len(results)}\n")
    for r in results:
        print(f"[{r['agency']}] {r['title']}")
        print(f"  URL: {r['url']}")
        print()