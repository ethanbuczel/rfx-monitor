"""
rfx_probe.py  — one-off diagnostic, run on your PC the usual way:

    py rfx_probe.py

Writes nothing, changes nothing. Two parts:

  PART 1 (NYSDOT new site): NYSDOT moved consultant ads to a JavaScript app at
  bc.dot.ny.gov. The ad list is loaded by a background API call. This opens the
  Detailed-Ads and Preliminary-Ads pages in a real browser (patchright) and
  RECORDS the network/API calls so we can find the JSON endpoint that returns
  the ads — then the scraper can hit that directly, no browser needed at runtime.

  PART 2 (BidNet): can we auto-discover every agency in a state purchasing group
  from the public "participating-buyers" directory, no login? If yes, we catch a
  lot more without touching credentials.

Run it and send back everything it prints.
"""

import re
import requests

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/125.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}

try:
    from bs4 import BeautifulSoup
    HAVE_BS4 = True
except ImportError:
    HAVE_BS4 = False


# ─── PART 1: NYSDOT bc.dot.ny.gov — capture the API the JS app calls ──────────
NYSDOT_PAGES = {
    "Detailed Ads (current RFQs)":
        "https://bc.dot.ny.gov/?category=engineering&tab=Detailed+Ads",
    "Preliminary Ads (future/early warning)":
        "https://bc.dot.ny.gov/?category=engineering&tab=Preliminary+Ads",
}


def capture_api(label, url):
    print("\n" + "-" * 76)
    print(f"[NYSDOT] {label}")
    print(f"    {url}")
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        print("    patchright NOT installed — run:  py -m pip install patchright")
        print("    then:  py -m patchright install chrome")
        return

    data_calls = []   # (status, content-type, url, body-head)

    def on_response(resp):
        try:
            u = resp.url
            ct = (resp.headers or {}).get("content-type", "")
            looks_data = ("json" in ct.lower()
                          or re.search(r"/api/|/rest/|graphql|\.json(\?|$)|"
                                       r"opportunit|/ads?(\?|/|$)|detailed|"
                                       r"preliminar|solicit", u, re.I))
            if looks_data and "bc.dot.ny.gov" in u:
                body = ""
                try:
                    if "json" in ct.lower():
                        body = resp.text()[:700]
                except Exception:
                    body = "(body not readable)"
                data_calls.append((resp.status, ct.split(";")[0], u, body))
        except Exception:
            pass

    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir="./_probe_profile", headless=True,
                no_viewport=True, channel="chrome")
            page = ctx.new_page()
            page.on("response", on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(6000)
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            body_txt = re.sub(r"\s+", " ",
                              page.inner_text("body") if page.query_selector("body") else "")
            final = page.url
            ctx.close()
    except Exception as e:
        print(f"    PATCHRIGHT FAILED: {e}")
        return

    print(f"    final url    : {final}")
    print(f"    page text    : {len(body_txt):,} chars")
    dnums = sorted(set(re.findall(r"\bD0\d{5}\b", body_txt)))
    pins = sorted(set(re.findall(r"\b([A-Z]{2,4}\d{2}\.\d{2,3}[A-Z0-9.]*)\b", body_txt)))[:8]
    print(f"    D0 numbers   : {dnums or 'none'}")
    print(f"    PIN-like     : {pins or 'none'}")
    print(f"    text head    : {body_txt[:220]!r}")
    print(f"    >>> DATA / API CALLS captured: {len(data_calls)}")
    for status, ct, u, body in data_calls:
        print(f"      [{status}] {ct}")
        print(f"        {u}")
        if body:
            print(f"        body head: {body[:400]!r}")


# ─── PART 2: BidNet participating-buyers directory (no login) ────────────────
BIDNET_DIRS = {
    "New Jersey buyers":
        "https://www.bidnetdirect.com/new-jersey/participating-buyers",
    "New York buyers":
        "https://www.bidnetdirect.com/new-york/participating-buyers",
}


def probe_bidnet_dir(label, url):
    print("\n" + "-" * 76)
    print(f"[BidNet] {label}")
    print(f"    {url}")
    try:
        r = requests.get(url, headers=HEADERS, timeout=40, allow_redirects=True)
    except Exception as e:
        print(f"    REQUEST FAILED: {e}")
        return
    print(f"    status: {r.status_code} | final: {r.url} | {len(r.text):,} bytes")
    if not HAVE_BS4:
        print("    (install beautifulsoup4 to list buyer slugs)")
        return
    soup = BeautifulSoup(r.text, "html.parser")
    region = url.rstrip("/").split("/")[-2]
    slugs = []
    for a in soup.find_all("a", href=True):
        m = re.search(rf"/{region}/([a-z0-9\-]+)(?:/|$)", a["href"], re.I)
        if m and m.group(1) not in ("participating-buyers", "solicitations"):
            slugs.append((m.group(1), a.get_text(" ", strip=True)[:50]))
    uniq = sorted(set(slugs))
    print(f"    buyer links found: {len(uniq)} (first 20)")
    for slug, name in uniq[:20]:
        print(f"       {slug:42} | {name}")


if __name__ == "__main__":
    print("=" * 78)
    print("PART 1 — NYSDOT bc.dot.ny.gov: capture the ad API")
    print("=" * 78)
    for label, url in NYSDOT_PAGES.items():
        capture_api(label, url)

    print("\n" + "=" * 78)
    print("PART 2 — BidNet: auto-enumerate agencies without a login?")
    print("=" * 78)
    for label, url in BIDNET_DIRS.items():
        probe_bidnet_dir(label, url)

    print("\n" + "=" * 78)
    print("Done. Send back everything above (the DATA/API CALLS lines matter most).")
