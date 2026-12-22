"""
rfx_classify.py
Design-vs-construction classifier for RFx opportunities, via OpenRouter.

WHAT IT DOES
For each opportunity that passed the keyword filter, this tries to determine
whether the work is DESIGN / engineering (what GPI wants) or CONSTRUCTION /
contractor services (usually not a fit). It adds a note to the email — it
NEVER drops anything. You stay in control; the tag is just advice.

Notes it can add (appended to each item's "extra" field):
  "⚠ Likely CONSTRUCTION (not design)"   - probably a contractor bid
  "✓ Likely design/engineering"          - probably a fit (only shown when the
                                            fetch gave enough to be confident)
  (no note)                              - couldn't tell; left unmarked

HOW IT DECIDES
1. Tries to fetch each opportunity's detail page/RFP text (best signal).
2. If the fetch fails/blocks/times out, falls back to the title alone.
3. Sends title + whatever text it got to a cheap LLM for a design/construction
   call with a short reason.

DESIGN PRINCIPLES (same as the relevance filter)
- FAILS OPEN: any error anywhere returns items unchanged, no note. The digest
  never breaks because of this.
- NEVER removes items — annotation only.
- Runs after seen-tracking in rfx_alert.py, so notes don't affect NEW-flagging.

SETUP
  Needs OPENROUTER_API_KEY. If absent, this module skips itself silently.
  Toggle with CLASSIFY_MODE env var: "on" (default) or "off".
  Cost: fetching is free; ~77 short Haiku calls/run is roughly a cent or two.
  Fetching adds time (each detail page is a network round-trip), so this is
  the slowest optional step — budget an extra minute or two per run.
"""

import os
import re
import concurrent.futures

import requests

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = "anthropic/claude-haiku-4.5"   # paid Haiku via OpenRouter
_LLM_ERR_LOGGED = False
_LLM_ERR_LOGGED2 = False
TIMEOUT_LLM = 30
TIMEOUT_FETCH = 20
MAX_FETCH_WORKERS = 6      # parallel detail-page fetches
MAX_TEXT_CHARS = 4000      # how much fetched text to send the LLM

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RFxMonitor/1.0"}


# URLs that are SHARED listing pages, not per-item detail pages. Fetching these
# returns the whole board (all opportunities mixed together), which pollutes the
# classification of any single item with scope language from its neighbors. For
# these, we skip the fetch and judge from the (clean) title alone.
# NOTE: PASSPort was REMOVED from this list — its item URLs now point at
# individual solicitation pages (process_manage_extranet/NNN), not the shared
# board, so the classifier CAN fetch and read the real scope there now.
SHARED_LISTING_URLS = (
    "mta.info/agency/construction-and-development/contracting/current-opportunities",
    "bidsapp.townofbabylon.com/Bid?statusId=2",
    "southampton.procureware.com/bids",
    "rfp.westchestergov.com/rfp/rfps",  # shared board — every item has this same
                                        # URL, so fetching it returns ALL the
                                        # county's RFPs mixed together and the
                                        # classifier bleeds neighbors' scope into
                                        # the judgment (e.g. tagging a
                                        # Transportation RFP with "short-term
                                        # rental software" from another listing)
    "bidnetdirect.com",            # bot-blocks fetches AND locks description
                                   # behind login — returns a useless shell, so
                                   # judge from the (clean) title instead
    "bonfirehub.com",              # PANYNJ/Suffolk Bonfire detail pages sit
                                   # behind Cloudflare — a fetch returns a "Just
                                   # a moment" challenge page, not scope, so skip
                                   # it and judge from the (clean) title instead
)


# Titles containing one of these unambiguous traffic/engineering phrases are GPI
# scope with near-certainty. When the LLM can only see the title and hedges to
# "unknown", we deterministically upgrade such a title to "relevant" — so two
# near-identical engineering titles can't get different verdicts (the bug where
# a "(Small Business Enterprises)" suffix flipped one of a pair to "unknown").
# Commodity/goods titles are excluded so a "supply traffic signals" purchase
# isn't wrongly upgraded.
_STRONG_RELEVANT = (
    "traffic engineering", "transportation engineering", "traffic signal",
    "signalization", "signal timing", "signal system", "adaptive signal",
    "pavement marking", "signing and striping", "signing and pavement",
    "maintenance and protection of traffic", "maintenance of traffic",
    "work zone traffic", "transportation planning", "roadway design",
    "highway design", "bridge design", "construction inspection",
    "resident engineering", "intelligent transportation", "complete streets",
    "traffic calming", "corridor study", "traffic study", "safety study",
    "construction and operations support",
    # Multi-discipline branch scope: the PANYNJ-style on-call "___ DESIGN
    # SERVICES" family and structural inspection. Unambiguous professional
    # services → upgrade title-only "unknown" to green so Electrical/Structural
    # match their Civil/Geotechnical siblings. Phrases kept specific ("design
    # services") so a bare discipline word or an abatement job isn't swept in.
    "electrical design services", "structural design services",
    "civil design services", "geotechnical design services",
    "structural steel inspection", "structural inspection",
)
_CLASSIFY_COMMODITY_RE = re.compile(
    r"\b(supply\s+and\s+deliver|furnish\s+and\s+deliver|purchase\s+of"
    r"|procurement\s+of|rental)\b", re.I)


