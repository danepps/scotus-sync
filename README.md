# SCOTUS Sync

Pulls new Supreme Court opinion clusters from CourtListener every hour and
deposits the combined PDFs into Dropbox, renamed and routed by procedural
posture.

## Layout in Dropbox

The opinions are split into three folders at the root of whatever the app can
see:

```
Merits/    argued cases (signed + per curiam)
Orders/    orders-list opinions: statements re: denial, in-chambers, shadow docket
Review/    ambiguous items for manual triage
```

With the recommended **App folder** scope, that root is the app's own folder,
so files land at `/Apps/<app-name>/Merits/…` etc. (the `<app-name>` folder is
named after your Dropbox app, not set in code). To nest the split inside an
extra subfolder, set `DEST_ROOT` in `scotus_sync.py` to a path like
`"SCOTUS Syncer"`.

Only opinions filed in the last 90 days are synced (`FILED_WITHIN_DAYS` in
`scotus_sync.py`). Set it to `0` (e.g. for a one-time backfill) to sync
every SCOTUS opinion created since the last run.

The sync walks CourtListener's opinions list (20 per request, ordered by
`date_created`) and fetches a cluster only when one of its opinions has a
PDF. Most SCOTUS records are orders-list stubs without one, and
CourtListener's bulk re-saves change `date_modified`, not `date_created`, so
neither sends the sync through hundreds of clusters any more. (Until Dec 2026
it walked clusters by `date_modified`; a re-save backlog then ran for hours
per run.)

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

With no `state.json`, the first run syncs every SCOTUS opinion created
within the `FILED_WITHIN_DAYS` window. To start from a given moment instead,
create `state.json` with an ISO timestamp:

```json
{"last_seen_opinion_created": "2026-10-01T00:00:00-07:00"}
```

To trigger the first run manually: **Actions -> SCOTUS Sync -> Run workflow**.

## reMarkable delivery (optional)

If the `RMAPI_DEVICE_TOKEN` repo secret is set, each synced PDF is also
pushed to the reMarkable cloud via [rmapi](https://github.com/ddvk/rmapi)
(ddvk fork, pinned in the workflow):

```
Divided Argument/
  Opinions/           merits opinions
    Orders/           orders-list opinions
    Review/           ambiguous items (mirror of Dropbox Review/)
```

To (re)create the token: get a one-time code from
https://my.remarkable.com/device/desktop/connect, run
`uvx remarkable-mcp --register <code>`, and set the printed `devicetoken`
JWT (just the token string, not the JSON wrapper) as the secret:

```sh
gh secret set RMAPI_DEVICE_TOKEN --repo danepps/scotus-sync
```

Tablet delivery is best-effort: failures are logged (`rm_error` in the run
summary) but never block the Dropbox upload or state advance. A name
collision on the tablet counts as already-delivered and is skipped, so
re-served clusters don't duplicate. Unset the secret to disable.

## Operations

- The cron runs at :15 past each hour (GitHub drops many scheduled runs, so
  in practice it fires a few times a day). Adjust in
  `.github/workflows/sync.yml`.
- Each run stops itself after 12 minutes (`RUN_BUDGET_MINUTES` in the
  workflow), and the job is hard-capped at 20, so a backlog drains over
  several short runs instead of one long one.
- State (`state.json`, key `last_seen_opinion_created`) is saved after every
  opinion and committed back to the repo by the workflow after each run,
  including failed or timed-out ones, so progress is persistent across runs.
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
