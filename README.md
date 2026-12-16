I keep this here for myself. It was written with AI for something I wanted, not as a product I maintain for other people. You are welcome to use it or copy it.

# Openpilot usage (personal)


Private pipeline for **one driver**. Tracks which experimental/nightly openpilot commits you flash, using **your** engaged driving time as the quality signal. Not a fork of comma connect. Not community data.


The public artifact is a **static `index.html`**. The browser never talks to comma. Code in this repo stays private; you can share the Pages URL on Openpilot Discord.


```
Debian box (cron 04:15 PT)
  ├─ JWT + dongle_id from ~/.config/op-usage/credentials.env   # never in git
  ├─ GET comma API route metadata (git_commit, miles, times)
  ├─ sync-qlogs: GET /v1/route/{name}/files → missing qlogs only (rate limit 5/min)
  ├─ parse engaged time and vEgo miles from local qlogs (never Comma in this step)
  ├─ SQLite cache (watermark + per-route engaged / not-in-park time)
  ├─ places file (~/.config/op-usage/places.json) for home and work   # never in git
  ├─ commute: home/work zones, else about 6 miles near a commute time
  ├─ a missing start can use the previous drive's stored end (not written back)
  ├─ old route-id list is the fallback when a drive has no usable GPS
  └─ write the static site → git push branch site
```

Deploy (`scripts/deploy.sh`, last step of `scripts/nightly.sh`) copies an allowlist into a separate clone of the orphan branch `site` and pushes that branch. Cloudflare Pages is Git-connected to `site`: no build command, output directory `/`. Custom domain `op-stats.keenin.com`.

The allowlist is `index.html`, `filter.html`, `stats.json`, and `routes/route-<id>.html` plus `routes/route-<id>.json`. Anything else in the build directory stops the deploy. The script removes a file on the branch that this build did not emit. It scans every file for coordinates, route ids, map links, and clock times, and it does not push if that scan hits. Push is never a force push.

On the Debian server the GitHub deploy key (write access to this repo only) lives at `~/.ssh/opstats_deploy` (`chmod 600`, no passphrase). Override `OP_USAGE_DEPLOY_KEY`. The clone lives at `~/.cache/op-usage/site-repo` (`OP_USAGE_SITE_REPO_DIR`), outside this checkout. Remote default `git@github.com:keenin/Openpilot_Stats.git` (`OP_USAGE_SITE_REMOTE`). Commit author default `op-stats bot <keenin@users.noreply.github.com>` (`OP_USAGE_GIT_NAME`, `OP_USAGE_GIT_EMAIL`).

Cron, 04:15 America/Los_Angeles. Set `CRON_TZ`, or set the system timezone and leave `CRON_TZ` unset. See `cron/op-usage.cron.example`.

```
CRON_TZ=America/Los_Angeles
15 4 * * * debianuser /usr/bin/flock -n /tmp/op-usage.lock /home/debianuser/Openpilot_Stats/scripts/nightly.sh >> /var/log/op-usage.log 2>&1
```


- **Include a drive** on the public site when it is at least 1 mile and openpilot was engaged for at least 1 minute. Distance is checked first. Miles are the qlog integral when that value is stored. Otherwise they are comma distance.
- A drive that fails either cut is left out of every public stat, chart, and route page. The sqlite row stays.
- The older 3-minute wall-clock cut still applies to `commute-report` and to the `current` lines in `route-report`. The public site uses the `filtered` cut.
- One drive is one route. Routes are not joined together.
- **List a group** once it has one qualifying drive.
- **Other branches:** one row per git SHA.
- **`master` only** (`master`, `origin/master`, `refs/heads/master`): walk qualifying drives in start-time order and split when the driving-model weights fingerprint changes. A SHA that reappears after a different fingerprint is a **new interval**. Weights = blob SHAs of driving ONNX/pkl under `selfdrive/modeld/models` (then `openpilot/selfdrive/modeld/models`), via the GitHub contents API from `git_commit` + `git_remote`, cached in sqlite (including confirmed misses). UI / cars / CI commits do not split the group. Unknown fingerprints stay one-row-per-interval. Commit cell = last SHA (tooltip: first … last). Optional `GITHUB_TOKEN` raises the GitHub rate limit.
- **Sort** by last qualifying drive, newest first (not engage %).
- **Engage %** = `engaged_time / not_in_park_time` (group and drill-down use the same sums). API `total_drive_time_s` is fallback only. Miles are the qlog integral of `carState.vEgo` when that parse has usable speed; otherwise API `distance`.
**Commute** uses GPS when `~/.config/op-usage/places.json` exists.
Set `OP_USAGE_PLACES` to use another path.
The file stays out of git.
Make it readable only by you: `chmod 600`.
If the file is missing, the site keeps the old route-id list and logs a warning.
If group or other users can read the file, the site refuses it, logs a warning, and uses the old list.

