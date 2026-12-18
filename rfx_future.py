"""
rfx_future.py
Upcoming / not-yet-advertised opportunities — a "Future RFPs" heads-up section.

Sources:
  - NYSDOT Preliminary Advertisements
    https://www.dot.ny.gov/doing-business/opportunities/eng-preliminaryad
  - NYC DOT Future RFPs
    https://a841-dotwebpcard01.nyc.gov/RFP/Home/Future

These are opportunities that HAVEN'T been formally advertised yet — they give
lead time to position/team before the real solicitation drops. They flow into
the digest under a "Future RFPs" section, same format as every other source,
and pass through the same keyword filter and (if enabled) the classifier.

Because these are pre-advertisement, most won't have a firm "due" date — they
carry an ESTIMATED RELEASE date instead, shown in the due field labeled as est.
"""

import re
import datetime as dt

import requests

from rfx_common import matches, result

SOURCE = "Future RFPs"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RFxMonitor/1.0"}

NYSDOT_PRELIM_URL = "https://bc.dot.ny.gov/Engineering/PreliminaryAds"
NYSDOT_DESIGNBUILD_URL = ("https://dot.ny.gov/divisions/engineering/"
                          "project-management/resources")
NYCDOT_FUTURE_URL = "https://a841-dotwebpcard01.nyc.gov/RFP/Home/Future"
NYCDOT_CURRENT_URL = "https://a841-dotwebpcard01.nyc.gov/RFP/Home/Current"


# ─── NYSDOT Preliminary Advertisements ────────────────────────────────────────
def fetch_nysdot_prelim() -> list[dict]:
    """NYSDOT Preliminary Ads — upcoming/not-yet-advertised consultant work.

    NYSDOT moved these (Dec 2026) to the bc.dot.ny.gov Business Center app. Same
    table as the current Detailed Ads, just the Preliminary tab (no deadline yet,
    they're pre-advertisement). Parsing is shared with the Detailed-Ads scraper
    via rfx_common.parse_bc_dot_ads(is_preliminary=True)."""
    from rfx_common import parse_bc_dot_ads
    headers = dict(HEADERS)
    headers["X-Requested-With"] = "XMLHttpRequest"
    headers["Referer"] = ("https://bc.dot.ny.gov/?category=engineering"
                          "&tab=Preliminary+Ads")
    try:
        r = requests.get(NYSDOT_PRELIM_URL, headers=headers, timeout=40)
        r.raise_for_status()
    except Exception as e:
        print(f"[Future/NYSDOT] error: {e}")
        return []

    out = parse_bc_dot_ads(r.text, SOURCE, "NYSDOT (Preliminary)",
                           is_preliminary=True)
    # Preliminary ads carry no deadline — label the due field as a heads-up.
    for item in out:
        if item.get("due") in ("Unknown", "", None):
            item["due"] = "Upcoming (pre-ad)"

    print(f"[Future/NYSDOT] {len(out)} upcoming")
    return out


