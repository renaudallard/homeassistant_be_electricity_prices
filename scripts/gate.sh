#!/usr/bin/env bash
# Run the push gate against a SNAPSHOT of HEAD, not against the working tree.
#
# The gate is the thing that protects a push. Run in place, it reads the files
# it is checking while they are still being edited: two runs were voided that
# way on 2026-09-17, one by a test file changing under pytest and one by a
# commit shifting the lines an inspect-based test reads. Both looked green
# until the next run disagreed.
#
# So the checks run in a throwaway git worktree of HEAD. Editing the real tree
# while this runs cannot reach it, and what is verified is exactly what a push
# would publish: commits, never uncommitted work. Commit first, then gate.
#
# Every check starts at once. pytest spreads over all the cores; the others
# run on one core each, and one after the other they left three of a Pi's
# four idle for four minutes. When GATE_REMOTE names a host that answers,
# pytest runs there instead, on the same snapshot shipped with git archive,
# while the rest runs here: with an eight-thread Mac, about 6 minutes against
# 13 on a Pi alone. Unset, everything runs here. The remote needs a venv at
# ~/be_gate/.venv, refreshed here with uv whenever requirements-dev.txt moves,
# keeps the floor in ~/be_gate/floor, and needs GNU date first in its PATH
# for the CI issue script's tests. A remote
# that cannot be reached, or drops mid-run, costs a local pytest, never a
# gate result; on a Mac the suite runs under caffeinate so the machine does
# not sleep under it.
#
# pytest is given PYTEST_LIMIT seconds, on the remote host by a timeout run
# there, so a hung suite is stopped where it runs and fails the gate rather
# than holding it for good. The remote needs GNU timeout in its PATH too.
#
# The integration's own requirements are brought to the newest the manifest
# allows before the checks start, and the suite runs on them and again on
# their floor, kept in tmp/floor, as test.yml's two matrix jobs do
# (scripts/gate_pytest.sh). Its third job, test-current-ha, which runs the
# suite on a current Home Assistant, is not run here.
#
# Usage: scripts/gate.sh [pytest args...]
#   scripts/gate.sh                     the whole suite, as test.yml runs it
#   scripts/gate.sh tests/test_ebem.py  one file, for a quick pass
#
# The interpreter, the workflow linter and the pytest plugins come from the
# real tree: the worktree holds the repository's tracked files and nothing
# else, so .venv and tmp/actionlint are addressed absolutely.
set -u

ROOT=$(git rev-parse --show-toplevel) || exit 1
cd "$ROOT" || exit 1
PYTHON="$ROOT/.venv/bin/python"
ACTIONLINT="$ROOT/tmp/actionlint"
# HEAD read once: another session may commit in this checkout while the
# gate starts, and the worktree and the remote snapshot read it seconds
# apart, so each names the commit instead.
FULL_SHA=$(git rev-parse HEAD) || exit 1
SHA=$(git rev-parse --short "$FULL_SHA")
WORKTREE="$ROOT/tmp/gate/$SHA.$$"
LOGS="$ROOT/tmp/gate/$SHA.$$.logs"
REMOTE=${GATE_REMOTE-}
REMOTE_DIR="be_gate/gate-$SHA.$$"
# The keepalive notices a remote that went away without closing the
# connection, a Mac put to sleep for one, within about 15 s; without it ssh
# waits on the dead peer and the local fallback never starts. Kept short
# because every second of it comes off what the remote saves.
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=5
  -o ServerAliveCountMax=3)
# The suite's two runs take about ten minutes on the runner and forty on a
# Raspberry Pi with an empty text cache: more than twice that is a hang, not
# a slow run. A test that hangs in its teardown outlives its own pytest
# timeout. KILL follows TERM after 30 s.
PYTEST_LIMIT=5400
BOUND=(timeout -k 30 "$PYTEST_LIMIT")
shipped=""
names=()
pids=()

[ -x "$PYTHON" ] || { echo "no interpreter at $PYTHON" >&2; exit 1; }

