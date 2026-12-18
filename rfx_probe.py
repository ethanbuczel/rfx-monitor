"""
rfx_probe.py — BidNet authenticated-search probe (run via the RFx Probe workflow).

Goal: map your logged-in BidNet solicitation search so the real scraper can be
built. It logs in with your credentials, opens the solicitation search, and
dumps (a) the network/API call that returns the results, (b) the result DOM
structure, and (c) anything that reveals how the Designing-Services + New York
filter is passed. Writes nothing, changes nothing.

Needs two GitHub secrets passed as env vars (see rfx_probe.yml):
    BIDNET_EMAIL      your BidNet login email
    BIDNET_PASSWORD   your (freshly rotated) BidNet password
"""

import os
import re
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

EMAIL = os.environ.get("BIDNET_EMAIL", "")
PASSWORD = os.environ.get("BIDNET_PASSWORD", "")
SEARCH_URL = "https://www.bidnetdirect.com/private/supplier/solicitations/search"
HOME_URL = "https://www.bidnetdirect.com/"

if not (EMAIL and PASSWORD):
    print("!! BIDNET_EMAIL / BIDNET_PASSWORD not set. Add them as GitHub secrets "
          "and make sure rfx_probe.yml passes them as env. Skipping.")
    sys.exit(0)


def main():
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        print("patchright not installed — run: py -m pip install patchright")
        return

    api_calls = []

    def on_response(r):
        try:
            u = r.url
            ct = (r.headers or {}).get("content-type", "")
            interesting = ("json" in ct.lower()
                           or re.search(r"/solicitations|/search|/supplier", u, re.I))
            if interesting and "bidnetdirect" in u:
                body = ""
                if "json" in ct.lower():
                    try:
                        body = r.text()[:800]
                    except Exception:
                        body = "(unreadable)"
                api_calls.append((r.status, ct.split(";")[0], u, body))
        except Exception:
            pass

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir="./_bidnet_profile", headless=True,
            no_viewport=True, channel="chrome")
        page = ctx.new_page()
        page.on("response", on_response)

        print("=" * 76)
        print("STEP 1 — open the search (expect a redirect to login if not authed)")
        print("=" * 76)
        page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3500)
        print(f"  landed on: {page.url}")

        # STEP 2 — log in if a login form is present.
        email_box = page.query_selector(
            "input[type='email'], input[name*='mail' i], input[id*='mail' i], "
            "input[name*='user' i], input[id*='user' i]")
        pass_box = page.query_selector("input[type='password']")
        print("\n" + "=" * 76)
        print("STEP 2 — login")
        print("=" * 76)
        if email_box and pass_box:
            print("  login form found — entering credentials")
            try:
                email_box.fill(EMAIL)
                pass_box.fill(PASSWORD)
                btn = page.query_selector(
                    "button[type='submit'], input[type='submit'], "
                    "button:has-text('Log'), button:has-text('Sign')")
                if btn:
                    btn.click()
                else:
                    pass_box.press("Enter")
                page.wait_for_timeout(6000)
            except Exception as e:
                print(f"  login interaction error: {e}")
            print(f"  after login, url: {page.url}")
            # re-open the search now that we're (hopefully) authed
            page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(4000)
        else:
            print("  no login form detected (already authed, or a different flow)")

        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            pass

        html = page.content()
        body_txt = re.sub(r"\s+", " ",
                          page.inner_text("body") if page.query_selector("body") else "")

        print("\n" + "=" * 76)
        print("STEP 3 — search page state")
        print("=" * 76)
        print(f"  final url : {page.url}")
        print(f"  html chars: {len(html):,}")
        logged_in = "sign out" in body_txt.lower() or "log out" in body_txt.lower()
        print(f"  looks logged in (sign-out present): {logged_in}")
        print(f"  'results found' near: "
              f"{(re.search(r'\\d[\\d,]*\\s+results? found', body_txt, re.I) or ['(none)'])[0]}")
        print(f"  body head: {body_txt[:200]!r}")

        print("\n" + "=" * 76)
        print(f"STEP 4 — network/API calls captured: {len(api_calls)}")
        print("  (this is how the results are fetched — the real scraper targets it)")
        print("=" * 76)
        for status, ct, u, body in api_calls:
            print(f"  [{status}] {ct}")
            print(f"    {u}")
            if body:
                print(f"    body head: {body[:500]!r}")

        # STEP 5 — dump DOM around the first result so we can parse the cards.
        print("\n" + "=" * 76)
        print("STEP 5 — result card HTML (so the parser can be built)")
        print("=" * 76)
        m = (re.search(r"closing date", html, re.I)
             or re.search(r"published date", html, re.I))
        if m:
            print(html[max(0, m.start() - 1800):m.start() + 1800])
        else:
            print("  no 'closing/published date' marker found in HTML.")
            print("  --- first 2500 chars of body text ---")
            print(body_txt[:2500])

        ctx.close()

    print("\nDone. Send the whole output (API calls + result HTML are what matter).")


if __name__ == "__main__":
    main()