def _strong_relevant(title: str) -> bool:
    """True when the title alone unambiguously names GPI traffic/engineering
    scope (and is not a goods/commodity purchase)."""
    t = (title or "").lower()
    if _CLASSIFY_COMMODITY_RE.search(t):
        return False
    return any(p in t for p in _STRONG_RELEVANT)


# Words that signal PROFESSIONAL / design-engineering services (GPI's lane) as
# opposed to a pure physical-construction build bid. Used to keep "potential
# contract" OFF title-only items that merely name construction work (e.g.
# "Rehabilitation of X Bridge", "Taxiway Rehabilitation") with no services word —
# those are contractor bids, not design opportunities. A match keeps "relevant";
# no match caps the item at "unknown" (still shown, just not flagged as a lead).
_ENG_HINT_PHRASES = (
    "design", "engineer", "architect", "a/e", "a-e",
    "inspection", "construction support", "construction management",
    "construction administration", "construction manager", "resident engineer",
    "clerk of the works", "planning", "study", "studies", "survey",
    "consultant", "consulting", "feasibility", "analysis", "modeling",
    "scoping", "data collection", "term agreement", "on-call", "on call",
    "task order", "idiq", "design-build", "design build", "progressive design",
    "action plan", "master plan", "owner's rep", "owners rep",
    "program management", "project management", "td/css", "cm/cpm",
    "cm at risk", "cm/gc",
)
_ENG_HINT_ACRONYM_RE = re.compile(r"\b(CEI|PMC|REI|RDSA|DSA)\b")


def _has_eng_hint(title: str) -> bool:
    """True if the title carries a design/engineering/professional-services
    signal (so it's a real potential contract, not just a construction build)."""
    t = title or ""
    if any(p in t.lower() for p in _ENG_HINT_PHRASES):
        return True
    return bool(_ENG_HINT_ACRONYM_RE.search(t))


# Unambiguous CONSTRUCTION-build words in a title (the physical work a contractor
# bids, not design). Deliberately omits "installation" (street green-infrastructure
# is "installation of green infrastructure" and IS relevant) and bare "repair".
_CONSTRUCTION_TITLE_RE = re.compile(
    r"\b(rehabilitation|reconstruction|resurfacing|re-?paving|paving|milling|"
    r"demolition|structural concrete|concrete work|roof replacement|"
    r"steel erection|deck replacement|superstructure|replacement of)\b", re.I)

# GOODS / NON-DESIGN LABOR. Commodity supply ("PVC Material & Fittings",
# aggregate/asphalt/salt supply) and pure labor services ("General Construction
# Services", tree/snow removal, janitorial, mowing) are never engineering work —
# but municipalities often wrap them in an "On-Call"/"Term" structure, which the
# eng-hint list reads as a services lead. So these must override the eng-hint and
# drop to Not Design Work. Scoped tightly to avoid real design jobs: it needs a
# specific goods/labor phrase, never bare "materials" (which would hit "material
# testing") or bare "construction services" (which would hit "construction
# management/inspection services").
_GOODS_LABOR_RE = re.compile(
    r"(materials?\s*(?:&|and|/)?\s*fittings?"              # PVC Material & Fittings
    r"|general construction services?"                     # construction labor
    r"|(?:tree|snow|ice|debris|garbage|refuse|waste|leaf)\s+"
    r"(?:removal|collection|pickup)"
    r"|janitorial|custodial|mowing|grounds(?:keeping| maintenance)"
    r"|landscap\w*\s+maintenance|lawn\s+(?:care|maintenance)"
    r"|(?:pipe|fittings?|aggregate|ready-?mix(?:ed)?|asphalt|stone|gravel|"
    r"rock salt|road salt|sand|lumber|guide ?rail|guard ?rail|signs?)\s+"
    r"(?:supply|materials?))",
    re.I)


def _is_goods_or_labor(title: str) -> bool:
    """True when the title names a commodity/goods purchase or a pure
    non-design labor service — not engineering, even with an on-call wrapper."""
    return bool(_GOODS_LABOR_RE.search(title or ""))


# Green infrastructure: the firm DESIGNS it, it doesn't INSTALL it. A title that
# names green (stormwater) infrastructure but carries no design/engineering signal
# is the installation/construction of it (e.g. "Installation of green infrastructure
# at various NYC Parks") → not design work. A "Design Services … for Green
# Infrastructure" title has an engineering hint and is handled as green before this
# ever runs. Treated as authoritative (like a portal category) so it greys even
# when the AI's detail read called it relevant — resolving the park-vs-street
# flip-flop by routing ALL GI installation to Not Design Work.
_GI_INSTALL_RE = re.compile(r"green\s+(?:stormwater\s+)?infrastructure", re.I)


def _is_construction_category(item: dict) -> bool:
    """True when the SOURCE's own category classifies this as construction — the
    most reliable signal. PANYNJ tags a 'Construction Contracts' department;
    BidNet prefixes an Invitation for Bid with 'IFB' (sealed low-bid construction,
    vs an 'RFP'/'RFQ' which is a services solicitation)."""
    if item.get("sol_type") == "Bid":   # BidNet Invitation for Bid = construction
        return True
    dept = (item.get("department") or "").lower()
    if "construction contract" in dept:
        return True
    blob = f"{item.get('title','')} {item.get('extra','')}"
    return bool(re.search(r"\bIFB\b", blob))


