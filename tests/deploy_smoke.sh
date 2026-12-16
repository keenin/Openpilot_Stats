#!/usr/bin/env bash
# Deploy script against a local bare repo. No network, no real deploy key.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY="$ROOT/scripts/deploy.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

die() {
  printf '%s\n' "$*" >&2
  exit 1
}

BARE="$TMP/remote.git"
SEED="$TMP/seed"
SITE="$TMP/site"
CLONE="$TMP/clone"
KEY="$TMP/deploy_key"

# file:// so clone --depth 1 stays shallow (a plain local path ignores --depth).
git init --bare -b site "$BARE"
git init -b site "$SEED"
mkdir -p "$SEED/nested"
printf 'old page\n' > "$SEED/index.html"
printf 'extra\n' > "$SEED/extra.txt"
printf 'note\n' > "$SEED/nested/note.txt"
git -C "$SEED" add index.html extra.txt nested/note.txt
git -C "$SEED" -c user.name='seed' -c user.email='seed@example.com' \
  commit --no-gpg-sign -m 'seed site'
git -C "$SEED" push "$BARE" HEAD:site
SEED_SHA="$(git --git-dir="$BARE" rev-parse site)"

mkdir -p "$SITE"
printf 'not-a-real-key\n' > "$KEY"
chmod 600 "$KEY"

VERSION="$(sed -n 's/^SITE_VERSION = "\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)"$/\1/p' "$ROOT/src/op_usage/__init__.py")"
[[ -n "$VERSION" ]] || die "could not read SITE_VERSION"

write_page() {
  local dest=$1
  local marker=$2
  {
    printf '<!DOCTYPE html>\n<html lang="en">\n<body>\n<p>%s</p>\n<p>Version %s</p>\n' "$marker" "$VERSION"
    printf '%5000s\n' ''
    printf '</body>\n</html>\n'
  } > "$dest"
}

write_page "$SITE/index.html" "PAGE_V1"

run_deploy() {
  SITE_DIR="$SITE" \
  OP_USAGE_SITE_REPO_DIR="$CLONE" \
  OP_USAGE_SITE_REMOTE="file://$BARE" \
  OP_USAGE_DEPLOY_KEY="$KEY" \
  OP_USAGE_GIT_NAME="${1:-op-stats bot}" \
  OP_USAGE_GIT_EMAIL="${2:-keenin@users.noreply.github.com}" \
  "$DEPLOY"
}

echo "deploy: first push replaces the branch with only index.html"
run_deploy
[[ -d "$CLONE/.git" ]] || die "expected a clone at $CLONE"
[[ "$(git -C "$CLONE" rev-parse --is-shallow-repository)" == "true" ]] \
  || die "site clone should be depth 1"
names="$(git --git-dir="$BARE" ls-tree -r --name-only site)"
[[ "$names" == "index.html" ]] || die "branch files: $names"
content="$(git --git-dir="$BARE" show site:index.html)"
[[ "$content" == *"PAGE_V1"* && "$content" == *"</html>"* && "$content" == *"Version $VERSION"* ]] \
  || die "unexpected page: $content"
