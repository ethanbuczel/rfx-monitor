"""
rfx_probe.py — BidNet email-structure probe (run via the RFx Probe workflow).

Reads your Gmail (existing GMAIL_ADDRESS / GMAIL_APP_PASSWORD secrets — the same
ones the pipeline uses to SEND the digest), finds the BidNet "New Opportunities"
emails, and dumps their HTML so the parser can be built exactly. Read-only, and
it searches All Mail so it works whether or not the RFx-BidNet label exists yet.
"""

import os
import re
import sys
import imaplib
import email

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ADDR = os.environ.get("GMAIL_ADDRESS", "")
PW = os.environ.get("GMAIL_APP_PASSWORD", "")

if not (ADDR and PW):
    print("!! GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set. The RFx Probe workflow "
          "must pass them as env (same secrets the digest uses). Skipping.")
    sys.exit(0)


def get_html(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                try:
                    return part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", "replace")
                except Exception:
                    pass
        # fall back to plain text
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                try:
                    return part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", "replace")
                except Exception:
                    pass
        return ""
    try:
        return msg.get_payload(decode=True).decode(
            msg.get_content_charset() or "utf-8", "replace")
    except Exception:
        return ""


def main():
    try:
        M = imaplib.IMAP4_SSL("imap.gmail.com")
        M.login(ADDR, PW)
    except Exception as e:
        print(f"IMAP login failed: {e}")
        return
    print(f"Logged in to {ADDR}")

    selected = None
    for folder in ['"[Gmail]/All Mail"', "INBOX"]:
        st, _ = M.select(folder, readonly=True)
        print(f"select {folder}: {st}")
        if st == "OK":
            selected = folder
            break
    if not selected:
        print("could not select a mailbox"); M.logout(); return

    typ, data = M.search(None, '(FROM "bidnet")')
    ids = data[0].split() if data and data[0] else []
    print(f"\nBidNet emails found (FROM bidnet): {len(ids)}")
    if not ids:
        print("none — check that BidNet alerts are arriving and the FROM is a "
              "bidnet address.")
        M.logout(); return

    # Dump the two most recent.
    for num in ids[-2:]:
        typ, md = M.fetch(num, "(RFC822)")
        msg = email.message_from_bytes(md[0][1])
        html = get_html(msg)
        print("\n" + "=" * 76)
        print(f"Subject: {msg.get('Subject')}")
        print(f"From   : {msg.get('From')}")
        print(f"Date   : {msg.get('Date')}")
        print(f"HTML length: {len(html):,}")
        # ALL links in the email — to see if the opportunity title links anywhere
        # and what the URL/tracking format is.
        all_links = re.findall(r'href="([^"]+)"', html, re.I)
        print(f"total links: {len(all_links)} — showing all:")
        for l in all_links:
            print(f"   {l[:150]}")
        # Visible text (tags stripped) so the opportunity title/agency/date are clear.
        text = re.sub(r"<[^>]+>", " ", html)
        text = re.sub(r"&#160;|&nbsp;", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        print("\n--- visible TEXT of email ---")
        print(text[:1800])
        # Raw HTML of the opportunity block (anchor on the section header).
        i = html.lower().find("matching profile")
        print("\n--- raw HTML after 'Matching Profile' (2600 chars) ---")
        print(html[i:i + 2600] if i != -1 else "(marker not found)")

    M.logout()
    print("\nDone. Send the whole output.")


if __name__ == "__main__":
    main()
