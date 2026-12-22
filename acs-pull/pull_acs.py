#!/usr/bin/env python3
"""
Voyce for Paws - ACS at-risk animal refresh.

Downloads the City of San Antonio ACS "Capacity Euthanasia List" PDF, parses the
per-animal narrative blocks, classifies each animal, enriches new animals with a
photo from their ACS PetSearch page, and reconciles into the live acs_animals
table via acs_apply_pull().

Status model (status_key -> public_status):
  euthanasia  -> Euthanasia in progress — act immediately
  b6spt       -> SOS (B6-SPT) · save now         office_crit -> Critical · Office
  immediate   -> Critical · save today (euthanized today)
  scheduled   -> Euthanasia date set · high risk (firm future date)
  atrisk      -> At risk (capacity date, no active/passed date)   office -> Office
  adopthold   -> ACS Adoption Hold               adoption    -> ACS Rescue Hold
  foster      -> ACS Foster Hold                 watch       -> Foster Pending
  secured     -> Secured                         euthanized  -> In Memoriam

  'euthanasia' means the dog is in the EUTHANASIA kennel right now (being
  euthanized). When ACS drops a dog off the list, acs_apply_pull() decides its
  fate by the last saved ACS banner (status_text), NOT by kennel alone:
  only a banner that confirms euthanasia ("was/has been euthanized", or a firm
  "euthanized today") moves the dog to 'euthanized' (In Memoriam) permanently.
  A conditional "could be euthanized after {date}" or any other drop-off is
  treated as 'left' (No longer listed) -- that dog may have been rescued.

  All "today" logic uses San Antonio (Central) time — ACS's operating clock —
  not the runner's UTC, so the list date and today/scheduled rollover are honest.

Classification precedence (the right-side banner text beats a possibly-stale kennel):
  1. note "has been / was euthanized"               -> euthanized (In Memoriam)
  2. kennel EUTHANASIA (in the room now)            -> euthanasia
  3. note "Placement has been secured"              -> secured
  4. hold banner: ADOPTION HOLD -> adopthold; RESCUE HOLD -> adoption;
     FOSTER HOLD -> foster; "family is coming" -> watch. A hold is respected
     even when the kennel still reads Office/B6/SPT (ACS often does not move the
     animal), so the banner is the more reliable signal than a stale kennel.
  5. kennel B6* / *SPT* (staged out of gen-pop for euthanasia) -> b6spt
  6. kennel OFFICE is a LOCATION, not automatically critical — read the banner:
       "euthanized today" / firm "euthanized on {date}" -> immediate (save today;
       kennel still shows OFFICE on the card)
       otherwise (a conditional "could be euthanized after {date}", or no
       euthanasia wording at all)    -> atrisk (At risk; kennel shows OFFICE)
  7. kennel OUTSIDE* (OUTSIDE3 etc.)                -> outside_crit (Critical (OUTSIDE3))
  8. "euthanized today"                             -> immediate (High risk today)
     "euthanized on {future date}"                  -> scheduled (Euthanasia date set)
  9. otherwise (incl. "euthanized after {date}")    -> atrisk

PDF LAYOUT NOTE (Sept 2026): ACS reorganised the per-animal block. The kennel
left the animal-ID line and moved into its own labelled section, the stats
header changed shape, and the euthanasia banner was reworded. The parsing below
accepts BOTH the old and the current layouts so historical records still read
correctly — see VAL_RE, parse_stats() and EUTH_BY_RE.

Env vars:
  SUPABASE_URL                (optional; host auto-detected/fixed)
  SUPABASE_SERVICE_ROLE_KEY   (required)
  PDF_URL                     (default: ACS capacity euthanasia PDF)
  WRITE_DEBUG                 (default: true)
  ENRICH_PHOTOS               (default: true)
  MAX_PHOTO_FETCHES           (default: 60 per run)
"""
import io
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import requests
import pdfplumber

# ACS operates on San Antonio (Central) time. All "today" logic is anchored here
# so the list date and today/scheduled rollover don't drift on the UTC runner.
CENTRAL = ZoneInfo("America/Chicago")

DEFAULT_SUPABASE_URL = "https://okmukfrhvqkxphzueqww.supabase.co"


def _clean_url(raw):
    raw = (raw or "").strip()
    m = re.search(r"([a-z0-9-]+\.supabase\.co)", raw, re.I)
    return f"https://{m.group(1)}" if m else DEFAULT_SUPABASE_URL