The numbers below are fake.
Do not put a real home or work in this repo.

```json
{
  "home": {"latitude": 0.0, "longitude": 0.0, "radius_m": 150},
  "work": {"latitude": 0.0, "longitude": 0.0, "radius_m": 500}
}
```

`radius_m` is optional.
Home defaults to 150 meters.
Work defaults to 500 meters.
A `.toml` file with the same `home` and `work` tables works when the path ends in `.toml`.

A drive is one route.
The start fix is the first valid `gpsLocationExternal` in the first three segments.
The end fix is the last valid fix in the last three segments.
Each scan stops at the first segment that has a fix.
It does not read every segment.
A fix counts when the GPS message says it has a fix.
A drive is a commute when the first rule that matches says so.

Both ends exist, one inside the home radius and the other inside the work radius.
The other direction counts too.
Home always uses the home radius, at either end.
Work always uses the work radius, at either end.
A drive this rule accepts stays a commute.

Otherwise the drive can still be a commute when `drive.miles()` is about 6 miles (5.3 to 7.0, inclusive) and the local start is within 45 minutes of 1:00 PM, 6:00 PM, 6:15 PM, or 10:00 PM.
Miles prefer the qlog integral over comma distance.
The clock is `DISPLAY_TZ`.
The window check wraps at midnight, so 10:00 PM plus 45 minutes is 10:45 PM.
Those band, times, and margin constants live in `commute.py`.

That distance-and-time match is kept only when the fixes on hand still look like a commute.
No fix at all is not a contradiction.
At least one existing fix has to sit inside a home or work radius, and the other fix has to be missing or within 1 km of the opposite place.
A fix farther out blocks this rule.
It does not undo the zone rule.

If the start fix is missing, the previous drive's stored end can stand in for it.
Same dongle, the drive immediately before by start time, and the hex route counter exactly one higher (`00000000` then `00000001` counts; a lower counter does not; a skipped number does not).
The start has to be at most 12 hours after the previous end.
A negative gap does not count.
The stand-in is not written to sqlite.
If the previous drive has no stored end, nothing is borrowed from an older drive.
The hint can add a commute.
It does not remove one.

A drive with no usable start and end is still a commute when its route id is in `~/.config/op-usage/commute_routes.txt`.
Set `OP_USAGE_COMMUTE_ROUTES` to use another path.
The distance-and-time rule above can also accept that drive.
The list is one id per line.
Blank lines and `#` comments are ignored.
Match is case-insensitive.
Parts of `dongle_id|route_id` split on `|`, commas, and whitespace.
Do not list the dongle id by itself.

Start and end fixes are stored in the local sqlite cache.
Nightly reads GPS only for routes it is already parsing, and only when that route is not cached yet.
It does not re-read older rows.
Run this so routes that are not cached yet are filled from the qlogs you already have, and so an older row that still has no usable fix is read again with the wider window:

```
python3 -m op_usage backfill-gps
```

A row that already has both ends is not read again.
Rows are updated in place.
Nothing is deleted.
Running it twice changes nothing the second time.
Then run `python3 -m op_usage generate`, or wait for nightly, to refresh `index.html`.

