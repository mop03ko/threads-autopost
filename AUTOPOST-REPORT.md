# Threads нийтлэлийн хяналт, бичвэрийн чанар, Insights

## Эхлүүлэх

Шинэ үйлчилгээ, нууц түлхүүр худалдаж авах шаардлагагүй. Үндсэн нийтлэгчийн queue,
Google Sheets болон зөвшөөрөгдсөн Threads API-г ашиглана. Тайлан нь өөрөө пост
нийтлэх, хариулт бичих, дахин нийтлэх, дараалал/эх бичвэр солихгүй.

```bash
# Offline/read-only preview
python autopost_report.py --lookback-days 28 --output-json report.json --output-csv report.csv

# Optional read-only preflight produced separately by the main publisher
python threads_post.py preflight --sync --hours 48 --check-images --json > preflight.json
python autopost_report.py --queue queue.json --preflight-input preflight.json

# Historical analysis from a pinned queue snapshot, never live request/write
python autopost_report.py --as-of '2026-12-30T08:36:00+08:00' --output-json baseline.json
```

The checked-out queue is the snapshot being measured. Refresh checkout to the
desired commit before reporting; the SHA-256 of its file is stored in the report.
The preflight command may read a newer Sheet snapshot than the local queue: the
separate preflight timestamp identifies this distinction. Existing
`publication_metadata.json` is read only; `--metadata` can override an offline
test file.

## Managed Google Sheets tab (opt-in)

```bash
python autopost_report.py --write-dashboard --lookback-days 28 --preflight-input preflight.json
```

Use the existing `THREADS_SHEET_ID`, `THREADS_SHEET_GID` and
`GOOGLE_SERVICE_ACCOUNT_JSON` environment variables. For a separate dashboard
spreadsheet, set `THREADS_DASHBOARD_SHEET_ID` to its verified ID. The source GID is required
to prevent any accidental write to the publication sheet. This command creates
or atomically updates only the dedicated tab **Threads Dashboard**, marker
`threads-autopost/dashboard/v1` in cell A1. A same-name unmarked tab is rejected.
A prior marked tab's generated area is replaced (typed literal values, not
formulas). Do not put manual comments or additional data in that generated
area. Other tabs, source queue, caption, URL, status, scheduling and timestamps
are unchanged. Existing snapshots stored in the marked dashboard are preserved
for up to 90 days. Use a single report workflow concurrency group, and run
once/day; the publisher does not need to wait for the reporting workflow.

The delivery table includes due rows (including hold, with an alternative
denominator excluding hold), published status versus confirmed **ID + posted_at**,
overdue pending, skipped/failed/processing/needs_review, median and nearest-rank
P90 of observed delay, early and within-5/15/90-minute distributions, daily and
time/media cohorts, deduplicated issue categories with affected IDs, upcoming
48-hour slots and publication evidence. ID and queue timestamp do not prove the
post still exists or rendered correctly. Do not treat an unverified image fetch
as a fatal publication error.

Metadata coverage is derived from the exact content binding: tag requires image
URL and caption hash match; alt requires the correct image URL. Actual sent
optional field names are taken from the publisher's `metadata_sent` checkpoint.
A successful parameter submission does not prove visible rendering on Threads.
Missing alt text is editorial advice, not a publishing block.

The editorial review groups future pending posts by normalized full caption,
first and last full segments and explicit/inferred technical topic hints.
Punctuation, casing and spacing are ignored in normalized groups. Literal
duplicates are separately counted. Repeated opening/closing/topic means
three or more identical segment/hint occurrences, not proof of equivalent meaning.
Some repeated topics are deliberate series, not errors. Potential first-person
case claims are review flags only; they are not a fabricated personal story,
verified case study or authorization to rewrite an existing post.

## Optional real Insights

Meta source: [Threads Insights API](https://developers.facebook.com/docs/threads/insights)
and [Meta's official Postman request](https://www.postman.com/meta/threads/request/skp7bpq/get-post-insights).
The post endpoint is GET /{threads-media-id}/insights. It needs a valid
authorized token with `threads_basic` and `threads_manage_insights`.
The media fields used are views, likes, replies, reposts, quotes and shares;
views/shares have development caveats. Samples are lifetime cumulative values.

**Keep analytics private.** Before enabling the combined dashboard/Insights
mode, verify the destination spreadsheet's real sharing settings and that the
audience is authorized to view analytics. The legacy README describes
"Anyone with the link" sharing. Do not write private metrics to such a tab.
Do not upload the report JSON containing Insights to a public repository CI
artifact, commit it into GitHub, or include it in workflow output logs.
If sharing is broad/unknown, leave the dashboard delivery-only; collect only
to an authorized private destination when it can be verified. Combined Insights /
dashboard mode (and replaying previously saved observation snapshots to a
dashboard) requires both a separate `THREADS_DASHBOARD_SHEET_ID` distinct
from the source and explicitly verified `THREADS_DASHBOARD_PRIVATE_CONFIRMED=true`.
Do not set this flag until the owner and authorized existing service account
are confirmed as the only intended audience, with sharing restricted. The
script fails before its remote calls if the private gate is absent.

```bash
# Explicitly opted in; this makes only GET calls to the authorized Meta endpoint.
# A snapshot JSON file can persist the measured history in a private location.
python autopost_report.py --collect-insights --insights-input previous-snapshots.json \
    --insights-output new-snapshots.json
# (For a fresh history, simply omit --insights-input.)
# Combined mode only after confirming private/authorized Sheets sharing:
python autopost_report.py --write-dashboard --collect-insights
```

Use the existing `THREADS_ACCESS_TOKEN` process environment variable; not a
command-line arg. No token is printed, saved into report or sent to another
domain. A missing token or denied permission records an unavailable state;
no reauthorization, token refresh, application permission or real post action
is attempted. Requests are capped at 30 per run. Auth/rate-limit/network errors
stop the remaining requests; no missing values are represented as zero.
Actual API permission remains unverified until the owner runs an authorized call.

A snapshot must use its actual observation time relative to actual posted_at.
Default `--insights-age-hours 24 --insights-tolerance-hours 1` selects 23–25h
age only. The report groups the closest observed snapshot for each post
within that same band, distinct media hosts, week/time and topic hints;
post-level rows record same-weekday/slot and exact age for matching.
Each metric reports observed n and mean; a combined interactions mean requires
all five components. One daily run will not catch all posts in the narrow
age band. It cannot backfill the missing 24-hour observations. If a once/day
workflow is used, report partial coverage rather than broadening the band or
guessing values. Collection can be separately scheduled more often when approved,
but remains bounded and read-only. Do not treat the Jan 1–7 / Jan 8–14 host
and topic differences as causal evidence. No cadence/creative deployment is
performed from the report.

## Test

```bash
python -m unittest discover -s tests -p 'test_autopost_report.py' -v
```

Mocked calls verify safe dashboard ownership, atomic writes to its own tab,
future/past distinctions, literal string IDs, metadata binding, structured
preflight, missing vs real zero, age restrictions and unauthorized API
response handling. No live publishing or Sheets mutation in the tests.