SUPABASE_URL = _clean_url(os.environ.get("SUPABASE_URL", ""))
SERVICE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
PDF_URL = os.environ.get(
    "PDF_URL", "https://www.sanantonio.gov/acs/ACS_website_euth_capacity.pdf"
)
WRITE_DEBUG = os.environ.get("WRITE_DEBUG", "true").lower() == "true"
ENRICH_PHOTOS = os.environ.get("ENRICH_PHOTOS", "true").lower() == "true"
MAX_PHOTO_FETCHES = int(os.environ.get("MAX_PHOTO_FETCHES", "60"))

REST = f"{SUPABASE_URL}/rest/v1"
HEADERS = {
    "apikey": SERVICE_KEY,
    "Authorization": f"Bearer {SERVICE_KEY}",
    "Content-Type": "application/json",
}
UA = {"User-Agent": "VoyceForPaws-ACS/1.0"}

SPECIES = {
    "DOG", "CAT", "PUPPY", "KITTEN", "RABBIT", "BIRD", "OTHER", "LIVESTOCK",
    "REPTILE", "FERRET", "HAMSTER", "GUINEA", "PIG", "HORSE", "GOAT",
}

DEMO_RE = re.compile(r"^\(([A-Z])\)\s*Estimated Age\s+(.*)$")
# The kennel used to be the third token on the animal-ID line
# ("A826358 09/16/2026 S4041"). ACS moved it into its own labelled block in
# Sept 2026, so that token is simply absent now and requiring it meant due_out
# and kennel were BOTH discarded. Optional keeps old records parsing too.
VAL_RE = re.compile(r"^(A\d{6})(?!\d)\s+(\d{1,2}/\d{1,2}/\d{4})(?:\s+(\S+))?")
ID_RE = re.compile(r"\b(A\d{6})(?!\d)")
BARE_ID_RE = re.compile(r"^A\d{6}$")
# "Evaluation Notes:", "Vet Exam Notes:", "Medical Notes:" ... on a line of their own.
NOTES_HDR_RE = re.compile(r"^[A-Za-z /]{0,30}notes:\s*$", re.I)
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 .'&()/-]*$")
EUTH_ON_RE = re.compile(r"euthanized on\s+(\d{1,2}/\d{1,2}/\d{4})", re.I)
EUTH_TODAY_RE = re.compile(r"euthanized today", re.I)
EUTH_AFTER_RE = re.compile(r"euthanized after\s+(\d{1,2}/\d{1,2}/\d{4})", re.I)
# ACS's current wording for the deadline. The banner reads
#   "I need to leave with an approved transfer (rescue) partner, foster, or
#    adopter by 10/07/2026 or I may be euthanized."
# and wraps across lines in the extracted text, so this is matched against the
# whole block rather than a single line. This is ACS's OWN published date — we
# never infer or round a euthanasia date from anything else.
EUTH_BY_RE = re.compile(
    r"by\s+(\d{1,2}/\d{1,2}/\d{4})\s+or\s+I\s+may\s+be\s+euthanized", re.I
)
# The right-side euthanasia banner clause for a dog, stored verbatim as
# status_text so drop-off reconciliation can tell a confirmed death
# ("was/has been euthanized", "euthanized today") from a mere risk warning
# ("could be euthanized after {date}").
EUTH_TEXT_RE = re.compile(r"[^.\n]*euthaniz[^.\n]*", re.I)
# The stats block header. ACS has published it in several shapes:
#   "Size Days At Shelter At Risk Since"            (old)
#   "Weight Days At Shelter At Risk Since"          (old)
#   "Kennel Size Days At Shelter"                   (current)
#   "Kennel Weight Days At Shelter Heartworm Test"  (current)
# so the columns are read by NAME instead of by fixed position.
COLS_RE = re.compile(
    r"Kennel|Size|Weight|Days At Shelter|At Risk Since|Heartworm Test", re.I
)

OG_RE = re.compile(r'property=["\']og:image["\'][^>]*content=["\']([^"\']+)', re.I)
OG_RE2 = re.compile(r'content=["\']([^"\']+)["\'][^>]*property=["\']og:image["\']', re.I)
GALLERY_RE = re.compile(
    r'https://webapp1\.sanantonio\.gov/ACSPetAdopt/\d+/[^\s"\'<>]+?\.(?:png|jpg|jpeg)', re.I
)
PETCONNECT_RE = re.compile(r'https://24petconnect\.com/image/[^\s"\'<>]+', re.I)