# VERTICAL / out-of-scope work. The Melville branch does HORIZONTAL
# infrastructure (traffic, civil, structural, electrical, environmental/geotech,
# landscape arch) plus MARINE/PORT structural work (per BD, Dec 2026) —
# "nothing vertical". A title that clearly names building / vertical work
# (architecture, building envelope, roofing, HVAC/mechanical, interiors,
# abatement, elevators) is not the branch's work → route to "Not Design Work".
# Treated as authoritative (greys even a detail-read "relevant"), BUT an
# infrastructure-discipline term in the same title (electrical, structural,
# bridge, roadway, substation, landscape, marine, …) vetoes it — so "Electrical
# Distribution Room" or "Landscape Architectural Design" stay in. Deliberately
# conservative: only unmistakable building words, so an infrastructure or marine
# job is never greyed by accident. Mechanical (building HVAC) is out per scope;
# marine/port is now IN. The AI prompt also reflects this; this gate just makes
# the clear building title-only cases grey instead of lingering yellow.
_VERTICAL_RE = re.compile(
    r"\b(building envelope|"
    r"exterior\s+(?:wall|replacement|renovation|repair|restoration|improvement)s?|"
    r"curtain wall|facade|roofs?|roofing|re-?roof(?:ing)?|"
    r"window\s+(?:and\s+door\s+)?replacement|"
    r"masonry(?:\s+(?:restoration|repair|pointing))?|re-?pointing|parapet|"
    r"waterproofing|hvac|mechanical design|interior fit[- ]?out|"
    r"interior renovation|tenant alteration|tenant fit|elevator|escalator|"
    r"asbestos|lead paint|lead abatement|abatement)\b", re.I)
# Infrastructure-discipline terms that VETO the vertical call (keep the item).
# Includes marine/port/maritime terms so marine structural work stays in scope.
_VERTICAL_OVERRIDE_RE = re.compile(
    r"\b(landscape|electrical|structural|civil|traffic|transportation|roadway|"
    r"highway|bridge|drainage|stormwater|storm drain|sewer|water main|"
    r"watermain|utility|substation|lighting|geotechnical|environmental|survey|"
    r"culvert|retaining|rail|transit|pavement|sidewalk|curb|signal|pedestrian|"
    r"bicycle|solar|photovoltaic|distribution|"
    r"marine|maritime|waterfront|pier|wharf|bulkhead|dredging|dock|pile)\b", re.I)


# Building COMPONENTS so unambiguous they're vertical even when an infra word
# is present — e.g. "Highway Garage Bay Doors Replacement": the garage is a
# building and "highway" only names the DPW department, so the normal override
# must NOT rescue it. These bypass _VERTICAL_OVERRIDE_RE.
_STRONG_VERTICAL_RE = re.compile(
    r"\b(garage (?:bay )?doors?|bay doors?|overhead doors?|roll-?up doors?|"
    r"sectional doors?|loading dock doors?|man doors?|"
    r"garage door replacement)\b", re.I)


def _is_vertical(title: str) -> bool:
    """True when the title is unmistakably building/vertical work. A strong
    building-component term (garage/bay/overhead doors, …) fires regardless of
    any infrastructure word; otherwise a general vertical term fires only when
    no infrastructure-discipline term is present to keep it in scope."""
    t = title or ""
    if _STRONG_VERTICAL_RE.search(t):
        return True
    if not _VERTICAL_RE.search(t):
        return False
    return not _VERTICAL_OVERRIDE_RE.search(t)


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    """Extract text from a PDF's bytes by writing to a TEMP file, reading it,
    and deleting it (nothing is kept on disk or committed to the repo). Tries
    pypdf, then pdfplumber, then the pdftotext CLI — whichever is available.
    Returns "" if none work."""
    import tempfile, os as _os, subprocess
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
            tf.write(pdf_bytes)
            tmp_path = tf.name

        # 1) pypdf (pure-python, most portable)
        try:
            from pypdf import PdfReader
            reader = PdfReader(tmp_path)
            text = " ".join((pg.extract_text() or "") for pg in reader.pages)
            if text.strip():
                return re.sub(r"\s+", " ", text).strip()
        except Exception:
            pass
        # 2) pdfplumber
        try:
            import pdfplumber
            with pdfplumber.open(tmp_path) as pdf:
                text = " ".join((pg.extract_text() or "") for pg in pdf.pages)
            if text.strip():
                return re.sub(r"\s+", " ", text).strip()
        except Exception:
            pass
        # 3) pdftotext CLI
        try:
            out = subprocess.run(["pdftotext", "-layout", tmp_path, "-"],
                                 capture_output=True, timeout=25)
            text = out.stdout.decode("utf-8", "ignore")
            if text.strip():
                return re.sub(r"\s+", " ", text).strip()
        except Exception:
            pass
        return ""
    finally:
        if tmp_path:
            try:
                _os.remove(tmp_path)   # discard — never kept
            except Exception:
                pass