# ─── NYSDOT Potential Design-Build Projects ───────────────────────────────────
def fetch_nysdot_designbuild() -> list[dict]:
    """NYSDOT's 'Potential Design-Build Projects' page — upcoming DB projects
    not yet formally advertised. A different pipeline from the consultant ads,
    and a strong early-warning signal for the Future RFPs section.
    Structure unknown at build time (page is robots-blocked from preview), so
    this harvests project links + headings generously and dumps structure under
    DIAG so the first run can be tuned precisely."""
    import os as _os
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        print("[Future/DB] beautifulsoup4 not installed — skipping.")
        return []
    try:
        r = requests.get(NYSDOT_DESIGNBUILD_URL, headers=HEADERS, timeout=40)
        r.raise_for_status()
    except Exception as e:
        print(f"[Future/DB] error: {e}")
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    out, seen = [], set()

    # A REAL design-build project entry names a specific project: it contains a
    # PIN (e.g. X727.07) or a project/route number (e.g. X72707), plus a project
    # name. The page's own title, headings, and nav links ("NYSDOT Design Build
    # Projects", "Potential Design-Build Projects", "Bridge Manuals") do NOT
    # carry a PIN — that's how we tell a project from page chrome.
    # NYSDOT PINs come letter-prefixed (X727.07) OR all-numeric (5512.34,
    # 8216.87). Match both so numeric-PIN projects aren't missed.
    PIN_RE = re.compile(r"\b(?:PIN\s*)?(?:[A-Z]\d{3}\.?\d{2,3}|\d{4}\.\d{2,3})\b")

    # Page-chrome titles/headings to reject outright (these were showing up as
    # fake "projects" because they contain the words design/build/bridge).
    CHROME_RE = re.compile(
        r"^(?:nysdot\s+)?(?:potential\s+)?design[\s\-]?build\s+projects?$"
        r"|^bridge manuals|^potential design-build projects$"
        r"|^home$|^contact|^about|^search|^site map|^accessibility|^privacy"
        r"|^business center|^doing business|^opportunities$",
        re.I)

    candidates = []
    # (a) links to individual project sub-pages: /potential-design-build-
    #     projects/<Project Name> — these ARE the projects, PIN or not.
    for a in soup.find_all("a", href=True):
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        href = a["href"]
        if len(txt) < 6 or CHROME_RE.search(txt):
            continue
        is_project_link = re.search(
            r"/potential-design-build-projects/.+", href, re.I)
        if is_project_link or PIN_RE.search(txt):
            if not href.startswith("http"):
                href = "https://dot.ny.gov" + (
                    href if href.startswith("/") else "/" + href)
            candidates.append((txt, href))
    # (b) table/list rows OR headings that name a project WITH a PIN. On the
    #     new Drupal page (divisions/engineering/project-management/resources)
    #     the potential projects render as headings (h4/h5), e.g.
    #     "PIN X727.07 - Cross Bronx Expressway (CBE)", so scan headings too.
    for h in soup.find_all(["td", "li", "tr", "p", "h3", "h4", "h5", "h6"]):
        txt = re.sub(r"\s+", " ", h.get_text(" ", strip=True)).strip()
        if 12 <= len(txt) <= 200 and PIN_RE.search(txt) \
                and not CHROME_RE.search(txt):
            candidates.append((txt, NYSDOT_DESIGNBUILD_URL))

    if _os.environ.get("DIAG"):
        print(f"[DB DIAG] http={r.status_code} body_chars={len(r.text)} "
              f"raw_candidates={len(candidates)}")
        for txt, href in candidates[:20]:
            print(f"[DB DIAG]   {txt[:80]!r} -> {href[:70]}")
        if not candidates:
            alllinks = [a.get_text(' ', strip=True) for a in soup.find_all('a')]
            print(f"[DB DIAG] 0 candidates; page has {len(alllinks)} links, "
                  f"sample:")
            for lk in alllinks[:25]:
                if lk.strip():
                    print(f"[DB DIAG]     {lk[:70]!r}")

    for txt, href in candidates:
        # Dedupe: prefer the project's sub-page path as the key (so multiple
        # links to the SAME project — one with a PIN, one just the name —
        # collapse into one). Fall back to the PIN, then the text.
        subpage_m = re.search(
            r"/potential-design-build-projects/([^/?#]+)", href, re.I)
        pin_m = PIN_RE.search(txt)
        if subpage_m:
            key = subpage_m.group(1).lower()
        elif pin_m:
            key = re.sub(r"[^A-Z0-9]", "", pin_m.group(0).upper()).replace("PIN", "")
        else:
            key = txt.lower()[:60]
        if key in seen:
            continue
        seen.add(key)
        # Don't keyword-gate here: every NYSDOT design-build project is major
        # transportation infrastructure (a high-value BD lead), and proper-noun
        # names like "Cross Bronx Expressway" won't always contain a keyword.
        # Candidates already passed the PIN + anti-chrome filters, so they're
        # real projects — surface them all.
        out.append(result(SOURCE, "NYSDOT (Design-Build)", txt[:150], href,
                          due="Potential — not yet advertised"))

    print(f"[Future/DB] {len(out)} potential design-build")
    return out