author="$(git --git-dir="$BARE" log -1 --format='%an' site)"
email="$(git --git-dir="$BARE" log -1 --format='%ae' site)"
subject="$(git --git-dir="$BARE" log -1 --format='%s' site)"
[[ "$author" == "op-stats bot" ]] || die "author: $author"
[[ "$email" == "keenin@users.noreply.github.com" ]] || die "email: $email"
[[ "$subject" =~ ^Site\ update\ [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] \
  || die "subject: $subject"
git --git-dir="$BARE" merge-base --is-ancestor "$SEED_SHA" site \
  || die "seed commit is not an ancestor (history was rewritten)"
FIRST="$(git --git-dir="$BARE" rev-parse site)"
[[ "$(git --git-dir="$BARE" rev-parse site^)" == "$SEED_SHA" ]] || die "first deploy parent is not the seed"

echo "deploy: unchanged page skips the commit"
printf 'leftover\n' > "$CLONE/leftover.txt"
skip_out="$(run_deploy)"
[[ "$skip_out" == *"skipping commit"* ]] || die "expected skip, got: $skip_out"
[[ "$(git --git-dir="$BARE" rev-parse site)" == "$FIRST" ]] || die "unchanged deploy moved the branch"
[[ ! -e "$CLONE/leftover.txt" ]] || die "leftover file was not removed from the clone"
[[ ! -e "$CLONE/extra.txt" && ! -e "$CLONE/nested" ]] || die "old files still in the clone"

echo "deploy: changed page pushes a new commit with the configured author"
write_page "$SITE/index.html" "PAGE_V2"
run_deploy "deploy test" "deploy-test@example.com"
SECOND="$(git --git-dir="$BARE" rev-parse site)"
[[ "$SECOND" != "$FIRST" ]] || die "changed page did not push"
[[ "$(git --git-dir="$BARE" rev-parse site^)" == "$FIRST" ]] || die "second commit is not a fast-forward"
[[ "$(git --git-dir="$BARE" show site:index.html)" == *"PAGE_V2"* ]] || die "v2 content missing"
[[ "$(git --git-dir="$BARE" ls-tree -r --name-only site)" == "index.html" ]] || die "v2 tree is not only index.html"
author2="$(git --git-dir="$BARE" log -1 --format='%an' site)"
email2="$(git --git-dir="$BARE" log -1 --format='%ae' site)"
[[ "$author2" == "deploy test" ]] || die "override author: $author2"
[[ "$email2" == "deploy-test@example.com" ]] || die "override email: $email2"
git --git-dir="$BARE" merge-base --is-ancestor "$SEED_SHA" site || die "seed lost after second push"

echo "deploy: missing index.html fails and does not move the branch"
rm -f "$SITE/index.html"
set +e
missing_out="$(
  SITE_DIR="$SITE" \
  OP_USAGE_SITE_REPO_DIR="$CLONE" \
  OP_USAGE_SITE_REMOTE="file://$BARE" \
  OP_USAGE_DEPLOY_KEY="$KEY" \
  "$DEPLOY" 2>&1
)"
missing_rc=$?
set -e
[[ "$missing_rc" -ne 0 ]] || die "missing index.html should fail"
[[ "$missing_out" == *"missing"* ]] || die "missing-index error: $missing_out"
[[ "$(git --git-dir="$BARE" rev-parse site)" == "$SECOND" ]] || die "failed deploy moved the branch"

echo "deploy: missing key fails before cloning"
write_page "$SITE/index.html" "PAGE_V2"
fresh="$TMP/no-clone"
set +e
key_out="$(
  SITE_DIR="$SITE" \
  OP_USAGE_SITE_REPO_DIR="$fresh" \
  OP_USAGE_SITE_REMOTE="file://$BARE" \
  OP_USAGE_DEPLOY_KEY="$TMP/no-such-key" \
  "$DEPLOY" 2>&1
)"
key_rc=$?
set -e
[[ "$key_rc" -ne 0 ]] || die "missing key should fail"
[[ "$key_out" == *"deploy key not found"* ]] || die "missing-key error: $key_out"
[[ ! -e "$fresh" ]] || die "clone started without a deploy key"

echo "deploy: group-readable key fails"
loose="$TMP/loose_key"
printf 'not-a-real-key\n' > "$loose"
chmod 644 "$loose"
set +e
mode_out="$(
  SITE_DIR="$SITE" \
  OP_USAGE_SITE_REPO_DIR="$fresh" \
  OP_USAGE_SITE_REMOTE="file://$BARE" \
  OP_USAGE_DEPLOY_KEY="$loose" \
  "$DEPLOY" 2>&1
)"
mode_rc=$?
set -e
[[ "$mode_rc" -ne 0 ]] || die "loose key should fail"
[[ "$mode_out" == *"600"* ]] || die "mode error: $mode_out"
[[ ! -e "$fresh" ]] || die "clone started with a loose key"

echo "deploy: ssh is invoked with the deploy key"
SSH_LOG="$TMP/ssh.log"
mkdir -p "$TMP/bin"
cat > "$TMP/bin/ssh" << EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$SSH_LOG"
exit 1
EOF
chmod +x "$TMP/bin/ssh"
set +e
PATH="$TMP/bin:$PATH" \
  SITE_DIR="$SITE" \
  OP_USAGE_SITE_REPO_DIR="$TMP/ssh-clone" \
  OP_USAGE_SITE_REMOTE="git@example.invalid:keenin/Openpilot_Stats.git" \
  OP_USAGE_DEPLOY_KEY="$KEY" \
  "$DEPLOY" >/dev/null 2>&1