def _fetch_detail_text(url: str) -> str:
    """Best-effort fetch of an opportunity's detail page. Returns plain text,
    or "" on any failure. Handles both HTML detail pages and PDF ads/RFPs:
    PDFs are downloaded to a temp file, text-extracted, and the file discarded.
    JS-heavy portals may still yield little — the classifier falls back to the
    title in that case."""
    if not url or not url.startswith("http"):
        return ""
    # Don't fetch shared listing pages — they return every opportunity at once,
    # which would contaminate this item's classification with others' scope.
    if any(s in url for s in SHARED_LISTING_URLS):
        return ""
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT_FETCH)
        if r.status_code != 200:
            return ""
        ctype = r.headers.get("Content-Type", "").lower()
        # PDF ads/RFPs (common on NYSCR): download to temp, extract, discard.
        if "pdf" in ctype or url.lower().endswith(".pdf"):
            return _extract_pdf_text(r.content)[:MAX_TEXT_CHARS]
        try:
            from bs4 import BeautifulSoup
            text = BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)
        except ImportError:
            text = re.sub(r"<[^>]+>", " ", r.text)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:MAX_TEXT_CHARS]
    except Exception:
        return ""


def _traffic_prompt(context: str) -> str:
    """Default domain prompt: TRAFFIC/transportation engineering."""
    return (
        "You screen government procurement opportunities for the Melville, NY "
        "branch of a MULTI-DISCIPLINE infrastructure engineering consulting "
        "firm. Decide whether the opportunity is a POTENTIAL CONTRACT for them.\n\n"
        "The branch's disciplines are all HORIZONTAL / INFRASTRUCTURE "
        "engineering (NOT vertical buildings):\n"
        "  • TRAFFIC / transportation — signals, ITS, signing & markings, MOT, "
        "complete streets, transportation planning & studies.\n"
        "  • CIVIL — roadway, highway & site civil, drainage & stormwater, "
        "WATER / SEWER & UTILITY infrastructure (mains, sewers, pump stations, "
        "conveyance), grading, surveying.\n"
        "  • STRUCTURAL — bridges, culverts, retaining walls, sign/signal "
        "structures, and structural inspection / NDT / condition surveys of "
        "those structures.\n"
        "  • ELECTRICAL — power, roadway/area lighting, substations, "
        "distribution, solar / PV, SCADA, signal power (infrastructure "
        "electrical, NOT building interiors).\n"
        "  • ENVIRONMENTAL / GEOTECHNICAL engineering.\n"
        "  • LANDSCAPE ARCHITECTURE — streetscape and site landscape design.\n\n"
        "The test is deliberately BROAD: mark it a potential contract if there "
        "is ANY scope in ANY of those disciplines the firm could perform — this "
        "INCLUDES not just design/plans but also construction inspection (CEI), "
        "construction support, construction management, resident engineering, "
        "studies, surveys, and inspection / condition assessment of "
        "infrastructure assets. Do NOT reject something merely because it is "
        "'inspection' or 'construction support' rather than pure design, NOR "
        "because it is civil / structural / electrical / environmental / "
        "geotechnical / landscape / marine rather than traffic.\n\n"
        "ALSO IN SCOPE: MARINE / PORT / WATERFRONT structural work — piers, "
        "wharfs, docks, bulkheads, piles, waterfront structures, dredging, and "
        "maritime inspection / design / construction administration / resident "
        "engineering. Treat this as structural engineering the branch performs "
        "(RELEVANT), the same as a bridge.\n\n"
        "VERTICAL = OUT. The branch does NOT pursue building / vertical work: "
        "architecture, building envelope (exterior walls, roofing, "
        "waterproofing, facade), building HVAC / MECHANICAL / plumbing / MEP, "
        "interior fit-out or renovation, elevators / escalators, tenant "
        "alterations, and asbestos / lead abatement. The SAME engineering "
        "discipline can be in or out depending on this: electrical / structural "
        "/ civil / geotechnical work for a BUILDING is vertical → NOT_RELEVANT, "
        "but that discipline for INFRASTRUCTURE (a substation, a bridge, a "
        "roadway, a sewer main, a retaining wall, a pier) IS relevant. Only "
        "MECHANICAL (building HVAC/plumbing) design is out as a discipline.\n\n"
        "IMPORTANT clarifications (these were being misjudged):\n"
        "- ADA work in a ROADWAY/TRANSIT context (curb ramps, pedestrian "
        "ramps, detectable warnings, sidewalk/pedestrian accessibility) IS "
        "traffic/transportation design work → RELEVANT. Only treat ADA as "
        "not-relevant when it's clearly about building interiors (elevators, "
        "restrooms, doorways).\n"
        "- Construction Inspection / CEI / construction support / resident "
        "engineering for roadway, highway, bridge, or transportation projects "
        "IS in scope → RELEVANT.\n"
        "- WAYFINDING, SIGNAGE, and GUIDE SIGNS for streets, roadways, trails, "
        "downtowns, or transit ARE transportation signing engineering → "
        "RELEVANT. This is a core discipline (sign design, placement, MUTCD "
        "compliance, structural sign supports) — do NOT dismiss it as mere "
        "'graphic design'. Only treat signage as not-relevant when it is purely "
        "interior/building directories or brand/logo graphic design with no "
        "street, roadway, or traffic context.\n"
        "- RAIL / RAILROAD / TRANSIT projects (commuter rail, light rail, "
        "subway, freight rail, rail corridors, stations, yards) ARE "
        "transportation infrastructure → RELEVANT — especially construction "
        "inspection (CI/CEI), resident engineering, term agreements, and design/"
        "engineering for them. The firm performs transportation construction "
        "inspection and engineering across ALL modes, rail and transit included. "
        "Do NOT reject something merely because it is 'rail' or 'transit' rather "
        "than 'highway/road'.\n"
        "- Bridge, highway, and roadway projects → RELEVANT when the "
        "opportunity is for a PROFESSIONAL SERVICE the firm performs — design, "
        "engineering, inspection (CEI/CI), construction management/support, "
        "resident engineering, planning, studies, surveys, or design-build. "
        "BUT a listing that is purely the physical CONSTRUCTION work itself — a "
        "contractor's build bid such as 'Rehabilitation of X Bridge', 'Taxiway "
        "Rehabilitation', 'Resurfacing of Roads', 'Replacement of Y', "
        "'Installation of Z' — with NO design/engineering/inspection/CM/planning "
        "component is NOT a potential contract for this DESIGN firm (contractors "
        "bid those). When you can see only the TITLE and it names just the "
        "construction with no professional-services word, answer 'unknown', not "
        "'relevant'.\n"
        "- USE THE SOLICITATION'S OWN CATEGORY when it is visible. An Invitation "
        "for Bid (IFB), a 'Construction Contracts' category, or a sealed low-bid "
        "construction procurement is the physical BUILD work → NOT_RELEVANT "
        "(unless it is design-build / CM-at-risk, or explicitly names a "
        "professional design/engineering/inspection/CM service). An RFP or RFQ "
        "for design, engineering, inspection, construction management, or "
        "planning is professional services → RELEVANT.\n"
        "- DRAINAGE for a HIGHWAY/ROADWAY context (roadway drainage, storm "
        "drainage, culverts, catch basins, roadway stormwater, ditches, a "
        "drainage term agreement under a DOT/highway work class) IS civil/"
        "transportation engineering → RELEVANT. Do NOT confuse highway "
        "drainage with municipal water/sewer UTILITY work — but BOTH are now "
        "in scope: highway drainage manages roadway runoff (core roadway "
        "design) AND municipal water / sewer / stormwater INFRASTRUCTURE "
        "(mains, sewers, pump stations, conveyance, collection systems) is "
        "CIVIL engineering the branch performs → RELEVANT. If the issuing "
        "agency is a DOT or the work class is Highway, drainage work is "
        "RELEVANT.\n"
        "- GREEN INFRASTRUCTURE / green stormwater infrastructure (GSI) in the "
        "STREET right-of-way — bioswales, rain gardens, greenstreets, stormwater "
        "greenstreets, 'street ends', curbside/sidewalk infiltration, permeable/"
        "porous pavement — IS roadway/streetscape stormwater design the firm "
        "performs → RELEVANT. Treat green infrastructure as not-relevant ONLY "
        "when it is purely parkland/landscaping with NO street, roadway, "
        "sidewalk, curb, or right-of-way component. If the title or scope "
        "mentions 'street', 'street end', 'roadway', 'sidewalk', 'curb', or "
        "'greenstreet', lean RELEVANT even when it also says 'park' or "
        "'parks'.\n"
        "- A set-aside / eligibility qualifier in the title — '(Small Business "
        "Enterprises)', '(SBE)', '(DBE)', '(MBE)', '(WBE)', '(M/WBE)', 'Small "
        "Business' — describes WHO may bid, NOT the work scope. IGNORE it when "
        "judging relevance; judge only by the engineering scope words. Two "
        "titles that differ only by such a qualifier must get the SAME "
        "verdict.\n\n"
        "RELEVANT examples: traffic signals/signalization, signing and "
        "pavement markings, maintenance and protection of traffic (MOT/MPT/"
        "WZTC), traffic and safety studies, corridor/intersection work, ITS, "
        "pedestrian/bicycle/complete-streets, ADA curb ramps, roadway/highway/"
        "bridge design or inspection, highway/roadway drainage and storm "
        "drainage design, green infrastructure / greenstreets / bioswales in "
        "the street right-of-way or at street ends, rail/railroad/transit "
        "construction inspection or engineering (incl. CI/CEI term agreements "
        "for rail projects), transportation planning, construction "
        "inspection/support for transportation projects, survey or term "
        "agreements tied to transportation work. ALSO RELEVANT across the "
        "other disciplines: ELECTRICAL design/engineering for substations, "
        "power distribution, roadway/area lighting, solar/PV, SCADA; "
        "STRUCTURAL design, inspection, NDT or condition surveys of bridges, "
        "culverts, retaining walls, sign/signal structures; CIVIL water/sewer/"
        "stormwater infrastructure, utility relocation, site civil; "
        "ENVIRONMENTAL and GEOTECHNICAL engineering; LANDSCAPE ARCHITECTURE "
        "for streetscapes and site design; MARINE / PORT / WATERFRONT structural "
        "work (piers, wharfs, docks, bulkheads, piles, dredging, maritime "
        "inspection/design/CA/REI). Generic 'professional engineering "
        "services', 'design services', 'A/E services', or on-call/term "
        "agreements that could fall in any of these disciplines → RELEVANT "
        "unless the scope is clearly building/vertical.\n\n"
        "NOT RELEVANT examples (VERTICAL / buildings or out-of-scope): "
        "building renovations and envelopes, architecture/architectural "
        "design, interior/elevator/restroom ADA, HVAC / MECHANICAL design / "
        "plumbing / building MEP, roofing/painting/waterproofing/facade, "
        "electrical/geotechnical/structural/civil design that is clearly for "
        "a BUILDING, asbestos/lead abatement, radio/IT/software, real estate, "
        "appraisals, concessions, janitorial or security services, ornamental "
        "landscaping or purely-parkland green space with no street/roadway/"
        "right-of-way component. (Water/sewer/stormwater INFRASTRUCTURE and "
        "substations/power are now RELEVANT civil/electrical work — do NOT "
        "put them here.)\n\n"
        "When in doubt, lean RELEVANT — it is better to surface a maybe than "
        "hide a real one.\n\n"
        "SEPARATELY, detect a SUBCONTRACTOR / FIELD-WORK pattern. Some ads are "
        "posted by a PRIME design firm (an A/E consultant that ALREADY HOLDS "
        "the design contract) seeking to retain a SUBCONTRACTOR to perform "
        "physical FIELD work — e.g. soil boring, geotechnical drilling, "
        "pavement coring, test pits, field sampling, survey crews, or the "
        "physical labor/testing that FEEDS a design rather than being design "
        "itself. Signals: the 'Company' or advertiser is a private A/E firm "
        "(not a government agency); language like 'is seeking to retain a "
        "subcontractor', 'under contract with NYSDOT', 'to provide [field "
        "service]'; ad type 'Contractor Ads'. When you see this pattern, set "
        "\"sub\": true. This is INDEPENDENT of relevance — a field-sub ad on a "
        "traffic project is still 'relevant' (keep it), but flag sub=true so "
        "the reader knows the DESIGN is already awarded and only physical/field "
        "sub-work is being advertised. If it's a normal agency solicitation or "
        "a prime seeking design/engineering subconsultants, set \"sub\": false."
        "\n\n"
        "ALSO flag GEOGRAPHY (annotation only — this NEVER changes relevance). "
        "The firm's offices and work are the NYC metro area, Long Island, the "
        "Hudson Valley, the Capital District (Albany), New Jersey, and "
        "Connecticut. If the opportunity's location is CLEARLY far outside that "
        "footprint — Western NY (Buffalo, Rochester, Niagara Falls, "
        "Orleans/Erie/Monroe/Niagara counties), Central NY (Syracuse/Onondaga), "
        "the Southern Tier, or the North Country — set \"far\": true. If the "
        "location is in-region, is only a statewide/multi-region contract, is "
        "not stated, or you are at all unsure, set \"far\": false. A 'far' item "
        "still stays in the digest; the flag only tells the reader the site is a "
        "long way from the offices.\n\n"
        f"{context}\n"
        "Respond with ONLY a compact JSON object, no other text:\n"
        '{"v": "relevant"|"not_relevant"|"unknown", "sub": true|false, '
        '"far": true|false, "r": "<reason, max 10 words>"}'
    )


