#!/usr/bin/env bash
# Publish site/index.html by fast-forwarding the orphan branch `site`.
set -euo pipefail

# Leading "~/" from a credentials.env assignment is literal. Expand it.
expand_tilde() {
  case "$1" in
    "~") printf '%s\n' "$HOME" ;;
    "~/"*) printf '%s\n' "$HOME/${1:2}" ;;
    *) printf '%s\n' "$1" ;;
  esac
}

# Single-quote a string for /bin/sh (git runs GIT_SSH_COMMAND with the shell).
shell_quote() {
  printf "'%s'" "${1//\'/\'\\\'\'}"
}

# Refuse paths that must never be wiped or that sit inside this checkout.
assert_safe_worktree() {
  local root_phys=$1
  local repo_phys=$2
  if [[ -z "$repo_phys" || "$repo_phys" == "/" || "$repo_phys" == "$HOME" ]]; then
    echo "refusing to use site repo dir: ${repo_phys:-<empty>}" >&2
    exit 1
  fi
  if [[ "$repo_phys" == "$root_phys" || "$repo_phys" == "$root_phys"/* ]]; then
    echo "site repo dir must be outside the main checkout ($root_phys): $repo_phys" >&2
    exit 1
  fi
  case "$repo_phys" in
    /*/*/*) ;;
    *)
      echo "refusing site repo dir $repo_phys (path is too shallow)" >&2
      exit 1
      ;;
  esac
}

# Generated pages are far larger than this. A smaller file was cut off.
MIN_INDEX_BYTES=4096

# Same string src/op_usage/__init__.py stores as SITE_VERSION.
read_site_version() {
  local init=$1
  local version
  version="$(sed -n 's/^SITE_VERSION = "\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)"$/\1/p' "$init")"
  if [[ -z "$version" ]]; then
    echo "could not read SITE_VERSION from $init" >&2
    exit 1
  fi
  printf '%s\n' "$version"
}

# Refuse a page that is too small, missing </html>, or missing SITE_VERSION.
assert_publishable_index() {
  local file=$1
  local version=$2
  local size
  if [[ ! -f "$file" ]]; then
    echo "missing $file — run: python3 -m op_usage generate (or demo)" >&2
    exit 1
  fi
  size="$(wc -c < "$file" | tr -d '[:space:]')"
  if [[ "$size" -lt "$MIN_INDEX_BYTES" ]]; then
    echo "refusing to publish $file: ${size} bytes is under the ${MIN_INDEX_BYTES} byte minimum (page looks truncated)" >&2
    exit 1
  fi
  if ! grep -q '</html>' "$file"; then
    echo "refusing to publish $file: missing closing </html> tag (page looks truncated)" >&2
    exit 1
  fi
  if ! grep -F -q -- "$version" "$file"; then
    echo "refusing to publish $file: does not contain site version ${version}" >&2
    exit 1
  fi
}

# The commit tree must be exactly one file, index.html.
assert_only_index_html() {
  local repo=$1
  local listing
  listing="$(git -C "$repo" ls-files)"
  if [[ "$listing" != "index.html" ]]; then
    echo "refusing to commit: staged tree must contain only index.html" >&2
    if [[ -n "$listing" ]]; then
      printf '%s\n' "$listing" >&2
    else
      echo "(staged tree is empty)" >&2
    fi
    exit 1
  fi
}

deploy_main() {
  local root site repo remote key name email stamp version
  local root_phys repo_phys toplevel key_mode quoted_key

  root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  site="$(expand_tilde "${SITE_DIR:-$root/site}")"
  if [[ ! -f "$site/index.html" ]]; then
    echo "missing $site/index.html — run: python3 -m op_usage generate (or demo)" >&2
    exit 1
  fi
  version="$(read_site_version "$root/src/op_usage/__init__.py")"
  assert_publishable_index "$site/index.html" "$version"
  site="$(cd "$site" && pwd)"

  repo="$(expand_tilde "${OP_USAGE_SITE_REPO_DIR:-$HOME/.cache/op-usage/site-repo}")"
  remote="$(expand_tilde "${OP_USAGE_SITE_REMOTE:-git@github.com:keenin/Openpilot_Stats.git}")"
  key="$(expand_tilde "${OP_USAGE_DEPLOY_KEY:-$HOME/.ssh/opstats_deploy}")"
  name="${OP_USAGE_GIT_NAME:-op-stats bot}"
  email="${OP_USAGE_GIT_EMAIL:-keenin@users.noreply.github.com}"

  if [[ -z "$remote" ]]; then
    echo "OP_USAGE_SITE_REMOTE is empty" >&2
    exit 1
  fi
  if [[ -z "$name" || -z "$email" ]]; then
    echo "OP_USAGE_GIT_NAME and OP_USAGE_GIT_EMAIL must both be non-empty" >&2
    exit 1
  fi
  if [[ ! -f "$key" ]]; then
    echo "deploy key not found: $key" >&2
    exit 1
  fi
  if [[ ! -r "$key" ]]; then
    echo "deploy key is not readable: $key" >&2
    exit 1
  fi
  key_mode="$(stat -c '%a' "$key")"
  if [[ "$key_mode" != "600" && "$key_mode" != "400" ]]; then
    echo "deploy key must be mode 600 or 400 (ssh refuses looser permissions): $key" >&2
    exit 1
  fi

  quoted_key="$(shell_quote "$key")"
  # Ignore global/system git config so a url.insteadOf rewrite cannot
  # replace the deploy key with some other credential.
  export GIT_CONFIG_NOSYSTEM=1
  export GIT_CONFIG_GLOBAL=/dev/null
  export GIT_SSH_COMMAND="ssh -i ${quoted_key} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
  export GIT_TERMINAL_PROMPT=0

  root_phys="$(cd "$root" && pwd -P)"

  if [[ ! -d "$repo/.git" ]]; then
    if [[ -e "$repo" ]]; then
      echo "site repo path exists but is not a git checkout: $repo" >&2
      exit 1
    fi
    mkdir -p "$(dirname "$repo")"
    echo "cloning site branch into $repo"
    if ! git clone --branch site --single-branch --depth 1 "$remote" "$repo"; then
      echo "failed to clone branch site" >&2
      exit 1
    fi
  fi

  repo_phys="$(cd "$repo" && pwd -P)"
  assert_safe_worktree "$root_phys" "$repo_phys"
  if [[ ! -d "$repo_phys/.git" ]]; then
    echo "site repo is not a normal clone (missing .git directory): $repo_phys" >&2
    exit 1
  fi
  toplevel="$(git -C "$repo_phys" rev-parse --show-toplevel)"
  toplevel="$(cd "$toplevel" && pwd -P)"
  if [[ "$toplevel" != "$repo_phys" ]]; then
    echo "refusing to modify $repo_phys: git toplevel is $toplevel" >&2
    exit 1
  fi

  git -C "$repo_phys" remote set-url origin "$remote"
  echo "fetching origin/site"
  if ! git -C "$repo_phys" fetch --depth 1 origin site; then
    echo "failed to fetch branch site" >&2
    exit 1
  fi
  git -C "$repo_phys" checkout -f -B site origin/site
  git -C "$repo_phys" reset --hard origin/site

  # The branch holds only the page. Drop every other worktree entry.
  find "$repo_phys" -mindepth 1 -maxdepth 1 ! -name '.git' -exec rm -rf {} +
  cp -f -- "$site/index.html" "$repo_phys/index.html"
  assert_publishable_index "$repo_phys/index.html" "$version"
  git -C "$repo_phys" add -A
  assert_only_index_html "$repo_phys"

  if git -C "$repo_phys" diff --cached --quiet; then
    echo "site unchanged; skipping commit"
    exit 0
  fi

  stamp="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  GIT_AUTHOR_NAME="$name" \
  GIT_AUTHOR_EMAIL="$email" \
  GIT_COMMITTER_NAME="$name" \
  GIT_COMMITTER_EMAIL="$email" \
  git -C "$repo_phys" \
    -c user.name="$name" \
    -c user.email="$email" \
    commit --no-gpg-sign -m "Site update $stamp"

  echo "pushing branch site"
  if ! git -C "$repo_phys" push origin site; then
    echo "push to branch site failed (refusing to force-push)" >&2
    exit 1
  fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  deploy_main "$@"
fi