ssh_rc=$?
set -e
[[ "$ssh_rc" -ne 0 ]] || die "a failing ssh should fail the deploy"
[[ -s "$SSH_LOG" ]] || die "deploy did not invoke ssh"
ssh_log="$(cat "$SSH_LOG")"
[[ "$ssh_log" == *"-i"* && "$ssh_log" == *"$KEY"* ]] || die "ssh was not passed the deploy key: $ssh_log"
[[ "$ssh_log" == *"IdentitiesOnly=yes"* ]] || die "ssh log: $ssh_log"
[[ "$ssh_log" == *"StrictHostKeyChecking=accept-new"* ]] || die "ssh log: $ssh_log"
if [[ "$ssh_log" == *"not-a-real-key"* ]]; then
  die "ssh invocation printed key material"
fi

echo "deploy: staged-tree guard rejects a file that is not on the allowlist"
bad="$TMP/bad-tree"
git init -b site "$bad"
printf 'page\n' > "$bad/index.html"
printf 'nope\n' > "$bad/extra.txt"
git -C "$bad" add index.html extra.txt
set +e
guard_err="$(
  # shellcheck disable=SC1090
  source "$DEPLOY"
  assert_allowlist "$bad" 2>&1
)"
guard_rc=$?
set -e
[[ "$guard_rc" -ne 0 ]] || die "guard should fail when extra files are staged"
[[ "$guard_err" == *"not on the site allowlist"* ]] || die "guard error: $guard_err"
[[ "$guard_err" == *"extra.txt"* ]] || die "guard should name the extra file: $guard_err"

good="$TMP/good-tree"
git init -b site "$good"
printf 'page\n' > "$good/index.html"
git -C "$good" add index.html
# shellcheck disable=SC1090
(
  source "$DEPLOY"
  assert_allowlist "$good"
)

echo "deploy: tilde expansion and shell quoting"
# shellcheck disable=SC1090
(
  source "$DEPLOY"
  HOME=/home/example
  [[ "$(expand_tilde "~")" == "/home/example" ]]
  [[ "$(expand_tilde "~/x")" == "/home/example/x" ]]
  [[ "$(expand_tilde "/abs")" == "/abs" ]]
  [[ "$(shell_quote "/tmp/a b/key")" == "'/tmp/a b/key'" ]]
  [[ "$(shell_quote "/tmp/a'b")" == "'/tmp/a'\\''b'" ]]
)

echo "deploy: worktree path guard"
# shellcheck disable=SC1090
(
  source "$DEPLOY"
  assert_safe_worktree "$ROOT" "$CLONE"
)
set +e
unsafe_err="$(
  # shellcheck disable=SC1090
  source "$DEPLOY"
  assert_safe_worktree "$ROOT" "$ROOT" 2>&1
)"
unsafe_rc=$?
set -e
[[ "$unsafe_rc" -ne 0 ]] || die "guard should refuse the main checkout"
[[ "$unsafe_err" == *"outside the main checkout"* ]] || die "unsafe path error: $unsafe_err"

if grep -E 'git[[:space:]]+push[[:space:]].*(--force|-f)|push[[:space:]]+--force' "$DEPLOY" >/dev/null; then
  die "deploy script contains a force push"
fi
grep -q 'IdentitiesOnly=yes' "$DEPLOY" || die "ssh command missing IdentitiesOnly"
grep -q 'StrictHostKeyChecking=accept-new' "$DEPLOY" || die "ssh command missing StrictHostKeyChecking"
grep -q 'assert_allowlist' "$DEPLOY" || die "deploy script does not call the tree guard"
grep -q 'assert_publishable_index' "$DEPLOY" || die "deploy script does not call the page guard"

echo "deploy: incomplete page is refused and the branch stays"
held="$(git --git-dir="$BARE" rev-parse site)"
# shellcheck disable=SC1090
(
  source "$DEPLOY"
  assert_publishable_index "$SITE/index.html" "$VERSION"
)
printf '<html>short</html>\n' > "$SITE/index.html"
set +e
tiny_err="$(
  # shellcheck disable=SC1090
  source "$DEPLOY"
  assert_publishable_index "$SITE/index.html" "$VERSION" 2>&1
)"
tiny_rc=$?
set -e
[[ "$tiny_rc" -ne 0 ]] || die "tiny page should fail"
[[ "$tiny_err" == *"refusing to publish"* && "$tiny_err" == *"minimum"* ]] || die "tiny error: $tiny_err"

