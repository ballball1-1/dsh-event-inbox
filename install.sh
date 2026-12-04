#!/bin/sh
# Install or upgrade a pinned public GitHub commit of dsh-event-inbox
# into a dedicated, isolated DSH SDK profile (never touches user's DSH_HOME).
set -eu
umask 077

die() { printf '%s\n' "$*" >&2; exit 1; }

[ "$#" -ge 1 ] && [ "$#" -le 2 ] ||
  die 'Usage: sh install.sh <40-char lowercase GitHub commit SHA> [install directory]'

revision=$1
case "$revision" in
  *[!0-9a-f]*) die 'Use a full 40-character lowercase GitHub commit SHA.' ;;
esac
[ "${#revision}" -eq 40 ] || die 'Use a full 40-character lowercase GitHub commit SHA.'

root=${2:-"./dsh-event-inbox-$revision"}
case "$root" in
  /*) ;;
  *) root="$PWD/$root" ;;
esac

dsh=${DSH_BIN:-dsh}
for tool in "$dsh" node pnpm python3 git; do
  command -v "$tool" >/dev/null 2>&1 || die "Missing prerequisite: $tool"
done

node -e '
const [major, minor, patch] = process.versions.node.split(".").map(Number);
if (major !== 24 || minor < 22 || (minor === 22 && patch < 3)) process.exit(1);
' || die 'Use Node 24.22.3 or newer in the Node 24 series.'

python3 -c 'import sqlite3, sys; sys.exit(sys.version_info < (3, 9))' ||
  die 'Use Python 3.9+ with SQLite support.'

repo=${DSH_EVENT_INBOX_REPO:-ballball1-1/dsh-event-inbox}
case "$repo" in
  *[!A-Za-z0-9_./-]*|""|*/*/*) die "Invalid repository slug: $repo" ;;
  */*) ;;
  *) die "Invalid repository slug: $repo" ;;
esac

profile=event-inbox
home="$root/dsh-home"
profile_dir="$home/profiles/$profile"
package="$profile_dir/node_modules/dsh-event-inbox"
marker="$root/installed-commit"
in_progress="$root/.installing"
backup_dir=""

version=$(DSH_HOME="$home" DSH_TELEMETRY_DISABLED=1 "$dsh" --version)
python3 -c '
import re, sys

def parse_semver(text):
    m = re.fullmatch(
        r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
        r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
        r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
        text.strip(),
    )
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = None
    if m.group(4) is not None:
        pre = []
        for part in m.group(4).split("."):
            if part.isdigit():
                if len(part) > 1 and part.startswith("0"):
                    return None
                pre.append((0, int(part)))
            else:
                pre.append((1, part))
    return major, minor, patch, pre

def cmp_pre(a, b):
    if a is None and b is None:
        return 0
    if a is None:
        return 1
    if b is None:
        return -1
    for x, y in zip(a, b):
        if x != y:
            return -1 if x < y else 1
    return -1 if len(a) < len(b) else (1 if len(a) > len(b) else 0)

parsed = parse_semver(sys.argv[1])
if not parsed:
    sys.exit(1)
major, minor, patch, pre = parsed
min_pre = [(1, "alpha"), (0, 3)]
if major != 0 or minor != 2 or patch < 3:
    sys.exit(1)
if patch == 3 and cmp_pre(pre, min_pre) < 0:
    sys.exit(1)
' "$version" ||
  die "Expected DSH matching >=0.2.3-alpha.3 <0.3.0-0 (verified: 0.2.3-alpha.3); got $version."
if [ "$version" != "0.2.3-alpha.3" ]; then
  printf 'Notice: DSH %s is within declared compatibility range (>=0.2.3-alpha.3 <0.3.0-0); verified host version is 0.2.3-alpha.3.\n' \
    "$version" >&2
fi

verify_installed() {
  python3 -c '
import json, sys
from pathlib import Path
manifest = Path(sys.argv[1])
patch = Path(sys.argv[2])
pkg_json = Path(sys.argv[3])
inbox = Path(sys.argv[4])
data = json.loads(manifest.read_text(encoding="utf-8"))
bundles = data.get("dsh", {}).get("profile", {}).get("bundles", [])
assert "dsh-event-inbox" in bundles, f"dsh-event-inbox missing from bundles: {bundles}"
assert patch.is_file(), f"Missing bundle patch: {patch}"
assert pkg_json.is_file(), f"Missing bundle package.json: {pkg_json}"
assert inbox.is_file(), f"Missing standalone inbox.py: {inbox}"
' "$profile_dir/package.json" "$package/cordis.patch.yml" "$package/package.json" "$package/bundle/inbox.py"
}