# status_key -> friendly label shown to the public. This mirrors Voyce's earlier
# board taxonomy: euthanasia now, the B6/SPT "SOS · save now" prep group, the
# OFFICE groups (critical vs not), a firm scheduled date, general at-risk, the
# three ACS holds, foster pending, secured, In Memoriam, and an Unknown tripwire.
PUBLIC = {
    "euthanasia": "Euthanasia in progress — act immediately",
    "euthanized": "In Memoriam",
    "b6spt": "SOS (B6-SPT) · save now",
    "office_crit": "Critical · Office",
    "outside_crit": "Critical (OUTSIDE3) · save now",
    "immediate": "Critical · save today",
    "highrisk": "Euthanasia date set · high risk",
    "scheduled": "Euthanasia date set · high risk",
    "atrisk": "At risk",
    "office": "Office",
    "adoption": "ACS Rescue Hold",
    "adopthold": "ACS Adoption Hold",
    "foster": "ACS Foster Hold",
    "watch": "Foster Pending",
    "secured": "Secured",
    "following_up": "Following up with ACS",
    "unknown": "Unknown",
}

# Keys that carry a euthanasia deadline for the live countdown.
CRITICAL_KEYS = ("b6spt", "immediate", "scheduled", "highrisk", "office_crit", "outside_crit")


def log(*a):
    print(*a, flush=True)


def norm(s):
    if s is None:
        return None
    s = str(s).replace("\n", " ").strip()
    return s or None


def to_int(s):
    s = norm(s)
    if not s:
        return None
    m = re.search(r"-?\d+", s.replace(",", ""))
    return int(m.group()) if m else None


def parse_date_iso(s):
    s = norm(s)
    if not s:
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    m = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4})", s)
    if m:
        return parse_date_iso(m.group(1))
    return None


def short_age(age_raw):
    if not age_raw:
        return None
    yrs = re.search(r"(\d+)\s*year", age_raw, re.I)
    mos = re.search(r"(\d+)\s*month", age_raw, re.I)
    wks = re.search(r"(\d+)\s*week", age_raw, re.I)
    parts = []
    if yrs:
        parts.append(f"{yrs.group(1)}y")
    if mos:
        parts.append(f"{mos.group(1)}m")
    if wks and not parts:
        parts.append(f"{wks.group(1)}w")
    return " ".join(parts) or None


def split_demo(rest):
    segs = [s.strip() for s in rest.split(",") if s.strip()]
    if not segs:
        return None, None, None
    age_raw = segs[0]
    color = segs[1] if len(segs) > 1 else None
    breed_seg = segs[-1] if len(segs) > 2 else (segs[1] if len(segs) > 1 else None)
    if len(segs) > 3:
        color = ", ".join(segs[1:-1])
    if color:
        cm = re.match(r"^([A-Z])\s+(.+)$", color)
        if cm:
            color = cm.group(2)
    breed = breed_seg
    if breed_seg:
        parts = breed_seg.split()
        if parts and parts[-1].upper() in SPECIES:
            breed = " ".join(parts[:-1]) or None
    return age_raw, color, breed


def parse_stats(hdr_line, val_line):
    """Map an ACS stats header to its value line by column NAME.

    Returns a dict keyed by lowercased column name, or None when the line is
    not a stats header (so ordinary prose such as "Kennel Presentation:" is
    ignored).

    Values are filled from the RIGHT because every column except Kennel is a
    single token and Kennel is always leftmost — which means a kennel
    containing a space, like "RESCUE OFC", still lands intact instead of
    shunting every other column along by one.
    """
    cols = [c.lower() for c in COLS_RE.findall(hdr_line or "")]
    if "days at shelter" not in cols:
        return None
    toks = (val_line or "").split()
    out = {}
    for col in reversed(cols):
        if col == "kennel":
            continue
        if not toks:
            break
        out[col] = toks.pop()
    if "kennel" in cols and toks:
        out["kennel"] = " ".join(toks)
    return out


def classify(kennel, euth_on, euth_today, block_text):
    """Return (status_key, public_status).

    The right-side banner text is the most reliable signal and is checked before
    the kennel, because ACS frequently leaves an animal in an Office/B6/SPT
    kennel even after a hold is placed or when it is not actually being
    euthanized. In particular an OFFICE kennel is only a LOCATION — a dog there
    is Critical only if its banner says so ("euthanized today"); a conditional
    "could be euthanized after {date}" or no euthanasia wording makes it At risk
    (the OFFICE kennel still shows on the card). B6/SPT kennels are ACS's genuine
    euthanasia staging, so they stay 'b6spt' (SOS · save now). Only a real
    euthanasia (already done, or the EUTHANASIA kennel) outranks a hold.
    """
    k = (kennel or "").upper()
    bt = (block_text or "").upper()
    is_office = "OFFICE" in k
    is_b6spt = k.startswith("B6") or "SPT" in k
    if "HAS BEEN EUTHANIZED" in bt or "WAS EUTHANIZED" in bt:
        key = "euthanized"
    elif k == "EUTHANASIA":
        key = "euthanasia"
    elif "PLACEMENT HAS BEEN SECURED" in bt:
        key = "secured"
    elif "ADOPTION HOLD" in bt or "ADOPTION IN PROGRESS" in bt:
        key = "adopthold"
    elif "RESCUE HOLD" in bt:
        key = "adoption"
    elif "FOSTER HOLD" in bt:
        key = "foster"
    elif "FAMILY IS COMING" in bt:
        key = "watch"
    elif is_b6spt:
        key = "b6spt"
    elif is_office:
        if euth_today or euth_on:
            # An office dog marked for euthanasia today is the same urgency as
            # any "save today" dog -> immediate (kennel still shows OFFICE on the
            # card). 'office' stays only for office dogs with no euthanasia date.
            key = "immediate"
        else:
            # An office-kennel dog with no euthanasia date shows as At risk
            # (its OFFICE kennel still appears on the card).
            key = "atrisk"
    elif "OUTSIDE" in k:
        key = "outside_crit"
    elif euth_today or euth_on:
        key = "immediate"
    else:
        key = "atrisk"
    return key, PUBLIC[key]


