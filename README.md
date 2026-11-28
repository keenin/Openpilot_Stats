I keep this here for myself. It was written with AI for something I wanted, not as a product I maintain for other people. You are welcome to use it or copy it.

# Openpilot usage (personal)


Private pipeline for **one driver**. Tracks which experimental/nightly openpilot commits you flash, using **your** engaged driving time as the quality signal. Not a fork of comma connect. Not community data.


The public artifact is a **static `index.html`**. The browser never talks to comma. Code in this repo stays private; you can share the Pages URL on Openpilot Discord.


```
Debian box (cron 04:15 PT)
  ├─ JWT + dongle_id from ~/.config/op-usage/credentials.env   # never in git
  ├─ GET comma API route metadata (git_commit, miles, times)
  ├─ sync-qlogs: GET /v1/route/{name}/files → missing qlogs only (rate limit 5/min)
  ├─ parse engaged time from local ~/.cache/op-usage/qlogs (never Comma in this step)
  ├─ SQLite cache (watermark + per-route engaged / not-in-park time)
  ├─ optional commute route ids (~/.config/op-usage/commute_routes.txt)  # ids only, never in git
  └─ write site/index.html → git push branch site
```

Deploy (`scripts/deploy.sh`, last step of `scripts/nightly.sh`) copies `site/index.html` into a separate clone of the orphan branch `site` and pushes that branch. Cloudflare Pages is Git-connected to `site`: no build command, output directory `/`. Custom domain `op-stats.keenin.com`. The branch stays a single `index.html`.

On the Debian server the GitHub deploy key (write access to this repo only) lives at `~/.ssh/opstats_deploy` (`chmod 600`, no passphrase). Override `OP_USAGE_DEPLOY_KEY`. The clone lives at `~/.cache/op-usage/site-repo` (`OP_USAGE_SITE_REPO_DIR`), outside this checkout. Remote default `git@github.com:keenin/Openpilot_Stats.git` (`OP_USAGE_SITE_REMOTE`). Commit author default `op-stats bot <keenin@users.noreply.github.com>` (`OP_USAGE_GIT_NAME`, `OP_USAGE_GIT_EMAIL`).

Cron, 04:15 America/Los_Angeles. Set `CRON_TZ`, or set the system timezone and leave `CRON_TZ` unset. See `cron/op-usage.cron.example`.

```
CRON_TZ=America/Los_Angeles
15 4 * * * debianuser /usr/bin/flock -n /tmp/op-usage.lock /home/debianuser/Openpilot_Stats/scripts/nightly.sh >> /var/log/op-usage.log 2>&1
```


- **Include a drive** only if length ≥ 1 mile **and** engaged time > 0.
- **List a group** only if it has ≥ 3 qualifying drives.
- **Other branches:** one row per git SHA.
- **`master` only** (`master`, `origin/master`, `refs/heads/master`): walk qualifying drives in start-time order and split when the driving-model weights fingerprint changes. A SHA that reappears after a different fingerprint is a **new interval**. Weights = blob SHAs of driving ONNX/pkl under `selfdrive/modeld/models` (then `openpilot/selfdrive/modeld/models`), via the GitHub contents API from `git_commit` + `git_remote`, cached in sqlite (including confirmed misses). UI / cars / CI commits do not split the group. Unknown fingerprints stay one-row-per-interval. Commit cell = last SHA (tooltip: first … last). Optional `GITHUB_TOKEN` raises the GitHub rate limit.
- **Sort** by last qualifying drive, newest first (not engage %).
- **Engage %** = `engaged_time / not_in_park_time` (group and drill-down use the same sums). API `total_drive_time_s` is fallback only. Miles from API `distance`.
- **Commute / non-commute** (optional). One route id per line in `~/.config/op-usage/commute_routes.txt`, or set `OP_USAGE_COMMUTE_ROUTES` to another path. The path can live in `credentials.env`; the id list is its own file and stays out of git. Ids only — no GPS, no home or work coordinates. Do not list the dongle id by itself (that would mark every drive). A drive is commute when any part of its stored route name matches a line. Comma fullname is `dongle_id|route_id`; parts split on `|`, commas, and whitespace, so a chained name can carry more than one id. Match is case-insensitive. Blank lines and `#` comments are ignored. Each section runs the same include / group / sort rules on just its drives. Wide windows put commute on the left and everything else on the right. Both columns use one group order (newest drive on either side first): the same SHA, or the same master era, shares a row, and a blank slot holds the place when only one side has that group. A narrow window stacks commute on top, drops the blanks, and does not clip the tables. The line above a table counts the drives that section shows (count, miles, engaged time, override time, engage %). **Combined**, under both tables, is the unsplit groups — the same drives the single table would have shown. No file → one table, as before. Empty file → an empty commute section, then everything else.


Click the drive **count** to expand that group (date, miles, engage %). The main view does not list every drive.


**Engaged time** is a qlog integral of `logMonoTime` deltas (gaps > 5s skipped): prefer `selfdriveState.enabled` (`Event` `@130`); else `controlsState.enabled` (`@19`, including `deprecated.enabled`). Bundled stub: `Event.valid @67` stays *outside* the union.


**Override** is the same integral where `selfdriveState.state == 4` (`OpenpilotState.overriding`) — Connect gray while engaged, as **seconds** (not a percent of engaged). `preEnabled` (1) is not counted. No usable selfdriveState samples (older controlsState-only logs) store NULL so they do not fill commit sums with fake zeros. `--reparse-engaged` backfills existing routes after this parser bump.


**Not-in-park** is `carState.gearShifter != park` with the same gap rules. Only `park` is excluded. No `carState` → API wall-clock. `parkingBrake` is unused. Cereal: `Event.carState @22`, `gearShifter @14`, `GearShifter.park @1`. A 0.0 park integral with engaged time is treated as missing (fall back to wall-clock).