# ─── NYC DOT Future RFPs ──────────────────────────────────────────────────────
def fetch_nycdot_future() -> list[dict]:
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        print("[Future/NYCDOT] beautifulsoup4 not installed — skipping.")
        return []
    try:
        r = requests.get(NYCDOT_FUTURE_URL, headers=HEADERS, timeout=40)
        r.raise_for_status()
    except Exception as e:
        print(f"[Future/NYCDOT] error: {e}")
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    out, seen = [], set()

    # Clean table: Project ID | Description | Type of Service | Est. Release |
    # Solicitation Method. Row order matches those columns.
    for row in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
        if len(cells) < 4:
            continue
        proj_id, desc, svc, release = cells[0], cells[1], cells[2], cells[3]
        if not desc or desc.lower() == "project description":
            continue  # header row
        title = f"{desc}" + (f" [{svc}]" if svc else "")
        key = proj_id or desc
        if key in seen:
            continue
        # The entire NYC DOT Future RFP page is transportation/bridge design
        # work (TD = Total Design, CSS = Construction Support Services, REI =
        # Resident Engineering Inspection — all in scope, and "BR" = bridge).
        # So list every row rather than keyword-filtering, which would drop
        # abbreviated titles like "21st Ave RR BR".
        seen.add(key)
        out.append(result(SOURCE, "NYC DOT (Future)", title,
                          NYCDOT_FUTURE_URL,
                          due=f"Est. release {release}" if release else "",
                          extra=proj_id))

    print(f"[Future/NYCDOT] {len(out)} upcoming")
    return out


# ─── NYC DOT Current RFPs (open now, own PCARD portal) ────────────────────────
# Same table format as the Future page. Per NYC DOT: "RFPs are removed from this
# webpage the day after the RFP due date" — so everything here is genuinely
# open. Tagged as a normal current source (NOT the Future heads-up section),
# so these land in a dated "NYC DOT" section like any other live opportunity.

def fetch_nycdot_current() -> list[dict]:
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        print("[NYCDOT Current] beautifulsoup4 not installed — skipping.")
        return []
    try:
        r = requests.get(NYCDOT_CURRENT_URL, headers=HEADERS, timeout=40)
        r.raise_for_status()
    except Exception as e:
        print(f"[NYCDOT Current] error: {e}")
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    out, seen = [], set()

    for row in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
        if len(cells) < 4:
            continue
        proj_id, desc, svc = cells[0], cells[1], cells[2]
        # The Current page carries a Due Date column; grab the last date-looking
        # cell as the due date (columns can shift slightly vs. Future).
        due = ""
        for c in cells[3:]:
            if re.search(r"\d{1,2}/\d{1,2}/\d{2,4}", c):
                due = c
        if not desc or desc.lower() == "project description":
            continue  # header row
        title = f"{desc}" + (f" [{svc}]" if svc else "")
        key = proj_id or desc
        if key in seen:
            continue
        # Entire page is NYC DOT transportation/bridge design work — list all.
        seen.add(key)
        out.append(result("NYC DOT", "NYC DOT", title, NYCDOT_CURRENT_URL,
                          due=due or "Unknown", extra=proj_id))

    print(f"[NYCDOT Current] {len(out)} open")
    return out


def get_future_results() -> list[dict]:
    """Called from rfx_alert.py — combined upcoming opportunities."""
    return (fetch_nysdot_prelim()
            + fetch_nysdot_designbuild()
            + fetch_nycdot_future())


def get_current_results() -> list[dict]:
    """Called from rfx_alert.py — NYC DOT's currently-advertised RFPs."""
    return fetch_nycdot_current()


if __name__ == "__main__":
    rows = get_future_results()
    print(f"\nTotal future opportunities: {len(rows)}\n")
    for r in rows:
        print(f"[{r['agency']}] {r['title']}")
        print(f"   {r.get('due','')}\n   {r['url']}\n")