def fetch_pdf(url):
    log(f"Fetching PDF: {url}")
    r = requests.get(url, timeout=60, headers=UA)
    r.raise_for_status()
    log(f"  {len(r.content)} bytes, content-type={r.headers.get('content-type')}")
    return r.content


def extract(pdf_bytes):
    texts = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        page_count = len(pdf.pages)
        for page in pdf.pages:
            texts.append(page.extract_text() or "")
    return "\n".join(texts), page_count


def parse_rows(raw_text):
    lines = raw_text.split("\n")
    n = len(lines)
    now_ct = datetime.now(CENTRAL)
    today = now_ct.date()
    today_iso = today.isoformat()
    today_mdy = today.strftime("%m/%d/%Y")
    demo_idx = [i for i, l in enumerate(lines) if DEMO_RE.match(l.strip())]
    out = {}
    for pos, i in enumerate(demo_idx):
        m = DEMO_RE.match(lines[i].strip())
        sex = m.group(1)
        age_raw, color, breed = split_demo(m.group(2))

        aid = due_out = kennel = euth_on = None
        for j in range(i - 1, max(-1, i - 7), -1):
            lj = lines[j].strip()
            vm = VAL_RE.match(lj)
            if vm and aid is None:
                aid = vm.group(1)
                due_out = parse_date_iso(vm.group(2))
                kennel = vm.group(3)
            em = EUTH_ON_RE.search(lines[j])
            if em and euth_on is None:
                euth_on = em.group(1)
            if aid is None:
                idm = ID_RE.search(lj)
                if idm:
                    aid = idm.group(1)
        if not aid:
            continue

        # Stats block. Read by column name so the Sept 2026 reshuffle (Kennel
        # moving in, At Risk Since dropping out, Heartworm Test appearing)
        # doesn't silently blank these out again. kennel may already have been
        # set from the old-style ID line; the stats block supplies it otherwise.
        weight = days = risk = heartworm = None
        stats_at = None
        for j in range(i + 1, min(n, i + 8)):
            st = parse_stats(lines[j].strip(), lines[j + 1] if j + 1 < n else "")
            if st:
                stats_at = j
                kennel = kennel or st.get("kennel")
                weight = to_int(st.get("weight"))
                days = to_int(st.get("days at shelter"))
                risk = parse_date_iso(st.get("at risk since"))
                heartworm = st.get("heartworm test")
                break

        # The name is printed under the photo, which pdfplumber puts on the line
        # right after the stats values ("Kennel Weight Days At Shelter" /
        # "CR135 8.40 104" / "BLUE"). Reading it from there works whether the
        # animal has Evaluation Notes, only Vet Exam Notes, or no notes at all;
        # the old "line before Evaluation Notes" rule left those animals unnamed.
        name = None
        if stats_at is not None and stats_at + 2 < n:
            cand = lines[stats_at + 2].strip()
            if looks_like_name(cand):
                name = cand

        story = None
        for k in range(i + 1, min(n, i + 16)):
            s = lines[k].strip()
            # Never read into the next animal's block: an animal with no notes
            # used to pick up the NEXT animal's name and notes (Spooky showed
            # as "JR" with JR's evaluation, Dutch as "Macy").
            if BARE_ID_RE.match(s) or DEMO_RE.match(s):
                break
            if NOTES_HDR_RE.match(s):
                if name is None:
                    cand = lines[k - 1].strip()
                    if looks_like_name(cand):
                        name = cand
                # Evaluation notes keep their old shape (header dropped). Any
                # other section that comes first, e.g. "Vet Exam Notes:", keeps
                # its header so the card knows these are medical notes.
                first = k + 1 if s.lower().startswith("evaluation notes") else k
                story = collect_story(lines, first, n)
                break

        b_start = max(0, i - 6)
        b_end = (demo_idx[pos + 1] - 6) if pos + 1 < len(demo_idx) else n
        b_end = max(b_end, i + 1)
        block_text = "\n".join(lines[b_start:b_end])
        euth_today = bool(EUTH_TODAY_RE.search(block_text))
        # Current ACS wording: "...adopter by {date} or I may be euthanized."
        # It wraps across lines, so it is only findable in the whole block, not
        # in the line-by-line scan above. Treated the same as the older
        # "euthanized on {date}" — it is the shelter's own published deadline.
        if not euth_on:
            _by = EUTH_BY_RE.search(block_text)
            if _by:
                euth_on = _by.group(1)
        euth_on_iso = parse_date_iso(euth_on)
        # Capacity "could be euthanized after {date}" stays At risk (NOT a firm
        # euthanasia day). Surface the date on the card labeled "Euth after {date}".
        _after = EUTH_AFTER_RE.search(block_text)
        euth_after = _after.group(1) if _after else None
        status_key, public_status = classify(kennel, euth_on, euth_today, block_text)

        # Verbatim ACS euthanasia banner clause -> status_text. Drives the
        # In Memoriam vs No longer listed decision when the dog drops off.
        _et = EUTH_TEXT_RE.search(block_text)
        status_text = None
        if _et:
            status_text = (norm(_et.group(0)) or "")[:300] or None

        # ---- Euthanasia-date status (per Rachna's rule) ----
        # Only a FIRM UPCOMING euthanasia reads "Euthanasia date set":
        #   * "euthanized on {future date}"  -> scheduled (that date)
        #   * "euthanized today"             -> Critical while ACS is open; after
        #     the daily cutoff (5:30pm Mon-Fri / 12:30pm Sat / closed Sun, Central)
        #     it rolls to the next operating day -> scheduled (date set).
        # Softer/stale threats stay "At risk": "euthanized after {date}", an
        # "on {date}" that already passed, or no firm date (Due Out earlier/today).
        _rolled_mdy = None
        if status_key == "immediate":
            if not euth_today and euth_on_iso and euth_on_iso > today_iso:
                status_key = "scheduled"
                public_status = "Euthanasia date set · high risk"
            elif not euth_today and euth_on_iso and euth_on_iso < today_iso:
                status_key = "atrisk"
                public_status = "At risk"
            else:
                _wd = now_ct.weekday()  # Mon=0 .. Sun=6
                if _wd == 6:
                    _past_cutoff = True
                else:
                    _cut = (12, 30) if _wd == 5 else (17, 30)
                    _past_cutoff = (now_ct.hour, now_ct.minute) >= _cut
                if _past_cutoff:
                    status_key = "scheduled"
                    public_status = "Euthanasia date set · high risk"
                    _nd = date.fromordinal(today.toordinal() + 1)
                    if _nd.weekday() == 6:
                        _nd = date.fromordinal(_nd.toordinal() + 1)
                    _rolled_mdy = _nd.strftime("%m/%d/%Y")
                else:
                    public_status = "Critical · save today"

        # A future ACS "Due Out" date is itself a firm upcoming euthanasia date,
        # so an otherwise At-risk dog with a future Due Out reads "date set".
        if status_key == "atrisk" and due_out:
            _do = parse_date_iso(due_out)
            if _do and _do > today_iso:
                status_key = "scheduled"
                public_status = "Euthanasia date set · high risk"

        # Critical/scheduled animals carry a deadline for the countdown.
        # Effective euthanasia date for the countdown: the SOONEST firm upcoming
        # operating day. A passed banner ("euthanized after 07/22") paired with an
        # ACS Due Out Date of 07/23 shows 07/23; a "today" past the cutoff shows
        # the rolled next-operating-day. Falls back to the banner/today date.
        _cands = []
        for _dv in (euth_on, euth_after, due_out, _rolled_mdy):
            _iso = parse_date_iso(_dv)
            if _iso:
                _cands.append((_iso, _dv))
        _future = [c for c in _cands if c[0] >= today_iso]
        if _future:
            euth_date = min(_future, key=lambda c: c[0])[1]
        elif euth_today or status_key in CRITICAL_KEYS:
            euth_date = _rolled_mdy or today_mdy
        elif _cands:
            euth_date = max(_cands, key=lambda c: c[0])[1]
        else:
            euth_date = None

        out[aid] = {
            "id": aid,
            "list_date": today_iso,
            "status": public_status,
            "status_key": status_key,
            "public_status": public_status,
            "name": name.upper() if name else None,
            "breed": breed.upper() if breed else None,
            "color": color.upper() if color else None,
            "age": short_age(age_raw),
            "age_raw": age_raw,
            "sex": sex,
            "weight": weight,
            "kennel": kennel,
            "days": days,
            "risk_since": risk,
            "euth_date": euth_date,
            "due_out": due_out,
            "heartworm": heartworm,
            "story": story,
            "status_text": status_text,
            "pet_search_url": f"https://webapp1.sanantonio.gov/PetSearch/Default.aspx?id={aid}",
            "list_url": PDF_URL,
        }
    return list(out.values())


