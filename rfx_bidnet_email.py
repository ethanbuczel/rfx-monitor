"""
rfx_bidnet_email.py — BidNet "New Opportunities Matching Your Profile" email source.

BidNet/SOVRA actively blocks automated login, but it EMAILS matching solicitations
(based on your account's NIGP categories + states) to your Gmail. This reads those
alert emails over IMAP — using the same GMAIL_ADDRESS / GMAIL_APP_PASSWORD the
pipeline already uses to SEND the digest — and turns each opportunity into a digest
item. This is how the pipeline reaches PRIVATE buyers (e.g. Newark Housing
Authority) that never appear in the public BidNet directory.

Email layout (per the real emails):
    <a href=".../open-solicitation/{ID}?..."><font>TITLE</font></a>
    <span>AGENCY</span> | <span>LOCATION</span>
    <img clock.png> <span>YYYY-MM-DD</span>
One opportunity per email, sender noreply@bidnet.com.

No keyword pre-filter here: BidNet already matched these to your engineering
profile, so they go straight to the classifier, which sorts discipline/vertical.
"""

import os
import re
import email
import imaplib
import datetime

from rfx_common import result

GMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
# Gmail label the BidNet alerts are filtered into (keeps reads scoped to just
# those emails). Falls back to All Mail if the label doesn't exist yet.
LABEL = os.environ.get("BIDNET_GMAIL_LABEL", "RFx-BidNet")
LOOKBACK_DAYS = int(os.environ.get("BIDNET_EMAIL_DAYS", "30"))
SOURCE = "BidNet Alerts"

_OPP_RE = re.compile(r"/open-solicitation/(\d+)", re.I)
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def _past_due(due: str, today: datetime.date) -> bool:
    """True if the due date is strictly before today. Unparseable/Unknown
    dates return False (keep it — never drop on uncertainty)."""
    try:
        return (datetime.datetime.strptime((due or "").strip(),
                                           "%Y-%m-%d").date() < today)
    except ValueError:
        return False


def _get_html(msg) -> str:
    parts = msg.walk() if msg.is_multipart() else [msg]
    best = ""
    for part in parts:
        if part.get_content_type() == "text/html":
            try:
                return part.get_payload(decode=True).decode(
                    part.get_content_charset() or "utf-8", "replace")
            except Exception:
                pass
        elif part.get_content_type() == "text/plain" and not best:
            try:
                best = part.get_payload(decode=True).decode(
                    part.get_content_charset() or "utf-8", "replace")
            except Exception:
                pass
    return best


def _parse_email(html: str) -> list[dict]:
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return []
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for a in soup.find_all("a", href=True):
        m = _OPP_RE.search(a["href"])
        if not m:
            continue
        sol_id = m.group(1)
        title = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
        if len(title) < 5:
            continue
        url = ("https://www.bidnetdirect.com/private/supplier/interception/"
               f"open-solicitation/{sol_id}")

        # Walk up to the smallest block that holds BOTH the agency|location line
        # and the date — that's the opportunity card.
        block = a
        for _ in range(8):
            if block.parent is None:
                break
            block = block.parent
            bt = re.sub(r"\s+", " ", block.get_text(" ", strip=True))
            if "|" in bt and _DATE_RE.search(bt):
                break
        bt = re.sub(r"\s+", " ", block.get_text(" ", strip=True))
        rest = bt.replace(title, " ", 1)

        agency, loc = "BidNet", ""
        pm = re.search(r"([^|]{3,70}?)\s*\|\s*([A-Za-z0-9.,'\-/ ]{3,70}?)"
                       r"(?:\s+\d{4}-\d{2}-\d{2}|\s*$)", rest)
        if pm:
            agency = pm.group(1).strip(" .|")
            loc = pm.group(2).strip(" .|")
        dm = _DATE_RE.search(rest)
        due = dm.group(1) if dm else "Unknown"

        r = result(SOURCE, agency or "BidNet", title, url, due=due)
        r["_solid"] = sol_id
        if loc:
            r["extra"] = loc
        out.append(r)
    return out


def get_bidnet_email_results() -> list[dict]:
    if not (GMAIL_ADDRESS and GMAIL_APP_PASSWORD):
        print("[BidNet Alerts] Gmail creds missing - skipping")
        return []
    try:
        M = imaplib.IMAP4_SSL("imap.gmail.com")
        M.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
    except Exception as e:
        print(f"[BidNet Alerts] login error: {e}")
        return []

    out = []
    try:
        for folder in (f'"{LABEL}"', '"[Gmail]/All Mail"', "INBOX"):
            st, _ = M.select(folder, readonly=True)
            if st == "OK":
                break
        since = (datetime.date.today()
                 - datetime.timedelta(days=LOOKBACK_DAYS)).strftime("%d-%b-%Y")
        typ, data = M.search(None, f'(SINCE {since} FROM "bidnet")')
        ids = data[0].split() if data and data[0] else []
        for num in ids[-80:]:
            typ, md = M.fetch(num, "(RFC822)")
            if not md or not md[0]:
                continue
            msg = email.message_from_bytes(md[0][1])
            subj = str(msg.get("Subject", "")).lower()
            if "opportunit" not in subj and "matching" not in subj:
                continue  # only the matching-profile opportunity emails
            out += _parse_email(_get_html(msg))
    except Exception as e:
        print(f"[BidNet Alerts] read error: {e}")
    finally:
        try:
            M.logout()
        except Exception:
            pass

    # Vertical/building filter: BidNet matches by broad NIGP category, so it
    # emails building jobs (roof, facade, HVAC, interior) that Ethan's branch
    # doesn't do. Drop those at the source so they never appear from BidNet,
    # regardless of LLM mode. The classifier's _is_vertical has the infra-term
    # override, so roadway/drainage/structural/marine work is never dropped.
    try:
        from rfx_classify import _is_vertical
    except Exception:
        _is_vertical = lambda t: False

    # Dedup by solicitation ID (same job re-sent across days); drop past-due
    # opportunities (BidNet keeps emailing after close) and vertical/building.
    today = datetime.date.today()
    seen, deduped, n_past, n_vert = set(), [], 0, 0
    for r in out:
        k = r.get("_solid") or r["url"]
        if k in seen:
            continue
        seen.add(k)
        if _past_due(r.get("due", ""), today):
            n_past += 1
            continue
        if _is_vertical(r.get("title", "")):
            n_vert += 1
            if os.environ.get("DIAG"):
                print(f"[BidNet Alerts DIAG] drop vertical: {r['title'][:70]}")
            continue
        deduped.append(r)

    if os.environ.get("DIAG"):
        for r in deduped:
            print(f"[BidNet Alerts DIAG] {r.get('_solid')} | {r['agency']} | "
                  f"due {r['due']} | {r['title'][:60]}")
    bits = []
    if n_past:
        bits.append(f"{n_past} past-due")
    if n_vert:
        bits.append(f"{n_vert} vertical")
    tail = f" ({', '.join(bits)} dropped)" if bits else ""
    print(f"[BidNet Alerts] {len(deduped)} opportunities from email{tail}")
    return deduped


if __name__ == "__main__":
    os.environ.setdefault("DIAG", "1")
    get_bidnet_email_results()
