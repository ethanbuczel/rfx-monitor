"""
rfx_probe.py — BidNet authenticated-search probe v2 (run via RFx Probe workflow).

v1 hit the /private/ search URL directly and got 403 (no session). This version
logs in FIRST on the real login page, then opens the search and dumps the API
call + result HTML. It's also diagnostic: it prints the login-link candidates and
the login form's field names, so if the selectors are off we learn them in one go.

Needs GitHub secrets passed as env (see rfx_probe.yml):
    BIDNET_EMAIL, BIDNET_PASSWORD   (use a freshly rotated password)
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
HOME = "https://www.bidnetdirect.com/"
SEARCH_URL = "https://www.bidnetdirect.com/private/supplier/solicitations/search"
LOGIN_CANDIDATES = [
    "https://www.bidnetdirect.com/public/authentication/login",
    "https://www.bidnetdirect.com/login",
    "https://www.bidnetdirect.com/public/login",
]

if not (EMAIL and PASSWORD):
    print("!! BIDNET_EMAIL / BIDNET_PASSWORD not set — add secrets + env. Skipping.")
    sys.exit(0)


def find_login_links(page):
    links = []
    for a in page.query_selector_all("a[href]"):
        try:
            href = a.get_attribute("href") or ""
            txt = (a.inner_text() or "").strip()
            if re.search(r"login|sign.?in|authentication|/account", href, re.I) \
                    or re.search(r"^\s*(log ?in|sign ?in)\s*$", txt, re.I):
                links.append((txt[:30], href))
        except Exception:
            pass
    return links


def main():
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        print("patchright not installed"); return

    api_calls = []

    def on_response(r):
        try:
            u, ct = r.url, (r.headers or {}).get("content-type", "")
            if ("bidnetdirect" in u and ("json" in ct.lower()
                    or re.search(r"/solicitations|/search", u, re.I))):
                body = ""
                if "json" in ct.lower():
                    try: body = r.text()[:800]
                    except Exception: body = "(unreadable)"
                api_calls.append((r.status, ct.split(";")[0], u, body))
        except Exception:
            pass

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir="./_bidnet_profile", headless=True,
            no_viewport=True, channel="chrome")
        page = ctx.new_page()
        page.on("response", on_response)

        print("=" * 76 + "\nSTEP 1 — homepage + login-link discovery\n" + "=" * 76)
        page.goto(HOME, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        print(f"  homepage url: {page.url}")
        for txt, href in find_login_links(page)[:10]:
            print(f"    login link: {txt!r} -> {href}")

        # STEP 2 — reach a login FORM (try candidates until a password box shows)
        print("\n" + "=" * 76 + "\nSTEP 2 — login\n" + "=" * 76)
        pass_box = None
        for url in LOGIN_CANDIDATES:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)
            except Exception as e:
                print(f"  {url} -> nav error {e}"); continue
            pass_box = page.query_selector("input[type='password']")
            print(f"  {url} -> status page, password field: {bool(pass_box)}")
            if pass_box:
                break

        if not pass_box:
            print("  !! no login form found at any candidate. Dumping body head:")
            bt = page.inner_text("body") if page.query_selector("body") else ""
            print("  " + re.sub(r"\s+", " ", bt)[:400])
            ctx.close(); return

        # Identify + fill the fields (print their identity for diagnosis).
        email_box = page.query_selector(
            "input[type='email'], input[name*='mail' i], input[id*='mail' i], "
            "input[name*='user' i], input[id*='user' i], "
            "input[type='text']:not([type='hidden'])")
        def ident(el):
            if not el: return "(none)"
            return (el.get_attribute("name") or el.get_attribute("id")
                    or el.get_attribute("type") or "?")
        print(f"  email field: {ident(email_box)} | password field: {ident(pass_box)}")
        try:
            email_box.fill(EMAIL)
            pass_box.fill(PASSWORD)
            btn = page.query_selector(
                "button[type='submit'], input[type='submit'], "
                "button:has-text('Log'), button:has-text('Sign')")
            print(f"  submit button: {bool(btn)}")
            (btn.click() if btn else pass_box.press("Enter"))
            page.wait_for_timeout(6000)
        except Exception as e:
            print(f"  login interaction error: {e}")
        print(f"  after login, url: {page.url}")

        # STEP 3 — open the search now that we have a session
        print("\n" + "=" * 76 + "\nSTEP 3 — search page\n" + "=" * 76)
        page.goto(SEARCH_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4000)
        try: page.wait_for_load_state("networkidle", timeout=12000)
        except Exception: pass
        html = page.content()
        bt = re.sub(r"\s+", " ",
                    page.inner_text("body") if page.query_selector("body") else "")
        print(f"  final url : {page.url}")
        print(f"  html chars: {len(html):,}")
        print(f"  logged in (sign-out present): "
              f"{'sign out' in bt.lower() or 'log out' in bt.lower()}")
        rf = re.search(r"\d[\d,]*\s+results? found", bt, re.I)
        print(f"  results found: {rf.group(0) if rf else '(none)'}")
        print(f"  body head: {bt[:200]!r}")

        print("\n" + "=" * 76 + f"\nSTEP 4 — API/search calls: {len(api_calls)}\n" + "=" * 76)
        for s, ct, u, b in api_calls:
            print(f"  [{s}] {ct}\n    {u}")
            if b: print(f"    body head: {b[:500]!r}")

        print("\n" + "=" * 76 + "\nSTEP 5 — result card HTML\n" + "=" * 76)
        m = re.search(r"closing date|published date", html, re.I)
        print(html[max(0, m.start() - 1800):m.start() + 1800] if m
              else "  (no result marker)  body: " + bt[:2000])
        ctx.close()
    print("\nDone. Send the whole output.")


if __name__ == "__main__":
    main()
