"""
One-off diagnostic for the NYSDOT Engineering Detailed Advertisements page.

It does NOT touch the pipeline or write anything. It just fetches the OLD URL
(the one rfx_alert.py currently uses) and the MODERN URL, and prints what each
returns so we can see the real ad format and fix fetch_nysdot() precisely.

Run it on your PC the same way you run the digest:

    py nysdot_probe.py

...then upload the console output (or copy-paste it back).
"""

import re
import requests

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/125.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}

URLS = {
    "OLD (currently in rfx_alert.py)":
        "https://www.dot.ny.gov/portal/page/portal/doing-business/opportunities/eng-detailad",
    "MODERN":
        "https://www.dot.ny.gov/doing-business/opportunities/eng-detailad",
}

# Markers that tell us which ad format a page uses.
MARKERS = [
    "PIN#", "Key PIN", "Expression of Interest due date is",
    "Submission Due Date", "Electronic Consultant Selection",
    "Detailed Advertisement", "Request for Qualifications",
]

try:
    from bs4 import BeautifulSoup
    HAVE_BS4 = True
except ImportError:
    HAVE_BS4 = False
    print("!! beautifulsoup4 not importable — install with: py -m pip install beautifulsoup4\n")


def probe(label, url):
    print("=" * 78)
    print(label)
    print(url)
    print("-" * 78)
    try:
        r = requests.get(url, headers=HEADERS, timeout=40, allow_redirects=True)
    except Exception as e:
        print(f"  REQUEST FAILED: {e}\n")
        return
    print(f"  HTTP {r.status_code} | final URL after redirects: {r.url}")
    print(f"  raw HTML length: {len(r.text):,} chars")

    if not HAVE_BS4:
        text = re.sub(r"<[^>]+>", " ", r.text)
    else:
        soup = BeautifulSoup(r.text, "html.parser")
        # links to PDF / detailed-ad docs (if the page is a list of links)
        links = [(a.get_text(" ", strip=True)[:90], a.get("href"))
                 for a in soup.find_all("a", href=True)
                 if a.get("href") and (".pdf" in a.get("href").lower()
                 or "detailad" in a.get("href").lower()
                 or re.search(r"\bD0\d{5}\b", a.get_text() or ""))]
        text = soup.get_text(" ", strip=True)
        if links:
            print(f"  candidate ad/PDF links found: {len(links)} (first 12)")
            for t, h in links[:12]:
                print(f"     - {t!r} -> {h}")
        else:
            print("  candidate ad/PDF links found: 0 (page is likely inline text, not links)")

    text = re.sub(r"\s+", " ", text)
    print(f"  visible text length: {len(text):,} chars")
    print("  marker presence:")
    for m in MARKERS:
        print(f"     {('FOUND' if m.lower() in text.lower() else 'absent'):6} | {m}")

    # D0xxxxx contract numbers (the modern consultant-ad identifier)
    d_nums = sorted(set(re.findall(r"\bD0\d{5}\b", text)))
    print(f"  D0xxxxx contract numbers seen: {d_nums or 'none'}")

    # A chunk of the actual text so we can see the real ad shape.
    print("  --- first 2500 chars of visible text ---")
    print(text[:2500])
    print()


for label, url in URLS.items():
    probe(label, url)

print("=" * 78)
print("Done. Upload this output so the parser can be matched to the real format.")
