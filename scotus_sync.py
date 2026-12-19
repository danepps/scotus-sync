"""
SCOTUS opinion sync: CourtListener -> Dropbox.

Finds SCOTUS opinions CourtListener has added since the last run, downloads
each new cluster's combined PDF, renames it per convention, and uploads it to
Dropbox (and optionally the reMarkable).

Routes to /Merits, /Orders, or /Review based on procedural posture.

State is tracked in state.json (last_seen_opinion_created), committed back to
the repo by the GitHub Actions workflow.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import dropbox
import requests
from dropbox.exceptions import ApiError, AuthError
from dropbox.files import WriteMode

# ---- Config ---------------------------------------------------------------

CL_BASE = "https://www.courtlistener.com/api/rest/v4"
SCOTUS_COURT_ID = "scotus"
STATE_FILE = Path("state.json")
USER_AGENT = "scotus-sync (personal podcast prep tool)"

# Prefix prepended to the Merits/Orders/Review split. Empty means files land
# directly in the Dropbox root the app can see. With an App-folder-scoped app
# that root is /Apps/<app-name>/, so opinions land at e.g.
# /Apps/SCOTUS Syncer/Merits/<file>.pdf. Set this to a path only if you want an
# extra nesting layer inside that root.
DEST_ROOT = ""

# Only clusters filed within this many days are synced. CourtListener
# periodically re-saves old SCOTUS clusters in bulk, which bumps their
# date_modified; without this window every such re-save re-walks thousands of
# clusters and re-uploads old opinions. The cost: a correction to an opinion
# filed longer ago than this is no longer picked up.
FILED_WITHIN_DAYS = 90

FILENAME_CAP = 80  # total filename including [date AUTHOR].pdf

# Stop cleanly after this many minutes (0 = no limit). State is checkpointed
# after every item, so a big backlog drains over several short runs instead
# of one run that eats hours of Actions time. The workflow sets this via env.
RUN_BUDGET_MINUTES = float(os.environ.get("RUN_BUDGET_MINUTES") or 0)

# CourtListener `type` values for opinions we care about (lead writings).
# Concurrences/dissents are part of the same cluster and ride along in the
# combined PDF, so we don't need to enumerate them.
LEAD_OPINION_TYPES = {
    "010combined",
    "015unamimous",  # CL's spelling, not ours
    "020lead",
    "025plurality",
    "080onthemerits",
}
# Fields of an opinion record that this script actually reads.
SUB_OPINION_FIELDS = "id,type,download_url,author,author_str,joined_by_str"
PER_CURIAM_TYPE = "090onthemerits"  # in practice CL uses 010combined + author=null

# Justice abbreviations (Dan's preferred scheme).
# Keys are CourtListener `author_str` last-name patterns; values are the abbreviation.
JUSTICE_ABBREV = {
    "Roberts": "CJR",
    "Thomas": "CT",
    "Alito": "SAA",
    "Sotomayor": "SS",
    "Kagan": "EK",
    "Gorsuch": "NMG",
    "Kavanaugh": "BK",
    "Barrett": "ACB",
    "Jackson": "KBJ",
}

# Bluebook-style abbreviations for case-name shortening.
# Applied in order; longer phrases first so they win over shorter substrings.
NAME_ABBREVIATIONS = [
    ("President and Fellows of ", ""),
    ("Trustees of ", ""),
    ("Board of Trustees of ", ""),
    ("Commissioner of Internal Revenue", "Comm'r"),
    ("Department of ", "Dept. of "),
    ("United States", "US"),
    ("Commissioner", "Comm'r"),
    ("Secretary", "Sec'y"),
    ("Administrator", "Adm'r"),
    ("Corporation", "Corp."),
]

CORPORATE_SUFFIXES = re.compile(
    r",?\s+(Incorporated|Corporation|Company|Limited|"
    r"Inc\.?|Corp\.?|LLC|L\.L\.C\.|Ltd\.?|Co\.?|L\.P\.|N\.A\.|"
    r"PLLC|P\.C\.|LLP|L\.L\.P\.)\b\.?",
    re.IGNORECASE,
)

# ---- State ----------------------------------------------------------------


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")


# ---- CourtListener --------------------------------------------------------


class _CourtListenerAuth(requests.auth.AuthBase):
    """Attach the CL token only to HTTPS requests for the CL API host.

    The same session also fetches URLs taken from API responses (opinion PDFs
    on supremecourt.gov, storage.courtlistener.com, pagination links), so a
    session-wide Authorization header would hand the token to those hosts.
    """

    def __init__(self, token):
        self.token = token

    def __call__(self, r):
        u = urllib.parse.urlsplit(r.url)
        if u.scheme == "https" and u.hostname == "www.courtlistener.com":
            r.headers["Authorization"] = f"Token {self.token}"
        return r


def cl_session(token):
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    s.auth = _CourtListenerAuth(token)
    # Retry on transient failures: connection errors, read timeouts, 5xx,
    # and 429 rate-limit responses. backoff_factor=2 means waits of
    # 2s, 4s, 8s between retries.
    retry = requests.adapters.Retry(
        total=5,
        connect=5,
        read=5,
        status=5,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = requests.adapters.HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


# Fields of a cluster record that this script reads (the full record carries
# syllabus, headmatter and other text we never use).
CLUSTER_FIELDS = (
    "id,case_name,case_name_short,date_filed,docket,sub_opinions,"
    "nature_of_suit,precedential_status,filepath_pdf_harvard"
)
# Fields of an opinion record needed to decide whether its cluster is worth
# fetching at all.
OPINION_SCAN_FIELDS = "id,cluster_id,download_url,date_created"


def fetch_new_clusters(session, last_seen_created):
    """
    Yield (cluster_or_None, opinion_date_created) for every SCOTUS opinion
    created since last_seen_created, oldest first.

    Why opinions and not clusters: most SCOTUS clusters CourtListener holds
    are orders-list stubs with no PDF. Walking clusters meant one extra
    request per cluster just to learn that, and a CourtListener bulk re-save
    (which bumps date_modified) sent the sync through hundreds of them for
    hours. Listing opinions returns 20 per request with download_url inline,
    so a cluster is fetched only when one of its opinions has a PDF. And we
    key on date_created, which a re-save does not change.

    The cluster is None when the opinion has no PDF or its cluster was
    already handled earlier in this run (a cluster's lead opinion, dissents
    and concurrences are separate opinion records). Yielding those anyway lets
    the caller advance and checkpoint its cursor.

    v4 supports deep (cursor) pagination only when ordered by exactly one of
    id, date_modified, or date_created. Do NOT add a tie-breaker such as
    "date_created,id": a compound ordering silently falls back to page-number
    pagination, which 404s past page 100, so a large backlog could never be
    drained.
    """
    url = f"{CL_BASE}/opinions/"
    params = {
        "cluster__docket__court": SCOTUS_COURT_ID,
        "order_by": "date_created",
        "fields": OPINION_SCAN_FIELDS,
    }
    if last_seen_created:
        params["date_created__gt"] = last_seen_created
    if FILED_WITHIN_DAYS:
        cutoff = datetime.now(timezone.utc).date() - timedelta(days=FILED_WITHIN_DAYS)
        params["cluster__date_filed__gte"] = cutoff.isoformat()
    seen = set()
    while url:
        r = session.get(url, params=params if "?" not in url else None, timeout=120)
        r.raise_for_status()
        data = r.json()
        for op in data["results"]:
            created = op.get("date_created")
            cid = op.get("cluster_id")
            if not op.get("download_url") or cid is None or cid in seen:
                yield None, created
                continue
            seen.add(cid)
            try:
                cluster = _fetch_cluster(session, cid)
            except requests.RequestException as e:
                # The session already retried. Skip it rather than die here
                # and retry the same opinion forever on every later run.
                print(f"  failed to fetch cluster {cid}: {e}", file=sys.stderr)
                cluster = None
            yield cluster, created
        url = data.get("next")
        params = None  # `next` URL already has all params baked in


def _fetch_cluster(session, cluster_id):
    """Fetch one cluster with its sub_opinions and docket expanded inline."""
    r = session.get(
        f"{CL_BASE}/clusters/{cluster_id}/",
        params={"fields": CLUSTER_FIELDS},
        timeout=60,
    )
    r.raise_for_status()
    cluster = r.json()
    cluster["sub_opinions"] = _expand_sub_opinions(
        session, cluster.get("sub_opinions", [])
    )
    docket = _fetch_docket(session, cluster.get("docket"))
    # Guard: if CourtListener ever stopped honoring the cluster__docket__court
    # filter it would silently return every court's opinions. Fail loudly
    # instead of uploading them.
    court = str(docket.get("court_id") or docket.get("court") or "")
    if docket and SCOTUS_COURT_ID not in court:
        raise RuntimeError(
            f"cluster {cluster_id} is not a SCOTUS cluster (court={court!r}); "
            "the opinions court filter may have stopped working"
        )
    cluster["_docket"] = docket
    return cluster


def _expand_sub_opinions(session, sub_opinion_urls):
    """Fetch each sub_opinion URL and return the list of full opinion objects."""
    expanded = []
    for url in sub_opinion_urls:
        if isinstance(url, dict):
            expanded.append(url)
            continue
        if not isinstance(url, str) or not url.startswith("http"):
            continue
        try:
            # Only the fields we read; the full record carries the opinion
            # text in several formats and is slow to serve.
            r = session.get(url, params={"fields": SUB_OPINION_FIELDS}, timeout=60)
            r.raise_for_status()
            expanded.append(r.json())
        except requests.RequestException as e:
            print(f"  warning: failed to fetch sub_opinion {url}: {e}", file=sys.stderr)
            continue
    return expanded


def _fetch_docket(session, docket_url):
    """Fetch the docket object for a cluster, returning {} on failure."""
    if not isinstance(docket_url, str) or not docket_url.startswith("http"):
        return {}
    try:
        r = session.get(docket_url, timeout=60)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as e:
        print(f"  warning: failed to fetch docket {docket_url}: {e}", file=sys.stderr)
        return {}


# ---- Routing --------------------------------------------------------------


def classify(cluster):
    """
    Return one of: 'merits', 'orders', 'review', 'skip'.

    Procedural-posture-based routing (Option A):
    - 'merits' = case had oral argument before the Court.
    - 'orders' = no oral argument; came off the orders list (statements re:
      denial, shadow docket per curiams, in-chambers opinions).
    - 'review' = no docket data, can't tell.
    - 'skip' = no downloadable PDF anywhere.

    Oral-argument detection: SCOTUS dockets that were argued have either
    a non-null `date_argued` or non-empty `audio_files`/`audio` linkage.
    Orders-list clusters have neither.
    """
    # No PDF anywhere -- skip bare orders.
    if not _has_any_pdf(cluster):
        return "skip"

    docket = cluster.get("_docket") or {}

    # In-chambers opinions explicitly tagged.
    nature = (cluster.get("nature_of_suit") or "").lower()
    if "in-chambers" in nature or "in chambers" in nature:
        return "orders"

    # If we couldn't fetch the docket at all, route to review.
    if not docket:
        return "review"

    # Argued cases have date_argued populated.
    if docket.get("date_argued"):
        return "merits"

    # No oral argument -> orders list.
    return "orders"


def _has_any_pdf(cluster):
    """True if any PDF source URL is available on the cluster or its sub-opinions."""
    if cluster.get("filepath_pdf_harvard") or cluster.get("source_url_pdf"):
        return True
    for sub in cluster.get("sub_opinions", []):
        if isinstance(sub, dict) and sub.get("download_url"):
            return True
    return False


# ---- Filename construction ------------------------------------------------


def build_filename(cluster, session=None, author_cache=None):
    case_name = cluster.get("case_name") or cluster.get("case_name_short") or "Unknown"
    date_filed = cluster.get("date_filed", "")  # YYYY-MM-DD
    author = _lead_author_abbrev(
        cluster,
        debug_label=case_name,
        session=session,
        author_cache=author_cache,
    )

    suffix = f" [{date_filed} {author}].pdf"
    max_name_len = FILENAME_CAP - len(suffix)

    short_name = abbreviate_case_name(case_name, max_name_len)
    return _sanitize(short_name + suffix)


def _lead_author_abbrev(cluster, debug_label="", session=None, author_cache=None):
    """
    Find the lead opinion's author and return its abbreviation.

    Strategy:
    1. Find the most-likely-lead sub_opinion: prefer LEAD_OPINION_TYPES, fall
       back to whichever sub_opinion has the lowest type prefix number.
    2. Try author_str (free text) first.
    3. If that's empty and `author` is a People API URL, fetch it (cached).
    4. Match the resulting name against known justice last names.
    5. Return 'PC' only if no author info exists at all.
    """
    subs = [s for s in cluster.get("sub_opinions", []) if isinstance(s, dict)]
    if not subs:
        return "PC"

    def _type_priority(s):
        t = s.get("type") or "999unknown"
        m = re.match(r"(\d+)", t)
        return int(m.group(1)) if m else 999

    lead_candidates = [s for s in subs if s.get("type") in LEAD_OPINION_TYPES]
    if not lead_candidates:
        lead_candidates = sorted(subs, key=_type_priority)
    lead = lead_candidates[0]

    # First try the free-text fields.
    author_text = ""
    for c in (lead.get("author_str"), lead.get("joined_by_str")):
        if isinstance(c, str) and c.strip():
            author_text = c
            break

    # If those are empty, dereference the structured author URL.
    author_field = lead.get("author")
    if not author_text and isinstance(author_field, str) and author_field.startswith("http"):
        author_text = _fetch_person_name(session, author_field, author_cache) or ""

    # Try to match a justice last name.
    for last_name, abbrev in JUSTICE_ABBREV.items():
        if last_name.lower() in author_text.lower():
            return abbrev

    if not author_text:
        return "PC"

    # Author exists but didn't match any current justice (e.g., retired
    # justice's older opinion, or naming variant we don't handle).
    print(
        f"  [author-debug] {debug_label} type={lead.get('type')!r} "
        f"resolved_author={author_text!r}",
        file=sys.stderr,
    )
    return "PC"


def _fetch_person_name(session, person_url, cache):
    """Fetch a People API record and return a name string. Cached by URL."""
    if session is None:
        return None
    if cache is None:
        cache = {}
    if person_url in cache:
        return cache[person_url]
    try:
        r = session.get(person_url, timeout=30)
        r.raise_for_status()
        data = r.json()
        # The People endpoint returns name_first, name_middle, name_last,
        # name_suffix. We just need name_last for our matching.
        name = (data.get("name_last") or "").strip()
        if not name:
            # Fall back to the full name string CL sometimes uses.
            name = (data.get("name_full") or "").strip()
        cache[person_url] = name
        return name
    except requests.RequestException as e:
        print(f"  warning: failed to fetch person {person_url}: {e}", file=sys.stderr)
        cache[person_url] = ""
        return ""


def abbreviate_case_name(name, max_len):
    """Apply Bluebook-style abbreviations; truncate if still too long."""
    # Drop "v." period normalization first for predictable handling.
    name = name.strip()

    # Strip corporate suffixes throughout.
    name = CORPORATE_SUFFIXES.sub("", name)

    # Apply abbreviation map.
    for full, short in NAME_ABBREVIATIONS:
        name = name.replace(full, short)

    # Collapse whitespace.
    name = re.sub(r"\s+", " ", name).strip()

    if len(name) <= max_len:
        return name

    # Still too long: try keeping just lead party on each side of " v. ".
    if " v. " in name:
        left, right = name.split(" v. ", 1)
        left = left.split(",")[0].strip()
        right = right.split(",")[0].strip()
        candidate = f"{left} v. {right}"
        if len(candidate) <= max_len:
            return candidate
        name = candidate

    # Last resort: truncate with ellipsis.
    if len(name) > max_len:
        return name[: max_len - 1].rstrip() + "…"
    return name


def _sanitize(filename):
    """Strip characters that cause trouble across filesystems."""
    # Dropbox accepts most things, but slashes and a few control chars need to go.
    filename = filename.replace("/", "-").replace("\\", "-")
    filename = re.sub(r"[\x00-\x1f]", "", filename)
    # Replace "v." with "v" only if Dan prefers; he didn't specify, so keep period.
    return filename


# ---- PDF download ---------------------------------------------------------


def download_pdf(session, cluster):
    """
    Pull the combined PDF for a cluster.

    Preference order:
    1. cluster.filepath_pdf_harvard (CL's stored copy, stable URL)
    2. The lead sub_opinion's download_url (original from supremecourt.gov)
    3. Any sub_opinion's download_url as fallback
    """
    candidates = []
    if cluster.get("filepath_pdf_harvard"):
        candidates.append(
            f"https://storage.courtlistener.com/{cluster['filepath_pdf_harvard']}"
        )
    for sub in cluster.get("sub_opinions", []):
        if sub.get("type") in LEAD_OPINION_TYPES and sub.get("download_url"):
            candidates.append(sub["download_url"])
    for sub in cluster.get("sub_opinions", []):
        if sub.get("download_url"):
            candidates.append(sub["download_url"])

    last_err = None
    for url in candidates:
        try:
            r = session.get(url, timeout=60)
            r.raise_for_status()
            if r.headers.get("Content-Type", "").startswith(
                "application/pdf"
            ) or r.content[:4] == b"%PDF":
                return r.content
        except requests.RequestException as e:
            last_err = e
            continue
    raise RuntimeError(
        f"Could not download PDF for cluster {cluster.get('id')}: {last_err}"
    )


# ---- Dropbox --------------------------------------------------------------


def dropbox_client():
    return dropbox.Dropbox(
        oauth2_refresh_token=os.environ["DROPBOX_REFRESH_TOKEN"],
        app_key=os.environ["DROPBOX_APP_KEY"],
        app_secret=os.environ["DROPBOX_APP_SECRET"],
    )


def upload(dbx, content, folder, filename):
    # Build the path from non-empty segments so an empty DEST_ROOT doesn't
    # leave a leading double slash (e.g. "//Merits/...").
    segments = [seg for seg in folder.split("/") if seg] + [filename]
    path = "/" + "/".join(segments)
    try:
        dbx.files_upload(content, path, mode=WriteMode.add, autorename=True)
        print(f"  uploaded -> {path}")
    except ApiError as e:
        print(f"  ERROR uploading {path}: {e}", file=sys.stderr)
        raise


# ---- reMarkable -----------------------------------------------------------

# Merits opinions land at the root of this folder on the tablet; orders-list
# and review items go in subfolders. Uploads run only when the rmapi binary
# is on PATH and configured (the workflow installs it and writes its config
# from the RMAPI_DEVICE_TOKEN secret); otherwise the Dropbox pipeline runs
# alone, so local runs without rmapi behave exactly as before.
REMARKABLE_DEST_ROOT = "Divided Argument/Opinions"
REMARKABLE_SUBFOLDER = {"merits": "", "orders": "Orders", "review": "Review"}


def remarkable_enabled():
    return shutil.which("rmapi") is not None


def remarkable_ensure_folders():
    """Create the destination folder tree; existing folders fail harmlessly."""
    parts = REMARKABLE_DEST_ROOT.split("/")
    paths = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    paths += [
        f"{REMARKABLE_DEST_ROOT}/{sub}"
        for sub in REMARKABLE_SUBFOLDER.values()
        if sub
    ]
    for p in paths:
        subprocess.run(["rmapi", "mkdir", p], capture_output=True, text=True)


def _pdf_content_box(doc, padding=12, dpi=36):
    """
    Document-wide bounding box of visible ink, padded. Each page is
    rendered at low resolution and scanned for non-white pixels — object
    metadata (text/drawing bboxes) lies too often (invisible clip paths
    and white fills extend to the page edges in slip opinions). One shared
    box keeps the zoom level constant across pages. Returns None if no
    content was found.
    """
    import fitz

    # Map near-white (>=250) to 0xff so C-level find/rfind can locate ink.
    table = bytes(0xFF if v >= 250 else 0x00 for v in range(256))
    scale = 72.0 / dpi
    union = None
    for page in doc:
        try:
            pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
        except Exception:
            continue
        data = pix.samples.translate(table)
        x0 = y0 = None
        x1 = y1 = -1
        for row_i in range(pix.height):
            row = data[row_i * pix.stride : row_i * pix.stride + pix.width]
            left = row.find(0)
            if left == -1:
                continue
            right = row.rfind(0)
            if y0 is None:
                y0 = row_i
            y1 = row_i
            x0 = left if x0 is None else min(x0, left)
            x1 = max(x1, right)
        if y0 is None:
            continue
        # Pixel indices -> page points (page origin top-left, like pixmap).
        r = fitz.Rect(x0 * scale, y0 * scale, (x1 + 1) * scale, (y1 + 1) * scale)
        r += fitz.Rect(page.rect.x0, page.rect.y0, page.rect.x0, page.rect.y0)
        union = r if union is None else union | r
    if union is None:
        return None
    union.x0 -= padding
    union.y0 -= padding
    union.x1 += padding
    union.y1 += padding
    return union


def crop_pdf_for_tablet(content):
    """
    Tighten every page's cropbox to the document's content box so the
    tablet opens it margin-free. Display-only: page content is untouched,
    and Dropbox always receives the uncropped original. Returns the
    original bytes on any failure.
    """
    try:
        import fitz
    except ImportError:
        return content
    try:
        doc = fitz.open(stream=content, filetype="pdf")
        box = _pdf_content_box(doc)
        # An implausibly small box means detection failed; don't risk it.
        if box is None or box.width < 200 or box.height < 200:
            return content
        for page in doc:
            if page.rotation:
                continue  # rotated pages: bbox coords wouldn't line up
            try:
                page.set_cropbox(box & page.mediabox)
            except Exception:
                continue
        return doc.tobytes(garbage=3, deflate=True)
    except Exception as e:
        print(f"  warning: crop failed, uploading uncropped: {e}", file=sys.stderr)
        return content


def remarkable_upload(content, bucket, filename):
    """
    Upload a PDF to the tablet via rmapi. Returns True on success.

    A name collision means a prior run already delivered this document
    (date_modified re-serves clusters), so "already exists" counts as
    success rather than an error.
    """
    content = crop_pdf_for_tablet(content)
    sub = REMARKABLE_SUBFOLDER[bucket]
    dest = f"{REMARKABLE_DEST_ROOT}/{sub}" if sub else REMARKABLE_DEST_ROOT
    with tempfile.TemporaryDirectory() as td:
        local = Path(td) / filename
        local.write_bytes(content)
        try:
            r = subprocess.run(
                ["rmapi", "put", str(local), dest],
                capture_output=True,
                text=True,
                timeout=300,
            )
        except subprocess.TimeoutExpired:
            print(f"  ERROR: rmapi put timed out for {filename}", file=sys.stderr)
            return False
    if r.returncode == 0:
        print(f"  uploaded -> reMarkable:{dest}/{filename}")
        return True
    output = (r.stdout or "") + (r.stderr or "")
    if "already exists" in output.lower():
        print(f"  reMarkable: {filename} already on device, skipped")
        return True
    print(
        f"  ERROR uploading to reMarkable {dest}/{filename}: {output.strip()}",
        file=sys.stderr,
    )
    return False


# ---- Main -----------------------------------------------------------------


def main():
    token = os.environ.get("COURTLISTENER_TOKEN")
    if not token:
        print("COURTLISTENER_TOKEN not set", file=sys.stderr)
        sys.exit(1)

    state = load_state()
    # The cursor is the date_created of the last opinion handled. State from
    # before the switch to opinions only has the cluster date_modified cursor;
    # start from that, which is close enough (opinions created before it were
    # already synced when their cluster was).
    last_created = state.get("last_seen_opinion_created") or state.get(
        "last_seen_date_modified"
    )
    print(f"Last seen opinion date_created: {last_created or '(none, full backfill)'}")

    cl = cl_session(token)
    dbx = dropbox_client()

    # Verify Dropbox auth early.
    try:
        dbx.users_get_current_account()
    except AuthError as e:
        print(f"Dropbox auth failed: {e}", file=sys.stderr)
        sys.exit(1)

    rm_on = remarkable_enabled()
    if rm_on:
        remarkable_ensure_folders()
        print(f"reMarkable upload enabled -> {REMARKABLE_DEST_ROOT}")
    else:
        print("reMarkable upload disabled (rmapi not found)")

    new_max_created = last_created
    count = {"merits": 0, "orders": 0, "review": 0, "skip": 0, "error": 0, "rm_error": 0}
    no_pdf = 0  # opinions passed over without fetching their cluster
    author_cache = {}  # Caches People API lookups across all clusters in this run.
    started = time.monotonic()
    out_of_time = False

    def checkpoint():
        # Written after every opinion, not just at the end: a run that dies
        # partway (CourtListener timeout, job time limit) keeps its progress,
        # and the workflow commits state.json even when this script fails.
        if new_max_created and new_max_created != state.get("last_seen_opinion_created"):
            state["last_seen_opinion_created"] = new_max_created
            state["last_run"] = datetime.now(timezone.utc).isoformat()
            # Drop the superseded cursors if present.
            state.pop("last_seen_date_modified", None)
            state.pop("last_seen_cluster_id", None)
            save_state(state)

    for cluster, created in fetch_new_clusters(cl, last_created):
        if cluster is None:
            no_pdf += 1
        else:
            process_cluster(cluster, cl, dbx, rm_on, count, author_cache)

        # Opinions arrive in date_created order, so the cursor only moves
        # forward; the comparison guards against a missing timestamp.
        if created and (new_max_created is None or created > new_max_created):
            new_max_created = created
        checkpoint()

        if RUN_BUDGET_MINUTES and time.monotonic() - started > RUN_BUDGET_MINUTES * 60:
            out_of_time = True
            break

    if new_max_created and new_max_created != last_created:
        print(f"Advanced state to {new_max_created}")
    if out_of_time:
        print(
            f"Stopped after the {RUN_BUDGET_MINUTES:g}-minute run budget; "
            "the next run picks up from the saved state."
        )

    print(f"Summary: {count}, opinions without a PDF passed over: {no_pdf}")


def process_cluster(cluster, cl, dbx, rm_on, count, author_cache):
    """Classify one cluster and deliver its PDF. Per-item failures are logged
    and counted, never raised, so the run moves on to the next item."""
    cid = cluster["id"]
    case = cluster.get("case_name", "?")
    bucket = classify(cluster)

    # Debug: show what the classifier saw, so we can tune routing rules.
    opinion_types = sorted(
        {sub.get("type") for sub in cluster.get("sub_opinions", []) if sub}
    )
    print(
        f"[{cid}] {case} -> {bucket} "
        f"(precedential={cluster.get('precedential_status')!r}, "
        f"nature={cluster.get('nature_of_suit')!r}, "
        f"types={opinion_types})"
    )

    try:
        if bucket == "skip":
            count["skip"] += 1
            return
        pdf = download_pdf(cl, cluster)
        fname = build_filename(cluster, session=cl, author_cache=author_cache)
        folder = {
            "merits": "Merits",
            "orders": "Orders",
            "review": "Review",
        }[bucket]
        upload(dbx, pdf, f"{DEST_ROOT}/{folder}", fname)
        count[bucket] += 1
        # Tablet delivery is best-effort: a failure logs and counts
        # but never blocks the Dropbox pipeline or state advance.
        if rm_on and not remarkable_upload(pdf, bucket, fname):
            count["rm_error"] += 1
    except AuthError:
        # Dropbox auth gone bad mid-run -- bail; not recoverable.
        raise
    except Exception as e:
        # Per-item failure (404 from supremecourt.gov, transient network,
        # malformed metadata, etc.). Log, advance state past it, keep going.
        print(f"  failed: {e}", file=sys.stderr)
        count["error"] += 1


if __name__ == "__main__":
    main()