def looks_like_name(s):
    """An ACS name line: short, letters first, not an ID, date or section header."""
    if not s or len(s) > 40 or ID_RE.search(s) or NOTES_HDR_RE.match(s):
        return False
    return bool(NAME_RE.match(s))


def collect_story(lines, start, n):
    buf = []
    for k in range(start, min(n, start + 120)):
        s = lines[k].strip()
        # A line that is only an animal ID starts the next animal's block.
        if BARE_ID_RE.match(s):
            break
        if VAL_RE.match(s) or DEMO_RE.match(s) or s.endswith("pet will be") or s.endswith("animal will be"):
            break
        if s:
            buf.append(s)
    text = " ".join(buf).strip()
    return text[:4000] or None


def existing_thumb_ids():
    """IDs that already have a stored photo, so we don't refetch them."""
    try:
        r = requests.get(
            f"{REST}/acs_animals?select=id,thumb", headers=HEADERS, timeout=60
        )
        if r.status_code >= 300:
            log(f"thumb prefetch {r.status_code}: {r.text[:200]}")
            return set()
        return {row["id"] for row in r.json() if row.get("thumb")}
    except Exception as e:
        log(f"thumb prefetch failed: {e}")
        return set()


def enrich_photo(pet_search_url):
    """Return (thumb, photos[]) from an animal's ACS PetSearch page."""
    try:
        r = requests.get(pet_search_url, timeout=15, headers=UA)
        if r.status_code >= 300:
            return None, []
        html = r.text
        m = OG_RE.search(html) or OG_RE2.search(html)
        thumb = m.group(1).strip() if m else None
        photos = []
        candidates = ([thumb] if thumb else []) + PETCONNECT_RE.findall(html) + GALLERY_RE.findall(html)
        for u in candidates:
            u = (u or "").strip()
            if u and u not in photos:
                photos.append(u)
        return thumb, photos[:6]
    except Exception as e:
        log(f"photo enrich failed ({pet_search_url}): {e}")
        return None, []


