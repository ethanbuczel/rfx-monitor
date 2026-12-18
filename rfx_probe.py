"""
rfx_probe.py  — one-off diagnostic (run via the RFx Probe workflow).

Plain requests already works on NYSDOT's new endpoints (confirmed: 200 + the ad
table). This just dumps their HTML so the parser can be built exactly. The only
change from last run is making print() Unicode-safe — the page has a document
emoji that crashed the Windows console last time.
"""

import sys
import re
import requests

# Windows console is cp1252 and can't encode emoji in the page (e.g. the PDF-link
# document icon). Force UTF-8 and replace anything unencodable so printing can't
# crash the run.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/125.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://bc.dot.ny.gov/?category=engineering&tab=Detailed+Ads",
}

ENDPOINTS = {
    "DetailedAds (current RFQs)": "https://bc.dot.ny.gov/Engineering/DetailedAds",
    "PreliminaryAds (future)": "https://bc.dot.ny.gov/Engineering/PreliminaryAds",
}


def dump(label, url):
    print("\n" + "=" * 76)
    print(f"{label}  ->  {url}")
    print("=" * 76)
    try:
        r = requests.get(url, headers=HEADERS, timeout=40, allow_redirects=True)
    except Exception as e:
        print(f"FAILED: {e}")
        return
    html = r.text
    print(f"status {r.status_code} | {len(html):,} chars")
    dnums = sorted(set(re.findall(r"\bD0\d{5}\b", html)))
    print(f"D0 numbers: {dnums or 'none'}")
    # Dump from the first <table> through the end of the last </table>, so we see
    # every row template without the surrounding page chrome.
    lo = html.lower()
    s = lo.find("<table")
    e = lo.rfind("</table>")
    chunk = html[s:e + 8] if (s != -1 and e != -1) else html[:9000]
    print(f"--- table HTML ({len(chunk):,} chars) ---")
    print(chunk)


if __name__ == "__main__":
    for label, url in ENDPOINTS.items():
        dump(label, url)
    print("\nDone. Send the whole output.")