This prints counts for the old list and the cascade, then a separate hint section.
It also prints how many drives were dropped, and how many have no GPS.
After the counts, one line per drive the cascade or the hint newly calls a commute: local date and start time, miles, and a reason code.
It never prints coordinates, and it does not write the cache or the site.
Dates are calendar days in `DISPLAY_TZ`.
The hint counts are qualifying drives in that window (3 minutes, 1 mile, engaged at least once).

```
python3 -m op_usage commute-report
python3 -m op_usage commute-report --since 2024-01-01 --until 2024-01-31
```

`commute_old` counts drives the old list would have called a commute, before the 3-minute cut.
`commute_new` counts drives the cascade calls a commute, including a previous-end hint, after the cuts.
A drive can be dropped for more than one reason.
`dropped` is the number of distinct drives that were dropped.
`no_gps` is every drive in the window with no usable cached start and end.

Each section still uses the same include, group, and sort rules.
Wide windows put commute on the left and everything else on the right.
Both columns share one group order.
The same SHA, or the same master era, shares a row.
A blank slot holds the place when only one side has that group.
A narrow window stacks commute on top and drops the blanks.
The line above a table counts the drives that section shows.
**Combined**, under both tables, is every included drive with no commute split.
No places file and no route list means one table.
An empty route list, with no places file, means an empty commute section, then everything else.


Click the drive **count** to expand that group (date, miles, engage %). The main view does not list every drive.

Engage % on a row is engaged time divided by time not in park, summed for that group. Under the row, two or more drives show that same time-weighted average and a 95% confidence range. Three drives at 90%, 50%, and 10%, with the 90% drive ten times as long as each of the others, read `avg per drive 80.0% (range 8.9%-99.6%)`. Each drive is weighted by its not-in-park seconds, so a short drive does not count the same as a long one, and the average matches the Engage % column. The range is Student t, two-tailed 95%, df = drives − 1, on the logit of each drive's percentage, then converted back to percent, so it stays between 0% and 100%. A drive at 0% or 100% is clamped just inside that before the logit. Identical drives collapse to a range on the mean. One drive shows that drive's percentage and the words "single drive, no reliability data", and no range. Commute and non-commute each use only the drives in that column. Drives on the same route are correlated, so the real uncertainty is larger than this range.


**Engaged time** is a qlog integral of `logMonoTime` deltas (gaps > 5s skipped): prefer `selfdriveState.enabled` (`Event` `@130`); else `controlsState.enabled` (`@19`, including `deprecated.enabled`). Bundled stub: `Event.valid @67` stays *outside* the union.


**Override** is the same integral where `selfdriveState.state == 4` (`OpenpilotState.overriding`) — Connect gray while engaged, as **seconds** (not a percent of engaged). `preEnabled` (1) is not counted. No usable selfdriveState samples (older controlsState-only logs) store NULL so they do not fill commit sums with fake zeros. `--reparse-engaged` backfills existing routes after this parser bump.


**Not-in-park** is `carState.gearShifter != park` with the same gap rules. Only `park` is excluded. No `carState` → API wall-clock. `parkingBrake` is unused. Cereal: `Event.carState @22`, `gearShifter @14`, `GearShifter.park @1`. A 0.0 park integral with engaged time is treated as missing (fall back to wall-clock).

**Miles** are the integral of `carState.vEgo` (m/s) over `logMonoTime`, with the same 5s gap skip. That replaces comma `distance` when at least one interval is inside the gap limit. No usable speed leaves the comma value. Nightly does this for drives still on an older parser version, from qlogs already on disk. To do it before cron, and to see how many past drives move by more than 0.5 mi:

```
python3 -m op_usage miles-report
python3 -m op_usage recompute-miles
python3 -m op_usage generate
```

`miles-report` only prints counts (`changed`, `miles_before`, `miles_after`). Before is comma distance. After is the vEgo integral when speed is usable, otherwise comma distance. It does not write the cache. `recompute-miles` writes `qlog_miles`. It does not download qlogs and does not delete the cache or the sqlite file. Running it twice changes nothing the second time. The report still compares comma distance to speed after that, so `changed` does not drop to zero just because the page was corrected.

