"""
rfx_common.py
-------------
Shared helpers used by both rfx_alert.py and rfx_playwright_sources.py:
the keyword/NAICS relevance filter and a standard result shape.

Keeping this in one place means you tune your keyword list ONCE and every
source picks up the change.
"""

import re

# ─── Relevance filter ─────────────────────────────────────────────────────────
# Multi-word / ordinary words are matched as case-insensitive substrings.
PHRASE_KEYWORDS = [
    "traffic", "traffic signal", "signalization", "traffic engineering",
    # signal work not always phrased as "traffic signal" (e.g. Nassau's
    # "Signal Communication Phase III"). Specific phrases only — NOT bare
    # "signal", which would false-match fire-alarm/radio/IT signals.
    "signal communication", "signal interconnect", "signal system",
    "signal timing", "signalized intersection", "signal upgrade",
    "adaptive signal", "signal controller",
    "intelligent transportation", "roadway", "highway", "intersection",
    "pavement marking", "signing", "work zone", "maintenance of traffic",
    "maintenance and protection of traffic", "construction inspection",
    "resident engineering", "construction support", "transportation",
    "pedestrian", "bicycle", "complete streets", "traffic calming",
    "corridor", "safety study", "road diet", "guiderail", "guide rail",
    "sign structure", "variable message", "capacity analysis",
    "transportation planning", "civil engineering", "engineering services",
    "multimodal", "mobility", "streetscape", "design services",
    "professional engineering", "term agreement", "on-call", "on call",
    # -- Agent-noun engineering titles: RFQs often name the ROLE ("Civil
    #    Engineer") rather than "...Engineering" (e.g. Newark HA "RFQ-Civil
    #    Engineer"). Discipline-specific two-word phrases, so generic
    #    software/sales/network "engineer" noise can't slip in. --
    "civil engineer", "structural engineer", "electrical engineer",
    "transportation engineer", "traffic engineer", "geotechnical engineer",
    "professional engineer", "consulting engineer", "engineering consultant",
    "engineering firm",
    # -- ADA / accessibility (added: was missing, caused ADA design-build miss) --
    "curb ramp", "curb ramps", "detectable warning", "pedestrian ramp",
    "ada compliance", "ada transition", "ada upgrade",
    # -- Project-delivery terms (titles often use these instead of a discipline) --
    "design-build", "design build", "design-bid-build",
    "progressive design-build", "task order", "idiq",
    # -- Safety programs & planning — the Safe Streets for All (SS4A) / Vision
    #    Zero wave generates a LOT of these; titles say "Safe Streets" /
    #    "Safety Action Plan", which "complete streets"/"safety study" miss. --
    "safe streets", "safety action plan", "ss4a", "vision zero",
    "road safety audit", "road safety", "roadway safety", "traffic safety",
    "systemic safety", "safety improvement", "safety improvements", "arterial",
    # -- Roadway / civil scopes a title may lead with instead of a discipline --
    "roundabout", "traffic study", "traffic impact", "traffic operations",
    "speed management", "speed study", "speed hump", "speed table",
    "resurfacing", "milling and resurfacing", "road reconstruction",
    "roadway reconstruction", "roadway lighting", "street lighting",
    "highway lighting", "construction engineering",
    "culvert", "retaining wall", "drainage", "storm drainage", "stormwater",
    "green infrastructure", "greenstreet", "wayfinding", "guide sign",
    "right-of-way", "right of way",
    "topographic survey", "land surveying", "route survey",
    "parking study", "parking management",
    # -- Transit / rail (specific phrasings — bare "rail"/"transit" are too broad:
    #    they'd hit "guardrail", "transition") --
    "public transit", "mass transit", "bus rapid transit", "transit station",
    "railroad", "light rail", "commuter rail", "passenger rail", "grade crossing",
    # -- Aviation infrastructure (airport landside/airfield civil). Bare "airport"
    #    AND bare "aviation" are omitted — "aviation" matched the PANYNJ
    #    "Aviation Delegated Procurement" DEPARTMENT name and pulled in warehouse
    #    leases/concessions. These infra-specific terms don't have that problem. --
    "runway", "taxiway", "airfield", "landside",
    # -- Federal programs that show up verbatim in titles --
    "reconnecting communities", "transportation alternatives",
    # -- Environmental-planning catch. "conservation plan" is narrow and catches
    #    NYS Parks ecological/HCP jobs (e.g. the Long Island Piping Plover Habitat
    #    Conservation Plan). NOTE: bare "consultant" is deliberately NOT here —
    #    too broad for every source — so it lives only in the Parks scraper's own
    #    matcher (rfx_parks._parks_matches) instead. --
    "conservation plan",
]