cleanup() {
  cd "$ROOT" || return
  git worktree remove --force "$WORKTREE" >/dev/null 2>&1
  rm -rf "$LOGS"
  [ -n "$shipped" ] && "${SSH[@]}" "$REMOTE" "rm -rf $REMOTE_DIR" >/dev/null 2>&1
}
# An interrupt stops the checks and the gate. Trapped like EXIT, cleanup ran
# and the script carried on: it waited for every check, which run in the
# background and so ignore SIGINT, then reported each one FAILED from logs
# cleanup had removed. The checks are stopped here, since nothing else
# would, and the exit runs cleanup once.
trap cleanup EXIT
trap 'kill -TERM "${pids[@]}" 2>/dev/null; exit 130' INT TERM

mkdir -p "$LOGS"
git worktree add --detach --quiet "$WORKTREE" "$FULL_SHA" || exit 1
echo "gating $SHA in $WORKTREE"

# The local checks run on whatever the venv holds, and a pin moved in
# requirements-dev.txt without the venv following passed here on versions
# CI no longer runs. pip reads the file, as it does in CI, in a dry run
# that may look nothing up: it fails on a requirement the venv does not
# meet, and its report lists anything it would still install. A copy of
# pip's reading of the file kept missing cases pip itself handles. pip runs
# without the PIP_ variables and config files of whoever runs the gate:
# one naming another interpreter, or no dependencies, turned a refusal
# into a pass, and --isolated does not keep them out.
stale=""
if (
  for v in $(compgen -e | grep '^PIP_'); do unset "$v"; done
  PIP_CONFIG_FILE=/dev/null exec "$PYTHON" -m pip install --dry-run \
    --no-index --quiet --report "$LOGS/pins.json" \
    -r "$WORKTREE/requirements-dev.txt"
) > "$LOGS/pins.log" 2>&1; then
  stale=$("$PYTHON" -c 'import json, sys
for item in json.load(open(sys.argv[1]))["install"]:
    print("would install", item["metadata"]["name"], item["metadata"]["version"])' \
    "$LOGS/pins.json" 2>&1) || stale="pip's report could not be read: $stale"
else
  stale=$(cat "$LOGS/pins.log")
  [ -n "$stale" ] || stale="pip failed and said nothing"
fi
if [ -n "$stale" ]; then
  echo "the venv at $ROOT/.venv does not hold what requirements-dev.txt asks for:"
  echo "$stale" | sed 's/^/   /'
  exit 1
fi

# The integration's requirements as a new installation gets them, here too:
# the type checks below read their types.
( cd "$WORKTREE" && scripts/install_requirements.sh newest "$PYTHON" --quiet ) ||
  { echo "could not install the newest requirements" >&2; exit 1; }

# Ship the snapshot and bring the remote venv in step with the pins; the
# integration's own requirements are installed by gate_pytest.sh. Any
# failure leaves pytest local.
remote_ready() {
  [ -n "$REMOTE" ] || return 1
  "${SSH[@]}" "$REMOTE" "test -x be_gate/.venv/bin/python" 2>/dev/null || return 1
  git archive "$FULL_SHA" |
    "${SSH[@]}" "$REMOTE" "mkdir -p $REMOTE_DIR && tar -xf - -C $REMOTE_DIR" ||
    return 1
  shipped=1
  local want have
  want=$(sha256sum "$WORKTREE/requirements-dev.txt" | cut -d' ' -f1)
  have=$("${SSH[@]}" "$REMOTE" "cat be_gate/.venv/requirements.sha256" 2>/dev/null)
  [ "$want" = "$have" ] && return 0
  echo "refreshing the $REMOTE venv from requirements-dev.txt"
  "${SSH[@]}" "$REMOTE" "~/.local/bin/uv pip install -q \
    --python be_gate/.venv/bin/python -r $REMOTE_DIR/requirements-dev.txt &&
    echo $want > be_gate/.venv/requirements.sha256"
}

# Start one check in the background, its output in LOGS under its position.
start() {
  local n=${#names[@]}
  names+=("$1")
  shift
  # exec, so the pid kept is the check's own and the trap can stop it.
  ( cd "$WORKTREE" && exec "$@" ) > "$LOGS/$n.log" 2>&1 &
  pids+=($!)
}

# The suite on the newest requirements and on their floor
# (scripts/gate_pytest.sh), the floor kept beside the venv.
PYTEST_ARGS=("${@:-tests/}")
FLOOR="$ROOT/tmp/floor"
# The text read out of the fixture PDFs, kept across runs (fixture_text in
# tests/__init__.py). Each gate runs in a worktree it then deletes, so point
# the suite at a directory that outlives it: the main checkout's tmp/ here,
# beside the venv on the remote.
export BE_FIXTURE_TEXT_CACHE="$ROOT/tmp/fixture_text"
if remote_ready; then
  where="$REMOTE"
  remote_pytest="${BOUND[*]} scripts/gate_pytest.sh ../.venv/bin/python ../floor $(printf '%q ' "${PYTEST_ARGS[@]}")-q -n auto --dist loadfile"
  # caffeinate keeps a Mac awake for as long as the suite runs. -i alone is
  # not enough: with its screen off the Mac only half-wakes for the ssh
  # connection, and from there it went back to sleep 45 s later with pytest
  # running. -s holds even that on mains power, -i covers the battery;
  # a remote without it runs the suite plainly.
  start "pytest (on $REMOTE)" "${SSH[@]}" -n "$REMOTE" \
    "cd $REMOTE_DIR && export BE_FIXTURE_TEXT_CACHE=\$HOME/be_gate/fixture_text && { command -v caffeinate >/dev/null && exec caffeinate -s -i $remote_pytest; exec $remote_pytest; }"
else
  where=local
  start "pytest" "${BOUND[@]}" scripts/gate_pytest.sh "$PYTHON" "$FLOOR" \
    "${PYTEST_ARGS[@]}" -q -n auto --dist loadfile
fi
echo "pytest runs on $where"
echo

start "ruff check"  "$PYTHON" -m ruff check .
start "ruff format" "$PYTHON" -m ruff format --check .
# One cache each: two mypy processes writing one cache can corrupt it.
start "mypy strict" "$PYTHON" -m mypy --cache-dir .mypy_cache_strict \
  --strict custom_components/be_electricity_prices
start "mypy all"    "$PYTHON" -m mypy --cache-dir .mypy_cache_all \
  custom_components/ tests/ scripts/
start "doc refs"    "$PYTHON" scripts/doc_ref_check.py
if [ -x "$ACTIONLINT" ]; then
  # Globbed, not listed: a seventh workflow should not be able to slip past
  # this by not being named. Expanded inside the worktree, which holds the
  # same tracked files.
  start "actionlint" bash -c "\"$ACTIONLINT\" .github/workflows/*.yml"
else
  echo "== actionlint"
  echo "   skipped: no binary at $ACTIONLINT"
  echo
fi

failed=""
# pytest started first and is reported last, after the quick checks.
order=("${!names[@]}")
order=("${order[@]:1}" 0)
for n in "${order[@]}"; do
  wait "${pids[$n]}"
  rc=$?
  name=${names[$n]}
  if [ "$rc" -eq 255 ] && [ "$where" != local ] && [ "$n" -eq 0 ]; then
    # ssh's own failure, not the suite's: rerun it here.
    echo "== $name"
    cat "$LOGS/$n.log"
    echo "   lost $REMOTE, rerunning pytest locally"
    name="pytest"
    ( cd "$WORKTREE" && "${BOUND[@]}" scripts/gate_pytest.sh "$PYTHON" "$FLOOR" \
      "${PYTEST_ARGS[@]}" -q -n auto --dist loadfile ) > "$LOGS/$n.log" 2>&1
    rc=$?
  fi
  echo "== $name"
  cat "$LOGS/$n.log"
  if [ "$n" -eq 0 ] && { [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; }; then
    echo "   stopped after $PYTEST_LIMIT s: pytest hung or ran far too long"
  fi
  if [ "$rc" -eq 0 ]; then
    echo "   ok"
  else
    echo "   FAILED"
    failed="$failed ${name// /-}"
  fi
  echo
done
if [ -n "$failed" ]; then
  echo "GATE FAILED:$failed"
  exit 1
fi
echo "gate passed on $SHA"
