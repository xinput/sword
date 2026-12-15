#!/usr/bin/env bash
# Build Markdown release notes, grouped by category, from the commits since
# the last v* tag. Categories follow Conventional Commit types:
#   feat -> Features, fix -> Fixes, perf -> Performance, docs -> Documentation,
#   any other type (chore, ci, build, refactor, test, deps, ...) -> Maintenance,
#   subjects without a type -> Other changes.
# Commits merged through a pull request get its number, e.g. "(#42)".
# Version bump commits from the release bot are left out.
#
# Usage: release-notes.sh <output-file> [first-release-text]
#   first-release-text: written instead of the full history when no v* tag
#   exists yet (for example in a fork that carries upstream history).
set -euo pipefail

out="${1:?usage: release-notes.sh <output-file> [first-release-text]}"
first_release_text="${2:-}"

prev_tag=$(git describe --tags --abbrev=0 --match 'v*' 2>/dev/null || true)
if [ -z "$prev_tag" ] && [ -n "$first_release_text" ]; then
  printf '%s\n' "$first_release_text" > "$out"
  exit 0
fi
range="${prev_tag:+${prev_tag}..}HEAD"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

add_entry() { # <subject> [pr-number]
  local subject=$1 pr=${2:-} type scope bang desc section
  case "$subject" in
    "chore: bump version"* | "Merge "*) return 0 ;;
  esac
  local re='^([A-Za-z]+)(\(([^)]*)\))?(!)?:[[:space:]]*(.+)$'
  if [[ $subject =~ $re ]]; then
    type=${BASH_REMATCH[1],,}
    scope=${BASH_REMATCH[3]}
    bang=${BASH_REMATCH[4]}
    desc=${BASH_REMATCH[5]}
  else
    type=other scope="" bang="" desc=$subject
  fi
  case "$type" in
    feat) section=1 ;;
    fix) section=2 ;;
    perf) section=3 ;;
    docs) section=4 ;;
    other) section=6 ;;
    *) section=5 ;;
  esac
  # A squash-merged subject already ends in "(#N)".
  [[ $desc =~ \(#[0-9]+\)$ ]] && pr=""
  printf -- '- %s%s%s%s\n' \
    "${bang:+**Breaking:** }" "${scope:+**${scope}:** }" "${desc^}" "${pr:+ (#${pr})}" \
    >> "$tmp/$section"
}

# Walk main's own history oldest first. A merge commit stands for a pull
# request: its commits are listed with the PR number.
while read -r sha p1 p2 _; do
  subject=$(git log -1 --format=%s "$sha")
  if [ -n "${p2:-}" ]; then
    pr=""
    [[ $subject =~ ^Merge\ pull\ request\ \#([0-9]+) ]] && pr=${BASH_REMATCH[1]}
    while IFS= read -r s; do
      add_entry "$s" "$pr"
    done < <(git log --reverse --no-merges --format=%s "$p1..$p2")
  else
    add_entry "$subject"
  fi
done < <(git log --reverse --first-parent --format='%H %P' "$range")

titles=([1]="Features" [2]="Fixes" [3]="Performance" [4]="Documentation" [5]="Maintenance" [6]="Other changes")
notes="$tmp/notes.md"
: > "$notes"
for i in 1 2 3 4 5 6; do
  [ -s "$tmp/$i" ] || continue
  if [ -s "$notes" ]; then echo >> "$notes"; fi
  { echo "### ${titles[$i]}"; echo; awk '!seen[$0]++' "$tmp/$i"; } >> "$notes"
done
[ -s "$notes" ] || echo "No user-facing changes." > "$notes"
cat "$notes" > "$out"
