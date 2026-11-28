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
printf '<html>new</html>\n' > "$SITE/index.html"
printf 'not-a-real-key\n' > "$KEY"
chmod 600 "$KEY"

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
[[ "$content" == "<html>new</html>" ]] || die "unexpected page: $content"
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
printf '<html>v2</html>\n' > "$SITE/index.html"
run_deploy "deploy test" "deploy-test@example.com"
SECOND="$(git --git-dir="$BARE" rev-parse site)"
[[ "$SECOND" != "$FIRST" ]] || die "changed page did not push"
[[ "$(git --git-dir="$BARE" rev-parse site^)" == "$FIRST" ]] || die "second commit is not a fast-forward"
[[ "$(git --git-dir="$BARE" show site:index.html)" == "<html>v2</html>" ]] || die "v2 content missing"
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
printf '<html>v2</html>\n' > "$SITE/index.html"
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

echo "deploy: staged-tree guard rejects anything except index.html"
bad="$TMP/bad-tree"
git init -b site "$bad"
printf 'page\n' > "$bad/index.html"
printf 'nope\n' > "$bad/extra.txt"
git -C "$bad" add index.html extra.txt
set +e
guard_err="$(
  # shellcheck disable=SC1090
  source "$DEPLOY"
  assert_only_index_html "$bad" 2>&1
)"
guard_rc=$?
set -e
[[ "$guard_rc" -ne 0 ]] || die "guard should fail when extra files are staged"
[[ "$guard_err" == *"only index.html"* ]] || die "guard error: $guard_err"
[[ "$guard_err" == *"extra.txt"* ]] || die "guard should name the extra file: $guard_err"

good="$TMP/good-tree"
git init -b site "$good"
printf 'page\n' > "$good/index.html"
git -C "$good" add index.html
# shellcheck disable=SC1090
(
  source "$DEPLOY"
  assert_only_index_html "$good"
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
grep -q 'assert_only_index_html' "$DEPLOY" || die "deploy script does not call the tree guard"

echo "deploy smoke test passed"