def _page_text(html):
    """ACS PetSearch HTML -> plain lines (tags out, blanks dropped)."""
    t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    t = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr|td|span|label)>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = t.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#39;", "'").replace("&rsquo;", "'")
    return [re.sub(r"\s+", " ", x).strip() for x in t.split("\n") if x.strip()]


def parse_page_details(html):
    """(about_me, adoption_includes[]) from an ACS PetSearch page, ACS's own words."""
    lines = _page_text(html)
    about, includes = None, []
    try:
        i = next(k for k, x in enumerate(lines) if x.lower() == "about me")
        about = lines[i + 1] if i + 1 < len(lines) else None
        if about and about.lower().startswith("approx"):
            about = None
    except StopIteration:
        pass
    try:
        i = next(k for k, x in enumerate(lines) if x.lower().startswith("my adoption includes"))
        for x in lines[i + 1:i + 12]:
            if x.lower().startswith("adopt") or x.lower().startswith("visit me"):
                break
            includes.append(x)
    except StopIteration:
        pass
    return (about[:400] if about else None), includes[:10]


DETAILS_PER_RUN = int(os.environ.get("ACS_DETAILS_PER_RUN", "12"))


def enrich_details():
    """Fill About Me + "My adoption includes" for listed animals that don't have
    them yet, a few per run, straight from each animal's ACS PetSearch page."""
    try:
        r = requests.get(
            f"{REST}/acs_animals",
            headers=HEADERS,
            params={"select": "id,pet_search_url", "about_me": "is.null", "left_at": "is.null",
                    "order": "last_listed_at.desc.nullslast", "limit": str(DETAILS_PER_RUN)},
            timeout=30,
        )
        todo = r.json() if r.status_code < 300 else []
    except Exception as e:
        log(f"details prefetch failed: {e}")
        return 0
    done = 0
    for row in todo:
        url = row.get("pet_search_url") or f"https://webapp1.sanantonio.gov/PetSearch/Default.aspx?id={row['id']}"
        try:
            page = requests.get(url, timeout=15, headers=UA)
            if page.status_code >= 300:
                continue
            about, includes = parse_page_details(page.text)
            if not about and not includes:
                continue
            requests.patch(
                f"{REST}/acs_animals",
                headers={**HEADERS, "Prefer": "return=minimal"},
                params={"id": f"eq.{row['id']}"},
                data=json.dumps({"about_me": about or "", "adoption_includes": includes or None}),
                timeout=20,
            )
            done += 1
        except Exception as e:
            log(f"details enrich failed ({row.get('id')}): {e}")
    return done