# Short ALL-CAPS acronyms — matched on word boundaries so we don't hit, e.g.,
# "its" inside "limits" or "mot" inside "motor".
ACRONYM_KEYWORDS = ["ITS", "MOT", "MPT", "WZTC", "CEI", "VMS", "PVMS", "TMC",
                    "RWIS", "ADA", "APS",
                    # safety/funding programs & devices, all distinctive uppercase
                    "HSIP", "CMAQ", "TSMO", "BRT", "RRFB"]
_ACRONYM_RE = re.compile(r"\b(" + "|".join(ACRONYM_KEYWORDS) + r")\b")

# Whole-word keywords — case-insensitive but boundary-checked, so "bridge"
# doesn't hit inside "Cambridge" or "Bridgehampton".
WORD_KEYWORDS = ["bridge", "bridges"]
_WORD_RE = re.compile(r"\b(" + "|".join(WORD_KEYWORDS) + r")\b", re.IGNORECASE)

# Engineering Services + Landscape Architecture (used streetscape/multimodal).
NAICS_CODES = ["541330", "541320"]

# Phrases that signal NON-engineering notices (a vendor to *operate* a food/retail
# stand on a plaza, etc.). These are deliberately operator-specific so they can't
# clip plaza/streetscape DESIGN or construction work, which is in scope.
NEGATIVE_PHRASES = [
    "subconcession", "concession", "snack bar", "kiosk", "newsstand",
    "food and beverage", "hospitality", "riding stable", "golf course",
    "market subconcession",
    # --- False-friends that keyword-match but are NOT traffic engineering. ---
    # Each phrase is deliberately SPECIFIC so it can only hit the junk, never
    # real design/inspection work:
    "bus transportation for",   # moving people (shelter clients, students), not
                                # transit engineering — the "for <people>" is key
    "transportation for shelter",
    "transportation services for",  # a service contract to transport people
    "vehicle advertising",      # selling ad space on buses, not engineering
    "bus and paratransit vehicle advertising",
    "career readiness",         # workforce/jobs program
    "travel reservation",       # trip-booking service
    "ticketing services",       # ticket-booking service
    "leachate",                 # landfill systems — never traffic
    "e-bike battery",           # battery cabinets RFI, not roadway design
    "refrigeration systems",    # building HVAC/refrigeration maintenance
    # --- Guards for the broader scope terms added below (resurfacing/drainage/
    # safety), so they can't clip the obvious non-roadway look-alikes. ---
    "pool resurfacing", "court resurfacing", "tennis court",   # recreational
    "roof drainage", "foundation drainage",                    # building
    "life safety",              # building fire/life-safety, not roadway safety
    "food safety", "fire safety",
    "arterial catheter", "arterial line", "arterial blood",    # MEDICAL arterial,
    "intra-arterial", "peripheral arterial",                   # not roadway
    "occupational safety", "workplace safety",  # HR/facility safety, not roadway
    "aviation fuel", "aviation insurance",      # not airfield infrastructure
]


def _default_matches(*text_parts) -> bool:
    """True if any provided text contains a relevant keyword/acronym/NAICS code
    AND no negative phrase is present. (Traffic/transportation domain.)"""
    blob = " ".join(p for p in text_parts if p)
    low = blob.lower()
    if any(neg in low for neg in NEGATIVE_PHRASES):
        return False
    if any(kw in low for kw in PHRASE_KEYWORDS):
        return True
    if _ACRONYM_RE.search(blob):  # case-sensitive-ish boundary check on original
        return True
    if _WORD_RE.search(blob):     # whole-word check (e.g. "bridge", not "Cambridge")
        return True
    if any(code in blob for code in NAICS_CODES):
        return True
    return False


# Swappable matcher. The CM pipeline (rfx_cm_alert) flips this to the CM keyword
# filter BEFORE scraping, so the same scrapers filter for CM candidates instead
# of traffic — no scraper duplication. Defaults to the traffic matcher.
_MATCHER = _default_matches


def set_matcher(fn) -> None:
    """Override the keyword matcher used by all scrapers (used by CM pipeline).
    Pass None to restore the default traffic matcher."""
    global _MATCHER
    _MATCHER = fn if fn is not None else _default_matches


def matches(*text_parts) -> bool:
    """Delegates to the active matcher (traffic by default, CM when swapped)."""
    return _MATCHER(*text_parts)


def result(source, agency, title, url, date=None, extra=None, due=None) -> dict:
    """Standard result shape so every source produces identical dicts."""
    return {
        "source": source,      # e.g. "SAM.gov", "PANYNJ Bonfire"
        "agency": agency or "",
        "title": (title or "").strip(),
        "url": url or "",
        "date": date or "",
        "due": due or "Unknown",   # closing/response date, or "Unknown"
        "extra": extra or "",  # solicitation #, reference, etc.
    }
