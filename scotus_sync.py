"""
SCOTUS opinion sync: CourtListener -> Dropbox.

Pulls new SCOTUS opinion clusters from CourtListener since the last run,
downloads the combined PDF, renames per convention, and uploads to Dropbox.

Routes to /Merits, /Orders, or /Review based on procedural posture.

State is tracked in state.json (last_seen_cluster_id), committed back to the
repo by the GitHub Actions workflow.
"""

import json
import os
import re
import sys
from datetime import datetime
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

FILENAME_CAP = 80  # total filename including [date AUTHOR].pdf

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


def cl_session(token):
    s = requests.Session()
    s.headers.update(
        {
            "Authorization": f"Token {token}",
            "User-Agent": USER_AGENT,
        }
    )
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


def fetch_new_clusters(session, last_seen_modified):
    """
    Yield SCOTUS opinion clusters modified since last_seen_modified, with
    sub_opinions expanded inline.

    v4 supports deep pagination only when ordered by id, date_modified, or
    date_created. We use date_modified so we pick up any cluster that has
    been updated (e.g. backfilled author info) since last run, with id as
    tie-breaker for stable ordering.

    The court filter on the clusters endpoint goes through the docket:
    docket__court=scotus.

    Clusters return sub_opinions as a list of URL strings; we fetch each
    URL to get the full opinion object (type, author_str, download_url,
    etc.) that classify() and downstream functions need.
    """
    url = f"{CL_BASE}/clusters/"
    params = {
        "docket__court": SCOTUS_COURT_ID,
        "order_by": "date_modified,id",
    }
    if last_seen_modified:
        params["date_modified__gt"] = last_seen_modified
    while url:
        r = session.get(url, params=params if "?" not in url else None, timeout=120)
        r.raise_for_status()
        data = r.json()
        for cluster in data["results"]:
            cluster["sub_opinions"] = _expand_sub_opinions(
                session, cluster.get("sub_opinions", [])
            )
            yield cluster
        url = data.get("next")
        params = None  # `next` URL already has all params baked in


def _expand_sub_opinions(session, sub_opinion_urls):
    """Fetch each sub_opinion URL and return the list of full opinion objects."""
    expanded = []
    for url in sub_opinion_urls:
        # Defensive: skip anything that already looks like an object.
        if isinstance(url, dict):
            expanded.append(url)
            continue
        if not isinstance(url, str) or not url.startswith("http"):
            continue
        try:
            r = session.get(url, timeout=60)
            r.raise_for_status()
            expanded.append(r.json())
        except requests.RequestException as e:
            print(f"  warning: failed to fetch sub_opinion {url}: {e}", file=sys.stderr)
            continue
    return expanded


# ---- Routing --------------------------------------------------------------


def classify(cluster):
    """
    Return one of: 'merits', 'orders', 'review', 'skip'.

    Heuristics:
    - 'merits': cluster is linked to oral argument (has docket with argument date),
      OR precedential_status == 'Published' AND opinion is signed/per curiam in
      argued posture.
    - 'orders': statement re denial / in-chambers / shadow docket per curiam.
    - 'review': ambiguous, route to Review/ for manual triage.
    - 'skip': bare orders with no PDF content.
    """
    # No download URL on the cluster means there's no PDF -- skip bare orders.
    if not cluster.get("filepath_pdf_harvard") and not cluster.get(
        "source_url_pdf"
    ) and not _has_downloadable_sub_opinion(cluster):
        return "skip"

    nature = (cluster.get("nature_of_suit") or "").lower()
    precedential = (cluster.get("precedential_status") or "").lower()
    opinion_types = {sub.get("type") for sub in cluster.get("sub_opinions", [])}

    # In-chambers opinions are tagged distinctively.
    if "in-chambers" in nature or "in chambers" in nature:
        return "orders"

    # Statements respecting denial / dissents from denial of cert show up as
    # opinions attached to clusters with no merits judgment. CL marks these as
    # 'Unpublished' or with specific opinion types.
    if precedential in {"unpublished", "errata"} and any(
        t in {"025plurality", "030concurrence", "035concurrenceinpart", "040dissent"}
        for t in opinion_types
    ):
        # Statements re denial typically have only concurrences/dissents, no lead.
        if not any(t in LEAD_OPINION_TYPES for t in opinion_types):
            return "orders"

    # Argued merits cases: published + has lead opinion.
    if precedential == "published" and any(t in LEAD_OPINION_TYPES for t in opinion_types):
        # Distinguish argued vs. shadow docket per curiam by checking for
        # oral argument linkage. CL exposes this via the docket's `audio_files`
        # or `oral_arg_date`. We need a follow-up fetch for full certainty,
        # so default to merits and rely on Review/ for edge cases.
        return "merits"

    # Shadow docket per curiams: published per curiam without argument.
    # CL's data isn't always clean enough to detect this from the cluster alone,
    # so kick to Review when uncertain.
    if precedential == "published" and "010combined" in opinion_types:
        # Will need docket-level argument check; safer to flag for review.
        return "review"

    return "review"