# Swappable prompt builder. The CM pipeline (rfx_cm_classify) sets this to its
# own domain prompt so it can reuse ALL the fetch/PDF/threading/safeguard
# machinery in this module without duplicating it.
_PROMPT_BUILDER = _traffic_prompt


def set_prompt_builder(fn) -> None:
    """Override the domain prompt (used by the CM pipeline)."""
    global _PROMPT_BUILDER
    _PROMPT_BUILDER = fn


def _classify_one(item: dict, api_key: str) -> tuple[str, str, bool, bool, bool]:
    """Return (verdict, reason, had_detail, is_sub, is_far) for one item. verdict
    in {"relevant", "not_relevant", "unknown"}; is_sub flags a prime advertising
    for a field-work subcontractor; is_far flags a location clearly outside the
    firm's region (annotation only). Never raises — returns
    ("unknown", "", had_detail, False, False) on any problem, so the caller fails
    open."""
    title = item.get("title", "")
    detail = _fetch_detail_text(item.get("url", ""))
    had_detail = bool(detail)
    source_hint = f"[{item.get('source','')} / {item.get('agency','')}]"
    context = f"Title: {title}\nSource: {source_hint}\n"
    if detail:
        context += f"Detail page excerpt: {detail}\n"
    else:
        context += (
            "Detail page: COULD NOT BE FETCHED. You have ONLY the title above. "
            "Do NOT invent or assume specific scope details you cannot see. In "
            "particular, do NOT infer 'interior' or 'building' scope just "
            "because a place name (e.g. 'Town Hall', 'Station', 'Courthouse') "
            "appears — an 'ADA Ramp' or 'sidewalk' at such a location is often "
            "PEDESTRIAN/roadway work, which IS relevant. Judge only from what "
            "the title actually states, and when it names a transportation, "
            "roadway, pedestrian/ADA-ramp, bridge, or traffic term, lean "
            "RELEVANT. If the title is truly too vague to tell, answer "
            "'unknown'.\n")

    prompt = _PROMPT_BUILDER(context)
    try:
        resp = requests.post(
            OPENROUTER_URL,
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
            json={"model": MODEL,
                  "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0},
            timeout=TIMEOUT_LLM,
        )
        # Surface real API failures instead of swallowing them. One shared flag
        # so we log the FIRST failure's detail (status + body) rather than
        # spamming it 75 times — enough to diagnose expired key / no credits /
        # rate limit from the run log.
        if resp.status_code != 200:
            global _LLM_ERR_LOGGED
            if not _LLM_ERR_LOGGED:
                _LLM_ERR_LOGGED = True
                print(f"[classify] OpenRouter HTTP {resp.status_code}: "
                      f"{resp.text[:200]}")
            return "unknown", "", had_detail, False, False
        content = resp.json()["choices"][0]["message"]["content"]
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
        import json
        v = json.loads(content)
        verdict = str(v.get("v", "unknown")).lower()
        if verdict not in ("relevant", "not_relevant", "unknown"):
            verdict = "unknown"
        is_sub = bool(v.get("sub", False))
        is_far = bool(v.get("far", False))
        return verdict, str(v.get("r", ""))[:80], had_detail, is_sub, is_far
    except Exception as e:
        global _LLM_ERR_LOGGED2
        if not _LLM_ERR_LOGGED2:
            _LLM_ERR_LOGGED2 = True
            print(f"[classify] OpenRouter call failed: {type(e).__name__}: {e}")
        return "unknown", "", had_detail, False, False


def classify_results(results: list[dict]) -> list[dict]:
    """Annotate each item with a design/construction note. Fails open."""
    mode = (os.environ.get("CLASSIFY_MODE") or "on").lower()
    if mode == "off" or not results:
        return results

    api_key = os.environ.get("OPENROUTER_API_KEY", "")
    if not api_key:
        print("[classify] OPENROUTER_API_KEY not set - skipping.")
        return results

    verdicts = {}
    try:
        # Fetch + classify in parallel; each _classify_one is self-contained
        # and never raises, so one bad item can't sink the batch.
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_FETCH_WORKERS) as ex:
            futures = {ex.submit(_classify_one, item, api_key): idx
                       for idx, item in enumerate(results)}
            for fut in concurrent.futures.as_completed(futures, timeout=300):
                idx = futures[fut]
                try:
                    verdicts[idx] = fut.result()
                except Exception:
                    verdicts[idx] = ("unknown", "", False, False, False)
    except Exception as e:
        print(f"[classify] batch failed ({e}) - leaving items unannotated.")
        return results

    n_notrel = n_rel = n_rescued = n_sub = n_strong = n_far = n_capped = 0
    n_constr = n_vert = 0
    for idx, (verdict, reason, had_detail, is_sub, is_far) in verdicts.items():
        item = results[idx]
        title = item.get("title", "")

        # CONSTRUCTION → NOT DESIGN WORK (traffic runs only). The firm sells
        # DESIGN/engineering, not physical construction. If the title has an
        # engineering-services signal (design, engineering, inspection, CM,
        # planning, study, design-build, TD/CSS, REI, PMC, …) it's treated as an
        # engineering job and this gate is skipped. Otherwise, when the source's
        # own category says construction (an IFB, or a 'Construction Contracts'
        # department) OR the title names unambiguous construction/build work, tag
        # it not_relevant so it drops to the "Not Design Work" block. The category
        # signal is authoritative; a construction-word title defers to a
        # detail-page read that judged it relevant (we trust what the AI actually
        # read). Design-build/CM-at-risk survive via the engineering-hint check.
        # An RFP (professional-services solicitation, per the source's own type)
        # is a potential lead even when its title only names the project ("Rehab
        # of X Bridge") — so it must NOT be greyed as construction. This closes
        # the title-only gap for BidNet / RFP-portal sources.
        forced_out = False

        # VERTICAL / BUILDING → NOT DESIGN WORK. Runs first and fires even when the
        # title says "design"/"engineering" — "Architectural Design Services" is
        # still vertical. An infrastructure-discipline term in the title vetoes
        # it (see _is_vertical). Authoritative: greys even a detail-read
        # "relevant", and is NOT rescued for title-only items.
        if _PROMPT_BUILDER is _traffic_prompt and _is_vertical(title):
            verdict = "not_relevant"
            reason = "vertical/building work; not in branch's scope"
            forced_out = True
            n_vert += 1

        # GOODS / NON-DESIGN LABOR → NOT DESIGN WORK. Runs regardless of the
        # eng-hint, so an "On-Call"/"Term" wrapper can't rescue a commodity
        # supply or construction-labor bid. Safe from the title alone, so it
        # forces out even title-only items (no title-only rescue below).
        if (not forced_out and _PROMPT_BUILDER is _traffic_prompt
                and _is_goods_or_labor(title)):
            verdict = "not_relevant"
            reason = "goods/commodity or non-design labor service; not design/engineering"
            forced_out = True
            n_constr += 1

        is_rfp = item.get("sol_type") == "RFP"
        if (not forced_out and _PROMPT_BUILDER is _traffic_prompt
                and not _has_eng_hint(title) and not is_rfp):
            cat_constr = _is_construction_category(item)
            gi_install = bool(_GI_INSTALL_RE.search(title))
            title_constr = bool(_CONSTRUCTION_TITLE_RE.search(title))
            # Category and GI-installation are authoritative (override even a
            # detail-read "relevant"); a plain construction-word title defers to
            # a detail read that judged it relevant.
            if (cat_constr or gi_install
                    or (title_constr and not (had_detail and verdict == "relevant"))):
                why = ("portal category" if cat_constr
                       else "green-infrastructure installation" if gi_install
                       else "title")
                verdict = "not_relevant"
                reason = f"construction/build work ({why}); not design/engineering"
                forced_out = True
                n_constr += 1

        # SAFEGUARD: never filter out an item the AI could only see the TITLE of.
        # Without reading the actual solicitation, a "not_relevant" call is a
        # guess — and filtering on a guess is exactly the over-filtering to
        # avoid. Downgrade title-only "not_relevant" to "unknown" so it stays in
        # the main view rather than the filtered block. (A construction item
        # forced above is intentionally NOT rescued — that's the whole point.)
        if verdict == "not_relevant" and not had_detail and not forced_out:
            verdict = "unknown"
            n_rescued += 1

        # DETERMINISTIC CONSISTENCY: if the title itself names unambiguous
        # traffic/engineering scope but the LLM only reached "unknown" (common on
        # title-only items, and the cause of two near-identical titles getting
        # different tags), upgrade to "relevant" so the verdict is stable. Only
        # touches "unknown" — a confident "not_relevant" read from a real detail
        # page is left alone.
        # TRAFFIC-DOMAIN ONLY: _strong_relevant checks TRAFFIC phrases, so it is
        # gated to traffic runs. The CM pipeline reuses this same classify_results
        # with its own prompt (set_prompt_builder(_cm_prompt)), and must NOT get
        # traffic-phrase upgrades — so skip the rule unless the traffic prompt is
        # the one active.
        if (verdict == "unknown" and _PROMPT_BUILDER is _traffic_prompt
                and _strong_relevant(item.get("title", ""))):
            verdict = "relevant"
            if not reason:
                reason = "clear engineering-services scope in title"
            n_strong += 1

        # ENGINEERING-HINT CAP (title-only): "potential contract" is reserved for
        # opportunities whose TITLE signals professional/design work. When we only
        # saw the title and it names just physical construction (e.g.
        # "Rehabilitation of X Bridge", "Taxiway Rehabilitation", "Resurfacing of
        # Roads") with NO design/engineering/inspection/CM/planning/study/
        # consulting/term-agreement/design-build signal, it's a contractor build
        # bid, not a design lead — so cap it at "unknown" (still shown in the main
        # view, just not flagged green). Only title-only + traffic runs: a
        # detail-page read is trusted, and CM has its own prompt.
        if (verdict == "relevant" and not had_detail
                and _PROMPT_BUILDER is _traffic_prompt
                and not _has_eng_hint(item.get("title", ""))):
            verdict = "unknown"
            reason = ("construction/build scope; no design/engineering-services "
                      "signal in title")
            n_capped += 1

        # Annotations that STAY in the main view but add context to the reason
        # line: a field-work sub ad, and a location clearly outside the firm's
        # region. Neither changes the relevance verdict — they only inform.
        item["is_sub_fieldwork"] = is_sub
        item["is_far_region"] = is_far
        notes = []
        if is_sub:
            notes.append("sub/field work — design already awarded")
            n_sub += 1
        if is_far:
            notes.append("⚠ far from region")
            n_far += 1

        def _with_notes(base: str) -> str:
            if not notes:
                return base
            joined = " — ".join(notes)
            return f"{base} — {joined}" if base else joined

        if verdict == "not_relevant":
            item["relevance"] = "not_relevant"
            item["relevance_reason"] = _with_notes(reason or "")
            n_notrel += 1
        elif verdict == "relevant":
            item["relevance"] = "relevant"
            # Relevant items normally have no reason line; surface the sub/far
            # notes so they're visible at a glance.
            item["relevance_reason"] = _with_notes("")
            n_rel += 1
        else:
            item["relevance"] = "unknown"
            # Keep the reason for unknowns so you can see the AI's read, but it
            # stays in the main view either way.
            item["relevance_reason"] = _with_notes(reason or "")
            item["relevance_title_only"] = not had_detail
            continue
        item["relevance_title_only"] = not had_detail

    # Any item the classifier didn't return a verdict for -> unknown
    for it in results:
        it.setdefault("relevance", "unknown")

    print(f"[classify] tagged {n_rel} potential-contract, "
          f"{n_notrel} not-relevant, "
          f"{len(results) - n_rel - n_notrel} unmarked, of {len(results)}"
          + (f" ({n_rescued} title-only kept in main view)" if n_rescued else "")
          + (f" ({n_strong} upgraded by strong-title rule)" if n_strong else "")
          + (f" ({n_capped} capped to unknown - no eng-services hint)" if n_capped else "")
          + (f" ({n_constr} to not-design: construction)" if n_constr else "")
          + (f" ({n_vert} to not-design: vertical/building)" if n_vert else "")
          + (f" [{n_sub} flagged sub/field-work]" if n_sub else "")
          + (f" [{n_far} flagged far-from-region]" if n_far else "")
          + ".")
    return results
