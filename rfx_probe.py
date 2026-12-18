"""
rfx_probe.py  — one-off diagnostic (run via the RFx Probe workflow).

We found NYSDOT's new data endpoints:
    https://bc.dot.ny.gov/Engineering/DetailedAds      (current RFQs)
    https://bc.dot.ny.gov/Engineering/PreliminaryAds   (future)

This dumps their HTML two ways so the scraper can be built exactly:
  (A) plain requests  — if this gets the ad rows, the runtime scraper needs no
      browser at all (fast + robust).
  (B) real browser (patchright) loading the full page and dumping the rendered
      HTML — the fallback if requests is blocked or the rows are JS-injected.

Writes nothing, changes nothing. Send back everything it prints.
"""

import re
import requests

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/125.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "X-Requested-With": "XMLHttpRequest",   # these are AJAX fragment endpoints
    "Referer": "https://bc.dot.ny.gov/?category=engineering&tab=Detailed+Ads",
}

ENDPOINTS = {
    "DetailedAds": "https://bc.dot.ny.gov/Engineering/DetailedAds",
    "PreliminaryAds": "https://bc.dot.ny.gov/Engineering/PreliminaryAds",
}
FULL_PAGES = {
    "DetailedAds": "https://bc.dot.ny.gov/?category=engineering&tab=Detailed+Ads",
    "PreliminaryAds": "https://bc.dot.ny.gov/?category=engineering&tab=Preliminary+Ads",
}


def structure_summary(html):
    def c(pat):
        return len(re.findall(pat, html, re.I))
    bits = (f"<table>={c(r'<table')}  <tr>={c(r'<tr')}  <td>={c(r'<td')}  "
            f"<ul>={c(r'<ul')}  <li>={c(r'<li')}  "
            f"class=card/ad/row={c(r'class=\"[^\"]*(?:card|ad-|advert|row|opportunit)')}")
    dnums = sorted(set(re.findall(r"\bD0\d{5}\b", html)))
    pins = sorted(set(re.findall(r"\b([A-Z]{2,4}\d{2}\.\d{2,3}[A-Z0-9.]*)\b", html)))[:10]
    print(f"    structure: {bits}")
    print(f"    D0 nums  : {dnums or 'none'}")
    print(f"    PIN-like : {pins or 'none'}")


def dump_requests(label, url):
    print("\n" + "-" * 76)
    print(f"[requests] {label}  ->  {url}")
    try:
        r = requests.get(url, headers=HEADERS, timeout=40, allow_redirects=True)
    except Exception as e:
        print(f"    FAILED: {e}")
        return
    print(f"    status {r.status_code} | final {r.url} | {len(r.text):,} chars")
    structure_summary(r.text)
    print("    --- raw HTML head (first 3500 chars) ---")
    print(r.text[:3500])


def dump_patchright(label, full_url):
    print("\n" + "-" * 76)
    print(f"[browser] {label}  ->  {full_url}")
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        print("    patchright not installed — skip")
        return
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir="./_probe_profile", headless=True,
                no_viewport=True, channel="chrome")
            page = ctx.new_page()
            page.goto(full_url, wait_until="domcontentloaded", timeout=60000)
            # wait for ad rows to get injected
            for _ in range(10):
                page.wait_for_timeout(1500)
                html = page.content()
                if re.search(r"\bD0\d{5}\b", html) or re.search(r"\btr\b", html) \
                        and len(html) > 6000:
                    break
            html = page.content()
            ctx.close()
    except Exception as e:
        print(f"    PATCHRIGHT FAILED: {e}")
        return
    print(f"    rendered HTML: {len(html):,} chars")
    structure_summary(html)
    # Print the chunk around the first ad row so we see the row template.
    m = re.search(r"\bD0\d{5}\b", html) or re.search(r"<table", html, re.I)
    if m:
        start = max(0, m.start() - 1200)
        print("    --- rendered HTML around first row (2800 chars) ---")
        print(html[start:start + 2800])
    else:
        print("    --- rendered HTML head (2500 chars) ---")
        print(html[:2500])


if __name__ == "__main__":
    print("=" * 78)
    print("NYSDOT bc.dot.ny.gov ad endpoints — structure dump")
    print("=" * 78)
    for label, url in ENDPOINTS.items():
        dump_requests(label, url)
    for label, url in FULL_PAGES.items():
        dump_patchright(label, url)
    print("\n" + "=" * 78)
    print("Done. Send the whole output — the HTML dumps are what I need.")