mode=fresh
prev_revision=""
if [ -e "$root" ] || [ -L "$root" ]; then
  [ ! -L "$root" ] && [ -d "$root" ] ||
    die "Target exists and is not a regular directory: $root. Existing path was preserved."
  if [ -f "$marker" ] && [ -f "$profile_dir/package.json" ]; then
    prev_revision=$(cat "$marker")
    case "$prev_revision" in
      *[!0-9a-f]*) die "Unrecognized install marker in $root. Existing data was preserved." ;;
    esac
    [ "${#prev_revision}" -eq 40 ] ||
      die "Unrecognized install marker in $root. Existing data was preserved."
    if [ "$prev_revision" = "$revision" ] && verify_installed >/dev/null 2>&1; then
      printf 'Already installed: %s\nDSH_HOME=%s\nProfile=%s\nBundle=%s\nData=%s\n' \
        "$revision" "$home" "$profile" "$package" "$root/data"
      exit 0
    fi
    mode=upgrade
  elif [ -f "$in_progress" ] && [ ! -e "$marker" ] && [ ! -e "$root/data" ]; then
    printf 'Recovering incomplete installation at %s\n' "$root" >&2
    mode=recover
  else
    die "Directory already exists and is not a managed dsh-event-inbox install: $root. Choose a new directory; existing data was preserved."
  fi
fi

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    if [ "$mode" = "upgrade" ] && [ -n "$backup_dir" ] && [ -d "$backup_dir" ]; then
      if [ -f "$backup_dir/package.json" ]; then
        cp -p -- "$backup_dir/package.json" "$profile_dir/package.json" || true
      fi
      if [ -f "$backup_dir/pnpm-lock.yaml" ]; then
        cp -p -- "$backup_dir/pnpm-lock.yaml" "$profile_dir/pnpm-lock.yaml" || true
      fi
      if ! verify_installed >/dev/null 2>&1; then
        "$dsh" plugin --profile "$profile" install --offline --ignore-scripts \
          --store-dir "$root/pnpm-store" >/dev/null 2>&1 || true
      fi
      rm -rf -- "$backup_dir" || true
      printf 'Upgrade failed; previous installation (%s) and user data in %s were preserved.\n' \
        "$prev_revision" "$root" >&2
    else
      printf 'Incomplete installation kept at %s for diagnostics. Re-run with the same directory to recover, or choose a new directory.\n' \
        "$root" >&2
    fi
  else
    if [ -n "$backup_dir" ] && [ -d "$backup_dir" ]; then
      rm -rf -- "$backup_dir" || true
    fi
  fi
}
trap cleanup EXIT

export DSH_HOME="$home" DSH_AGENTS_HOME="$root/agents"
export DSH_TELEMETRY_DISABLED=1 DSH_PRIMARY_RUNTIME=''
export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
unset DSH_INBOX_PORT DSH_INBOX_SESSION_ID DSH_INBOX_SCHEDULE_ID WAKE_TOKEN AGENT_TOKEN WEBHOOK_SECRET GITHUB_READ_TOKEN GITHUB_WRITE_TOKEN

if [ "$mode" = "fresh" ]; then
  mkdir -- "$root"
  : > "$in_progress"
  "$dsh" --profile "$profile" --from-default-profile sdk --dump-config > "$root/sdk-config.txt"
elif [ "$mode" = "recover" ]; then
  : > "$in_progress"
  "$dsh" --profile "$profile" --from-default-profile sdk --dump-config > "$root/sdk-config.txt"
else
  backup_dir="$root/.upgrade-backup.$$"
  mkdir -- "$backup_dir"
  cp -p -- "$profile_dir/package.json" "$backup_dir/package.json"
  if [ -f "$profile_dir/pnpm-lock.yaml" ]; then
    cp -p -- "$profile_dir/pnpm-lock.yaml" "$backup_dir/pnpm-lock.yaml"
  fi
fi

"$dsh" plugin --profile "$profile" add "github:$repo#$revision" \
  --ignore-scripts --store-dir "$root/pnpm-store"
"$dsh" --profile "$profile" --dump-config > "$root/bundle-config.txt"
verify_installed

mkdir -p -- "$root/data"
printf '%s\n' "$revision" > "$root/installed-commit.new"
mv -- "$root/installed-commit.new" "$marker"
rm -f -- "$in_progress"

if [ "$mode" = "upgrade" ]; then
  printf 'Upgraded: %s -> %s\nDSH_HOME=%s\nProfile=%s\nBundle=%s\nData=%s\n' \
    "$prev_revision" "$revision" "$home" "$profile" "$package" "$root/data"
else
  printf 'Installed: %s\nDSH_HOME=%s\nProfile=%s\nBundle=%s\nData=%s\n' \
    "$revision" "$home" "$profile" "$package" "$root/data"
fi