def _has_downloadable_sub_opinion(cluster):
    return any(sub.get("download_url") for sub in cluster.get("sub_opinions", []))


# ---- Filename construction ------------------------------------------------


def build_filename(cluster):
    case_name = cluster.get("case_name") or cluster.get("case_name_short") or "Unknown"
    date_filed = cluster.get("date_filed", "")  # YYYY-MM-DD
    author = _lead_author_abbrev(cluster)

    suffix = f" [{date_filed} {author}].pdf"
    max_name_len = FILENAME_CAP - len(suffix)

    short_name = abbreviate_case_name(case_name, max_name_len)
    return _sanitize(short_name + suffix)


def _lead_author_abbrev(cluster):
    """Find the lead opinion's author and return its abbreviation, or 'PC'."""
    for sub in cluster.get("sub_opinions", []):
        if sub.get("type") in LEAD_OPINION_TYPES:
            author_str = sub.get("author_str") or ""
            for last_name, abbrev in JUSTICE_ABBREV.items():
                if last_name in author_str:
                    return abbrev
            # Lead opinion exists but unsigned -> per curiam.
            if not author_str.strip():
                return "PC"
    return "PC"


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
    path = f"/{folder}/{filename}"
    try:
        dbx.files_upload(content, path, mode=WriteMode.add, autorename=True)
        print(f"  uploaded -> {path}")
    except ApiError as e:
        print(f"  ERROR uploading {path}: {e}", file=sys.stderr)
        raise


# ---- Main -----------------------------------------------------------------


def main():
    token = os.environ.get("COURTLISTENER_TOKEN")
    if not token:
        print("COURTLISTENER_TOKEN not set", file=sys.stderr)
        sys.exit(1)

    state = load_state()
    # New-style state uses ISO date_modified; old-style had cluster id.
    last_modified = state.get("last_seen_date_modified")
    print(f"Last seen date_modified: {last_modified or '(none, full backfill)'}")

    cl = cl_session(token)
    dbx = dropbox_client()

    # Verify Dropbox auth early.
    try:
        dbx.users_get_current_account()
    except AuthError as e:
        print(f"Dropbox auth failed: {e}", file=sys.stderr)
        sys.exit(1)

    new_max_modified = last_modified
    count = {"merits": 0, "orders": 0, "review": 0, "skip": 0, "error": 0}

    for cluster in fetch_new_clusters(cl, last_modified):
        cid = cluster["id"]
        modified = cluster.get("date_modified")
        case = cluster.get("case_name", "?")
        bucket = classify(cluster)
        print(f"[{cid}] {case} -> {bucket}")

        try:
            if bucket == "skip":
                count["skip"] += 1
            else:
                pdf = download_pdf(cl, cluster)
                fname = build_filename(cluster)
                folder = {
                    "merits": "Merits",
                    "orders": "Orders",
                    "review": "Review",
                }[bucket]
                upload(dbx, pdf, folder, fname)
                count[bucket] += 1
        except Exception as e:
            print(f"  failed: {e}", file=sys.stderr)
            count["error"] += 1
            # Don't advance state past a failed item -- retry next run.
            break

        if modified and (new_max_modified is None or modified > new_max_modified):
            new_max_modified = modified

    if new_max_modified and new_max_modified != last_modified:
        state["last_seen_date_modified"] = new_max_modified
        state["last_run"] = datetime.utcnow().isoformat() + "Z"
        # Drop the old field if present.
        state.pop("last_seen_cluster_id", None)
        save_state(state)
        print(f"Advanced state to {new_max_modified}")

    print(f"Summary: {count}")


if __name__ == "__main__":
    main()