**Engagement along the route** is a chart inside a commute branch. Open the drive count for that branch. The chart stays hidden until the row is open, and the drawing is built then. It uses that branch's commute drives only.

A panel is shown when that route type has at least 2 included drives. Included means the same 3-minute, 1-mile, engaged-once rule as the table. If no panel reaches 2 drives, that branch has no chart. Direction uses the home and work zones, including a near miss and a previous-end hint. The public page does not contain coordinates.

To work is every drive toward work. That is the trip near 1 PM and the trip back to work after dinner. They share one route. Home at dinner is a drive toward home that starts before 20:00 local (`DISPLAY_TZ`). Home at night starts at 20:00 or later. A panel with no qlog samples is left out.

The line is the share of qlog speed samples that were engaged, in each 200 m step from the first movement. Speed is `carState.vEgo`, the same integral as `qlog_miles`. Profile version 2 keeps a bin for every step of the drive. A safety cap at 250 km holds anything longer in the last bin. The commute chart on a branch row still draws the first 10 km. A route page draws the whole stored length. Version 1 profiles stop near 10 km until you rebuild them. A mark under the line is one disengagement while the car is moving. `n` is the number of drives in that panel that had qlog samples. A drive with no qlog does not add to the line.

Profiles are cached in sqlite table `route_engagement` (`profile_version`, 200 m bins, sample counts, engaged counts, disengagement distances). `backfill-engagement` rebuilds every row whose version is older. It reads qlogs already on disk. It does not download. It does not delete a drive, a profile row, or a qlog. A row at the current version is skipped. A route with no qlog is left without a row. You can stop the command and run it again.

Run this once after upgrading to profile version 2, then generate:

```
python3 -m op_usage backfill-engagement
python3 -m op_usage generate
```

A full history of about 2,800 drives took about 9 minutes on the server. Nightly writes version 2 for a drive it parses, and fills a drive that has no profile yet. It does not rebuild the older rows.

Both commands, and the recompute step inside nightly, use the same worker count as qlog parse: `--jobs`, or `OP_USAGE_JOBS`, otherwise one process per CPU up to 32. `--jobs 1` stays on one core. Workers only read qlogs. Progress lines are counts (`done=100/N`) and do not include route names.

# Routes

Drives on the same roads share a route. A trip from place A to place B is one route. The return trip is a different route. The two routes are linked. A loop (the same place at both ends) is grouped by the path and by the direction.

A drive under 1 mile is left out. A drive under 1 minute engaged is left out. Distance is checked first. The drive row stays in the database. `route_exclude_reason` in `routes.py` is that check.

Each drive can store a thinned GPS trace. About one point per 100 m. A fix must pass the same valid-fix rule as the commute ends. Poor horizontal accuracy is dropped. Accuracy 0 or blank is unknown, and the jump check can still drop the point. A jump is a GPS step that `carState.vEgo` cannot explain. Coverage is the share of wheel distance between clean fixes. The trace stays in the private sqlite cache.

Places are clusters of start fixes and end fixes, about 250 m across. Home and work still come from `~/.config/op-usage/places.json`. If that file is missing, `route-report` suggests the two largest places. It prints counts only. It does not write `places.json`.

A route needs two drives. One matching drive is a one-off. The next match makes a route and gives it the next number (Route 1, Route 2, Route 3). Numbers follow the earliest drive. Adding a drive does not change a number that already exists. A drive that is close to two routes goes to fallback. It does not pick one.

A drive with no GPS, or with only one end, can join an existing route when one signal is clear. That signal is one placed end plus the length band, or a distance profile that matches one route template. Otherwise the drive is Unknown. These drives do not create a route and do not move the representative.

The representative is the good-coverage drive closest to the others in the route. A low-coverage drive may join. It does not become the representative. `recluster-routes` is the only command that picks the representative again.

