# SCOTUS Sync

Pulls new Supreme Court opinion clusters from CourtListener every hour and
deposits the combined PDFs into Dropbox, renamed and routed by procedural
posture.

## Layout in Dropbox

Everything lands under `Divided Argument/SCOTUS Syncer/` in Dropbox:

```
Divided Argument/
  SCOTUS Syncer/
    Merits/    argued cases (signed + per curiam)
    Orders/    orders-list opinions: statements re: denial, in-chambers, shadow docket
    Review/    ambiguous items for manual triage
```

Note: this is a path at the root of your Dropbox, so the app must have
**Full Dropbox** access (not the "App folder" scope). If your app is
App-folder scoped, the upload will 403 — either re-create the app with
full access, or point `DEST_ROOT` at a path inside `/Apps/<your-app-name>/`.

Filenames follow `Case Name [YYYY-MM-DD AUTHOR].pdf`, capped at 80 chars,
with rule-based abbreviation for long names. Authors use Dan's scheme:
`CJR, CT, SAA, SS, EK, NMG, BK, ACB, KBJ`, plus `PC` for per curiam.

## Setup

### 1. CourtListener token

Sign up at https://www.courtlistener.com and grab your API token from
your profile page.

### 2. Dropbox app

1. Go to https://www.dropbox.com/developers/apps and click "Create app".
2. Choose **Scoped access** and **App folder** (recommended -- sandboxes
   to its own folder; safer than full Dropbox access).
3. Name it `scotus-sync` or similar.
4. On the **Permissions** tab, enable:
   - `files.content.write`
   - `files.content.read`
   - `account_info.read`

   Click **Submit** at the bottom.
5. On the **Settings** tab, copy the **App key** and **App secret**.

### 3. Get a Dropbox refresh token

Run the helper locally (one time):

```sh
pip install dropbox
python dropbox_oauth.py <APP_KEY> <APP_SECRET>
```

Open the URL it prints, authorize, paste the code back. It'll print a
refresh token. Save it for the next step.

### 4. GitHub setup

1. Create a new (private) GitHub repo and push these files.
2. In the repo, go to **Settings -> Secrets and variables -> Actions ->
   New repository secret** and add four secrets:
   - `COURTLISTENER_TOKEN`
   - `DROPBOX_APP_KEY`
   - `DROPBOX_APP_SECRET`
   - `DROPBOX_REFRESH_TOKEN`
3. Go to the **Actions** tab and enable workflows if prompted.

### 5. First run (backfill)

The script's state file starts at `last_seen_cluster_id: 0`, which means
the first run will backfill the entire CourtListener SCOTUS history. That's
a lot -- decades of opinions.

If you only want the **current term**, look up the lowest cluster id from
this term on CourtListener and put it in `state.json` before pushing. A
quick way: visit
https://www.courtlistener.com/?type=o&court=scotus&order_by=dateFiled+asc&filed_after=10%2F01%2F2025
and inspect the first result's URL -- the `/opinion/<id>/` is the cluster
id. Set `last_seen_cluster_id` to one less than that id.

To trigger the first run manually: **Actions -> SCOTUS Sync -> Run workflow**.

## Operations

- The cron runs at :15 past each hour. Adjust in `.github/workflows/sync.yml`.
- State (`state.json`) is committed back to the repo by the workflow after
  each successful run, so progress is persistent across runs.
- If a run fails partway through, state stays at the last successful upload
  -- the next run retries from there.
- Items routed to `Review/` are ones the classifier wasn't confident about.
  Drag them to the right folder manually; the script doesn't care, it never
  reads back from Dropbox.

## Known quirks

- **Classification isn't perfect.** CourtListener doesn't expose a single
  field that cleanly separates argued merits cases from shadow docket
  per curiams. The classifier uses heuristics and routes uncertain items
  to `Review/`. Expect to triage maybe 5-10% of items by hand.
- **Per curiam author detection.** When CourtListener's `author_str` is
  empty on the lead opinion, we tag it `PC`. Sometimes CL backfills the
  author later, but we don't go back and rename.
- **Backfill is one-shot.** State only moves forward. If you want to
  re-pull old opinions, reset `state.json` and rerun -- but Dropbox's
  `autorename=True` means duplicates get suffixed, not overwritten.