def enrich_new_photos(rows):
    if not ENRICH_PHOTOS:
        return 0
    have = existing_thumb_ids()
    fetched = 0
    for row in rows:
        if fetched >= MAX_PHOTO_FETCHES:
            break
        if row["id"] in have:
            continue
        thumb, photos = enrich_photo(row["pet_search_url"])
        if thumb:
            row["thumb"] = thumb
            row["photos"] = photos
            fetched += 1
    return fetched


def apply_pull(rows):
    url = f"{REST}/rpc/acs_apply_pull"
    r = requests.post(
        url,
        headers={**HEADERS, "Prefer": "return=representation"},
        data=json.dumps({"p_rows": rows, "p_list_url": PDF_URL}),
        timeout=120,
    )
    if r.status_code >= 300:
        log(f"RPC ERROR {r.status_code}: {r.text[:500]}")
        r.raise_for_status()
    return r.text[:300]


def write_debug(pdf_url, page_count, parsed_rows, raw_text, notes):
    if not WRITE_DEBUG:
        return
    payload = [{
        "pdf_url": pdf_url,
        "page_count": page_count,
        "parsed_rows": parsed_rows,
        "raw_text": raw_text[:60000],
        "notes": notes,
    }]
    try:
        r = requests.post(
            f"{REST}/acs_pull_debug",
            headers={**HEADERS, "Prefer": "return=minimal"},
            data=json.dumps(payload),
            timeout=60,
        )
        if r.status_code >= 300:
            log(f"DEBUG WRITE ERROR {r.status_code}: {r.text[:300]}")
        else:
            log("Debug row written to acs_pull_debug")
    except Exception as e:
        log(f"DEBUG WRITE EXCEPTION: {e}")


# Where an off-list animal is, read from the "I'm located at" line on its ACS
# PetSearch page. Each state is ACS's own words, nothing inferred:
#   "Foster Care" + "Foster Family Pending" -> foster_family_pending
#   "Foster Care"                           -> foster_care
#   "ACS Campus ..."                        -> at_acs
#   "Animal ID not found"                   -> following_up (page removed;
#                                              ACS does not publish why)
# Anything else stays where it is and is logged, so a new ACS wording is seen
# rather than guessed at.
LISTING_STATES = {
    "foster_care": "ACS Foster Hold",
    "foster_family_pending": "Foster Pending",
    "at_acs": "Still at ACS · off the at-risk list",
    "following_up": "Following up with ACS",
}
RESOLVABLE_KEYS = ("unknown", "following_up") + tuple(
    k for k in LISTING_STATES if k != "following_up"
)


def _page_text(html):
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = t.replace("&nbsp;", " ").replace("&#39;", "'").replace("&rsquo;", "'")
    return re.sub(r"\s+", " ", t).strip()


def listing_state(html):
    """(status_key or None, location text) from an ACS PetSearch page."""
    if "Animal ID not found" in html:
        return "following_up", ""
    text = _page_text(html)
    m = re.search(
        r"I.m located at\s+(.+?)\s+(?:What Makes Me Special|My Story|My adoption includes|Adopt!|$)",
        text,
    )
    loc = (m.group(1).strip() if m else "")[:120]
    if re.match(r"Foster Care", loc, re.I):
        if re.search(r"Foster Family Pending", text, re.I):
            return "foster_family_pending", "Foster Care"
        return "foster_care", "Foster Care"
    if re.match(r"ACS Campus", loc, re.I):
        # "ACS CampusBuilding 3, Kennel 3016" -> "ACS Campus, Building 3, Kennel 3016"
        return "at_acs", re.sub(r"^ACS Campus\s*", "ACS Campus, ", loc).rstrip(", ")
    return None, loc


