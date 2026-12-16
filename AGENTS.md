# Agent notes

## Visible version

The generated page shows a semantic version, `MAJOR.MINOR.PATCH`, from `SITE_VERSION` in `src/op_usage/__init__.py`. That constant is the only place the version is stored. The page prints it as fine print at the bottom (`Version 1.6.1`).

Every change, however small, bumps that visible version:

- **PATCH** for tiny fixes, tweaks, and docs.
- **MINOR** for features or noticeable behavior changes, resetting PATCH to 0.
- **MAJOR** for big overhauls or breaking data changes, resetting MINOR and PATCH to 0.

Leave the package version, parser version, and schema version alone unless that change is specifically about them.

## Deploy

`scripts/nightly.sh` ends by running `scripts/deploy.sh`. That script is the only deploy path. It pushes the static site to the orphan branch `site`.

Server layout:

- Deploy key: `~/.ssh/opstats_deploy` (override `OP_USAGE_DEPLOY_KEY`). GitHub deploy key, write access to this repo only, mode 600, no passphrase.
- Remote: `git@github.com:keenin/Openpilot_Stats.git` (override `OP_USAGE_SITE_REMOTE`), via `GIT_SSH_COMMAND='ssh -i KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new'`.
- Checkout of `site` only, outside this clone: `~/.cache/op-usage/site-repo` (override `OP_USAGE_SITE_REPO_DIR`). Fetch and hard-reset to `origin/site` before each deploy.
- The branch may contain only the allowlist: `index.html`, `filter.html`, `stats.json`, and `routes/route-<id>.html` / `routes/route-<id>.json`. The script refuses any other file in the build directory or the staged tree. It removes a file on the branch that this build did not emit. Push is `git push origin site`, never a force push. A privacy scan runs on every file before the push and aborts on a hit.
- Author: `op-stats bot <keenin@users.noreply.github.com>` (`OP_USAGE_GIT_NAME` / `OP_USAGE_GIT_EMAIL`). Message: `Site update` plus a UTC timestamp `YYYY-MM-DDTHH:MM:SSZ`. No commit when the page is unchanged.

Cloudflare Pages is Git-connected to branch `site`, with no build command and output directory `/`.

Cron example (`cron/op-usage.cron.example`): `15 4 * * *` in `America/Los_Angeles`, via `CRON_TZ` or the system timezone.

Smoke test: `tests/deploy_smoke.sh` (local bare repo as the remote).