A route between the home place and the work place is named `Commute (to work)` or `Commute (home)`. Several variants are numbered. The public route list uses these names. The branch tables still split on the older commute cascade. This report compares the two after the 1 mile and 1 minute filter.

Thresholds live in `~/.config/op-usage/routes.json`. Set `OP_USAGE_ROUTES` to use another path. A missing file uses the built-in numbers. The file has thresholds only. It has no coordinates. `commute_zone_m` defaults to 2000. An endpoint within that distance of the configured home place counts as home before the 250 m cluster step. The same rule applies to work. The nearer place wins. A point farther out still uses the 250 m radius.

When a drive matches more than one route, a length pass beats a length miss. If several still match, the lowest mean deviation wins when it is at least 25% lower, or at least 50 m lower (`dev_margin_frac`, `dev_margin_m` in `routes.json`). A real tie stays fallback. `route-report` lists each fallback drive's candidate names, mean deviation, coverage, and length pass or fail, and it counts drives the margin resolved (`tiebreak=`).

A second route on the same roads does not stay a separate variant. If its representative matches an existing route in the same place pair, the drives join that route. A different path can still be its own commute variant.

Optional names live in `~/.config/op-usage/route_labels.json` (`OP_USAGE_ROUTE_LABELS`). A missing file is fine. The file maps a route number to a label, for example `{"1": "Store"}`. The label replaces the generated name on the public page. Keep labels generic. Do not put a street or a town in the file.

Do not commit traces, place lists, route labels, or the report. Do not put them on the site.

```
python3 -m op_usage backfill-traces
python3 -m op_usage backfill-traces --jobs 4
python3 -m op_usage recluster-routes
python3 -m op_usage route-report
python3 -m op_usage route-report --since 2024-01-01 --until 2024-01-31
```

`backfill-traces` reads qlogs already on disk. It does not download. It does not delete a drive, a trace, or a qlog. A current trace is skipped. Stop the command and run it again to continue. The second run changes nothing.

`recluster-routes` rebuilds the groups from the stored traces. Route numbers stay. New routes get the next number. This is the full rebuild. Run it again after `commute_zone_m` changes, and after this version, so starts near home join the commute. Nightly does not do that rebuild.

Nightly stores a trace only while it parses that drive. It does not walk old drives. After `recluster-routes`, nightly can attach a new drive to the nearest route. It does not rebuild every route. The log line `assign-routes runtime_s=` is that step.

`route-report` prints counts to stdout. It also writes `route-report.txt` next to the sqlite file (`~/.cache/op-usage/route-report.txt` when the cache is there). It prints route counts, drives per route, one-offs, Unknown, fallback, commute differences, the commute zone size, how many drives joined a commute because of that zone, near misses, a coverage histogram, place suggestions, branch totals for the old cut and the public cut, and runtime. It does not print coordinates. It does not change the site.

# Public routes

The main page lists numbered routes that still have drives, sorted by drive count. A route whose drives have all moved keeps its number and is left off the site. The number is not reused. A row has the name, the drive count, the typical length, engage %, disengagements per 10 mi, and the best branch. Best branch needs at least 3 drives on that route (`best_min_drives`). Otherwise the cell is an em dash. On a narrow screen each route is a stacked card so every value stays on the page. Commute routes are `Commute (to work)` and `Commute (home)`. A second path in the same direction gets a number. A label file replaces the name. One-off drives sit in a collapsed list with the date and the length. Unknown drives are a count. A one-off has no page. The branch list on the compare page is collapsed. The summary says how many branches are selected.

Each numbered route has `routes/route-<id>.html`. The page has the engagement chart for each branch and commit, and a branch and commit table in the same style as the main tables. Branches are not merged. A long route's distance axis runs past 10 km.

`filter.html` compares Commute (every commute route, both directions), one route, or all routes. Pick one or more branches. Each branch and commit is its own row and its own chart line. The page adds the raw miles, seconds, and disengagements, then calculates the rates. It does not average rates.

`stats.json` holds those raw sums. `routes/route-<id>.json` holds the distance bins for that route. The filter page loads a bin file when it needs the chart.