def resolve_unknowns():
    """Follow-up on any animal that dropped off the list without a written outcome.
    Re-check its ACS PetSearch page and file it under what ACS's own page says
    (see LISTING_STATES). Runs every pull, so an animal that leaves the list is
    sorted within 15 minutes, and an animal already sorted is re-checked in case
    it moved (foster -> page removed, campus -> foster, and so on).

    Only writes when something changed, so followers are alerted once per real
    change, not every 15 minutes. Animals ACS lists again are handled by the
    main pull, which re-files them from the capacity list.
    """
    from datetime import datetime as _dt, timezone as _tz
    try:
        r = requests.get(
            f"{REST}/acs_animals?shelter_id=eq.acs_san_antonio"
            f"&status_key=in.({','.join(RESOLVABLE_KEYS)})"
            "&select=id,pet_search_url,status_key,custody_location",
            headers=HEADERS, timeout=60,
        )
        if r.status_code >= 300:
            log(f"resolve_unknowns list {r.status_code}: {r.text[:200]}")
            return {}
        rows = r.json()
    except Exception as e:
        log(f"resolve_unknowns list failed: {e}")
        return {}
    now_iso = _dt.now(_tz.utc).isoformat()
    counts = {k: 0 for k in LISTING_STATES}
    counts.update({"unchanged": 0, "unrecognized": 0})
    for row in rows:
        aid = row.get("id")
        if not aid:
            continue
        url = row.get("pet_search_url") or f"https://webapp1.sanantonio.gov/PetSearch/Default.aspx?id={aid}"
        try:
            pr = requests.get(url, timeout=15, headers=UA)
            html = pr.text if pr.status_code < 300 else ""
        except Exception as e:
            log(f"resolve_unknowns fetch {aid} failed: {e}")
            continue
        if not html:
            continue
        key, loc = listing_state(html)
        if key is None:
            counts["unrecognized"] += 1
            log(f"resolve_unknowns {aid}: unrecognized location {loc!r} - left as {row.get('status_key')}")
            continue
        if key == row.get("status_key") and (loc or None) == (row.get("custody_location") or None):
            counts["unchanged"] += 1
            continue
        label = LISTING_STATES[key]
        patch = {"status_key": key, "public_status": label, "status": label,
                 "custody_location": loc or None, "updated_at": now_iso}
        counts[key] += 1
        try:
            up = requests.patch(
                f"{REST}/acs_animals?id=eq.{aid}",
                headers={**HEADERS, "Prefer": "return=minimal"},
                data=json.dumps(patch), timeout=30,
            )
            if up.status_code >= 300:
                log(f"resolve_unknowns patch {aid} {up.status_code}: {up.text[:150]}")
        except Exception as e:
            log(f"resolve_unknowns patch {aid} failed: {e}")
    return counts


def main():
    started = datetime.now(timezone.utc).isoformat()
    log(f"Supabase target: {SUPABASE_URL} (live acs_animals via acs_apply_pull)")
    log(f"ACS day (Central): {datetime.now(CENTRAL).date().isoformat()}")
    pdf_bytes = fetch_pdf(PDF_URL)
    raw_text, page_count = extract(pdf_bytes)
    log(f"Extracted {page_count} pages, {len(raw_text)} chars of text")
    rows = parse_rows(raw_text)
    log(f"Parsed {len(rows)} animal rows")
    counts = {}
    for r in rows:
        counts[r["status_key"]] = counts.get(r["status_key"], 0) + 1
    log(f"Status breakdown: {counts}")
    # Field-capture heartbeat. ACS changed the PDF layout in Sept 2026 and the
    # parser kept returning rows with every one of these blank for five weeks
    # while the job stayed green. Log the fill rates so a repeat shows up in the
    # run output instead of being noticed months later.
    if rows:
        _fill = {
            f: sum(1 for r in rows if r.get(f) not in (None, ""))
            for f in ("kennel", "due_out", "days", "weight", "euth_date", "heartworm")
        }
        log(f"Field capture ({len(rows)} rows): {_fill}")
    write_debug(PDF_URL, page_count, len(rows), raw_text, f"run={started}")
    if not rows:
        log("WARNING: 0 rows parsed. Check acs_pull_debug for raw layout.")
        sys.exit(0)
    enriched = enrich_new_photos(rows)
    log(f"Enriched photos for {enriched} new animals")
    res = apply_pull(rows)
    log(f"acs_apply_pull result: {res}")
    # About Me + "My adoption includes" from each animal's ACS page (non-fatal).
    try:
        log(f"Details (About Me / adoption includes) filled for {enrich_details()} animals")
    except Exception as e:
        log(f"details skipped (non-fatal): {e}")

    # Follow up on anything that dropped off without a written outcome: re-check
    # the ACS page and file it by what ACS says (see LISTING_STATES).
    try:
        rc = resolve_unknowns()
        log(f"resolve_unknowns: {rc}")
    except Exception as e:
        log(f"resolve_unknowns skipped (non-fatal): {e}")

    # Per-dog ACS PDF crops — isolated so any failure here never affects the
    # data pull above (which has already been written).
    try:
        import make_crops
        make_crops.main()
    except Exception as e:
        log(f"per-dog PDF crops skipped (non-fatal): {e}")


if __name__ == "__main__":
    main()
