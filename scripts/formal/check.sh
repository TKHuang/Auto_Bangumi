#!/usr/bin/env bash
# Model-check the TLA+ models under .claude/skills/*/model/.
#
#   scripts/formal/check.sh                       every model
#   scripts/formal/check.sh bangumi-lifecycle     one skill's models (model/, model-*/)
#   scripts/formal/check.sh path/to/model [Rule]  one model dir, optionally one rule
#   scripts/formal/check.sh --changed [base]      the models your change touches: the
#                                                 work tree against base (default HEAD)
#   scripts/formal/check.sh --list [base]         name those models, run nothing
#
# Each model dir's covers.txt lists the files it models, one path or glob from
# the repo root per line; --changed runs a model when one of them, or its .tla,
# .cfg or .expected files, changed.
#
# Each model dir holds one <Name>.tla and one or more configs <Cfg>.cfg
# (CONSTANTS, INIT/NEXT, optional CONSTRAINT; no INVARIANT lines), each with
# <Cfg>.expected: one line per rule, "<Invariant> pass" or "<Invariant> fail".
# TLC runs once per rule and config, so a rule that breaks never hides another.
# The script exits 0 only when every rule ends as expected. On a difference it
# prints TLC's trace.
# Needs Java 11 or later, and TLC opens a local socket. The statechart skill
# reads a model's chart/*.cfg and view.mjs.
set -euo pipefail

TLC_VERSION=v1.7.4
TLC_SHA256=936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88
TLC_JAR=${TLA2TOOLS:-$HOME/.cache/tlaplus/$TLC_VERSION/tla2tools.jar}
JAVA=${JAVA:-java}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)

ensure_tlc() {
  if [ ! -f "$TLC_JAR" ]; then
    mkdir -p "$(dirname "$TLC_JAR")"
    curl -sSLf -o "$TLC_JAR.part" \
      "https://github.com/tlaplus/tlaplus/releases/download/$TLC_VERSION/tla2tools.jar"
    mv "$TLC_JAR.part" "$TLC_JAR"
  fi
  if [ -z "${TLA2TOOLS:-}" ]; then
    echo "$TLC_SHA256  $TLC_JAR" | shasum -a 256 -c - >/dev/null
  fi
}

covered_files() {
  sed -e 's/#.*//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' "$1/covers.txt" | grep -v '^$'
}

# The model dirs that cover a file changed since $1 (tracked or new).
changed_models() {
  local changed dir own pattern file
  changed=$(cd "$ROOT" && git diff --name-only "$1" -- &&
    git ls-files --others --exclude-standard) || return 1
  for dir in "$ROOT"/.claude/skills/*/model "$ROOT"/.claude/skills/*/model-*; do
    [ -d "$dir" ] || continue
    own=${dir#"$ROOT"/}
    while IFS= read -r pattern; do
      while IFS= read -r file; do
        # shellcheck disable=SC2254  # the pattern is a glob on purpose
        case $file in $pattern) echo "$dir"; continue 3 ;; esac
      done <<<"$changed"
    done < <(covered_files "$dir"; printf '%s\n' "$own/*.tla" "$own/*.cfg" "$own/*.expected")
  done
}

check_model() {
  local dir=$1 only=${2:-}
  local spec cfg name tmp status=0 cfgname
  spec=$(ls "$dir"/*.tla | head -1)
  name=$(basename "$spec" .tla)
  tmp=$(mktemp -d)
  cp "$dir"/*.tla "$tmp/"
  for cfg in "$dir"/*.cfg; do
  cfgname=$(basename "$cfg" .cfg)
  echo "== $name with $cfgname.cfg ($dir)"
  while read -r rule want; do
    [ -z "$rule" ] && continue
    case $rule in \#*) continue ;; esac
    [ -n "$only" ] && [ "$rule" != "$only" ] && continue
    { cat "$cfg"; echo; echo "INVARIANT $rule"; } > "$tmp/run.cfg"
    local out got
    out=$(cd "$tmp" && "$JAVA" -XX:+UseParallelGC -cp "$TLC_JAR" tlc2.TLC \
      -config run.cfg -deadlock -workers "${TLC_WORKERS:-auto}" -metadir "$tmp/states" \
      -cleanup "$name.tla" 2>&1) || true
    if grep -q "is violated" <<<"$out"; then
      got=fail
    elif grep -q "No error has been found" <<<"$out"; then
      got=pass
    else
      echo "  $rule: TLC did not finish"
      echo "$out" | tail -30
      status=1
      continue
    fi
    local states
    states=$(grep -Eo '[0-9,]+ distinct states found' <<<"$out" | tail -1 || true)
    if [ "$got" = "$want" ]; then
      echo "  $rule: $got (expected) ${states:+- $states}"
    else
      echo "  $rule: $got, expected $want ${states:+- $states}"
      echo "$out" | sed -n '/is violated/,/^Finished\|states generated/p'
      echo "  A new failure is a bug until a replay against the real code shows otherwise."
      echo "  Never weaken a rule; change $cfgname.expected only for a result you replayed."
      status=1
    fi
  done < "$dir/$cfgname.expected"
  done
  rm -rf "$tmp"
  return $status
}

case ${1:-} in --changed | --list)
  models=$(changed_models "${2:-HEAD}")
  if [ -z "$models" ]; then
    echo "no model covers a file changed since ${2:-HEAD}"
    exit 0
  fi
  if [ "$1" = --list ]; then
    echo "$models" | sed "s|^$ROOT/||"
    exit 0
  fi
  ensure_tlc
  overall=0
  while IFS= read -r dir; do
    check_model "$dir" || overall=1
  done <<<"$models"
  exit $overall
  ;;
esac

ensure_tlc

if [ $# -eq 0 ]; then
  overall=0
  for dir in "$ROOT"/.claude/skills/*/model "$ROOT"/.claude/skills/*/model-*; do
    [ -d "$dir" ] || continue
    check_model "$dir" || overall=1
  done
  exit $overall
fi

target=$1
if [ -d "$ROOT/.claude/skills/$target/model" ]; then
  overall=0
  for dir in "$ROOT/.claude/skills/$target"/model "$ROOT/.claude/skills/$target"/model-*; do
    [ -d "$dir" ] || continue
    check_model "$dir" "${2:-}" || overall=1
  done
  exit $overall
fi
check_model "$target" "${2:-}"