{
  printf '<!DOCTYPE html>\n<html lang="en">\n<body>\n<p>Version %s</p>\n' "$VERSION"
  printf '%5000s\n' ''
  printf '</body>\n'
} > "$SITE/index.html"
set +e
open_err="$(
  # shellcheck disable=SC1090
  source "$DEPLOY"
  assert_publishable_index "$SITE/index.html" "$VERSION" 2>&1
)"
open_rc=$?
set -e
[[ "$open_rc" -ne 0 ]] || die "page missing </html> should fail"
[[ "$open_err" == *"missing closing </html>"* ]] || die "open error: $open_err"

{
  printf '<!DOCTYPE html>\n<html lang="en">\n<body>\n<p>no version here</p>\n'
  printf '%5000s\n' ''
  printf '</body>\n</html>\n'
} > "$SITE/index.html"
set +e
ver_err="$(
  # shellcheck disable=SC1090
  source "$DEPLOY"
  assert_publishable_index "$SITE/index.html" "$VERSION" 2>&1
)"
ver_rc=$?
set -e
[[ "$ver_rc" -ne 0 ]] || die "page missing the version should fail"
[[ "$ver_err" == *"does not contain site version"* ]] || die "version error: $ver_err"

set +e
deploy_err="$(run_deploy 2>&1)"
deploy_rc=$?
set -e
[[ "$deploy_rc" -ne 0 ]] || die "deploy of an incomplete page should fail"
[[ "$deploy_err" == *"refusing to publish"* ]] || die "deploy error: $deploy_err"
[[ "$(git --git-dir="$BARE" rev-parse site)" == "$held" ]] || die "incomplete page moved the branch"

write_page "$SITE/index.html" "PAGE_V2"

echo "deploy: unexpected source file is refused"
printf 'nope\n' > "$SITE/oops.txt"
held="$(git --git-dir="$BARE" rev-parse site)"
set +e
oops_err="$(run_deploy 2>&1)"
oops_rc=$?
set -e
[[ "$oops_rc" -ne 0 ]] || die "unexpected file should fail"
[[ "$oops_err" == *"not on the site allowlist"* ]] || die "unexpected error: $oops_err"
[[ "$(git --git-dir="$BARE" rev-parse site)" == "$held" ]] || die "unexpected file moved the branch"
rm -f "$SITE/oops.txt"

echo "deploy: privacy scan rejects a coordinate word"
mkdir -p "$SITE/routes"
printf '{"note":"latitude"}\n' > "$SITE/routes/route-1.json"
set +e
priv_err="$(run_deploy 2>&1)"
priv_rc=$?
set -e
[[ "$priv_rc" -ne 0 ]] || die "privacy hit should fail"
[[ "$priv_err" == *"privacy scan failed"* ]] || die "privacy error: $priv_err"
[[ "$priv_err" == *"coordinate-word"* ]] || die "privacy rule: $priv_err"
[[ "$(git --git-dir="$BARE" rev-parse site)" == "$held" ]] || die "privacy hit moved the branch"
rm -rf "$SITE/routes"

echo "deploy: route files publish and a stale route file is removed"
mkdir -p "$SITE/routes"
write_page "$SITE/routes/route-1.html" "ROUTE1"
write_page "$SITE/routes/route-2.html" "ROUTE2"
printf '{"id":1,"binKm":0.2,"capKm":12}\n' > "$SITE/routes/route-1.json"
printf '{"id":2,"binKm":0.2,"capKm":12}\n' > "$SITE/routes/route-2.json"
printf '{"routes":[]}\n' > "$SITE/stats.json"
write_page "$SITE/filter.html" "FILTER"
run_deploy
names="$(git --git-dir="$BARE" ls-tree -r --name-only site | sort)"
[[ "$names" == *"routes/route-1.html"* ]] || die "route-1 missing: $names"
[[ "$names" == *"routes/route-2.html"* ]] || die "route-2 missing: $names"
[[ "$names" == *"stats.json"* ]] || die "stats.json missing: $names"
[[ "$names" == *"filter.html"* ]] || die "filter.html missing: $names"
rm -f "$SITE/routes/route-2.html" "$SITE/routes/route-2.json"
run_deploy
names="$(git --git-dir="$BARE" ls-tree -r --name-only site | sort)"
[[ "$names" == *"routes/route-1.html"* ]] || die "route-1 dropped: $names"
[[ "$names" != *"route-2"* ]] || die "stale route-2 still published: $names"

echo "deploy smoke test passed"
