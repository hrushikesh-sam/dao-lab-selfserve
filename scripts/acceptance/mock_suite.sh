#!/usr/bin/env bash
# mock_suite.sh - the design v1.1 section 10.1 acceptance groups, as lists of test files
# (B-114-tools). No board and no API: these are the repo's own tests.
#
#   scripts/acceptance/mock_suite.sh [--venv DIR]... [--logs DIR]   run every group, print a table
#   scripts/acceptance/mock_suite.sh --list                         print "<group> <file>" lines
#
# Default venvs: ./.venv (ansible-core 2.21) and ./.venv-220 (2.20). Each run has its own venv's
# ansible pinned: <venv>/bin first on PATH, and DAOLAB_TEST_ANSIBLE_PLAYBOOK. Full output goes
# to --logs (default: a new temp dir). Exit 0 only if every group passed on every venv.
#
# A NEW TEST FILE MUST BE ADDED TO A GROUP BELOW: tests/test_acceptance_tools.py fails otherwise.
set -u
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit 2

GROUPS_ORDER="challenge ticket save restore tripwire lifecycle dashboard platform"

files_of() {
  case $1 in
    challenge) echo "
      tests/test_challenges.py
      tests/test_api_challenges.py" ;;
    # ticket and secret rules, F-5-1 included
    ticket) echo "
      tests/test_tickets.py
      tests/test_hostcheck.py
      tests/test_api_startup.py
      tests/test_runner_secret.py
      tests/test_runner_access_password.py
      tests/test_secret_env_rule.py
      tests/test_secret_env_scrub.py" ;;
    # the save, and legacy / opt-out
    save) echo "
      tests/dpu/test_capture.py
      tests/dpu/test_wipe.py
      tests/test_snapshots.py
      tests/test_runner_snapshot.py
      tests/test_engine_snapshot.py
      tests/test_playbooks_snapshot.py" ;;
    # the restore, and the device profile it replays
    restore) echo "
      tests/dpu/test_restore.py
      tests/dpu/test_profile.py
      tests/test_dputransport.py
      tests/test_engine_restore.py
      tests/test_api_restore.py
      tests/test_cli_restore.py
      tests/test_playbooks_restore.py
      tests/test_playbooks_profile.py
      tests/test_engine_replay.py
      tests/test_profile_e2e.py" ;;
    # test_force_clean.py is older than Phase 8; it has the skip_verify refusals (B-109bc)
    tripwire) echo "
      tests/dpu/test_tripwire.py
      tests/test_tripwire.py
      tests/test_engine_tripwire.py
      tests/test_playbooks_tripwire.py
      tests/test_playbooks_cleanup_residue.py
      tests/test_force_clean.py" ;;
    # keys, approvals, lost-key reset, schema, retention, snapshots, the 30-user capacity test
    lifecycle) echo "
      tests/test_agecli.py
      tests/test_keys.py
      tests/test_api_keys.py
      tests/test_cli_keys.py
      tests/test_rotation.py
      tests/test_cli_rotation.py
      tests/test_approvals.py
      tests/test_migration_14.py
      tests/test_migrations_guard.py
      tests/test_snapshot_holds.py
      tests/test_api_snapshots.py
      tests/test_api_booking_snapshots.py
      tests/test_engine_wiring.py
      tests/test_engine_wiring2.py
      tests/test_acceptance_capacity.py" ;;
    dashboard) echo "
      tests/test_dashboard_lint.py
      tests/test_dashboard_xss.py
      tests/test_dashboard_views.py" ;;
    # floors and pins, P-0, row 25 (P-0c/P-0d), C-1, ml-tvm, the docs and these tools
    platform) echo "
      tests/test_platform_floor.py
      tests/test_age_install.py
      tests/test_age_pin.py
      tests/test_pubkey_strict.py
      tests/test_catalog_template_guard.py
      tests/test_orphans_canary.py
      tests/test_vm_ids.py
      tests/test_vm_names_review.py
      tests/test_vm_names_strict.py
      tests/test_runner_path_fakes.py
      tests/test_ml_tvm.py
      tests/test_docs_references.py
      tests/test_docs_parity.py
      tests/test_acceptance_tools.py" ;;
  esac
}

usage() { echo "usage: $0 [--venv DIR]... [--logs DIR] | --list" >&2; exit 2; }

venvs=() logs=""
while [ $# -gt 0 ]; do
  case $1 in
    --list)
      for g in $GROUPS_ORDER; do for f in $(files_of "$g"); do echo "$g $f"; done; done
      exit 0 ;;
    --venv) [ $# -ge 2 ] || usage; venvs+=("${2%/}"); shift 2 ;;
    --logs) [ $# -ge 2 ] || usage; logs=$2; shift 2 ;;
    *) usage ;;
  esac
done
[ ${#venvs[@]} -gt 0 ] || venvs=(.venv .venv-220)
if [ -n "$logs" ]; then mkdir -p "$logs" || exit 2
else logs=$(mktemp -d) || exit 2; fi

paths=()
for v in "${venvs[@]}"; do
  if [ ! -x "$v/bin/python" ] || [ ! -x "$v/bin/ansible-playbook" ]; then
    echo "no venv with python and ansible-playbook: $v" >&2
    exit 2
  fi
  p=$(cd "$v" && pwd) || exit 2
  paths+=("$p")
  echo "venv $v: $("$p/bin/python" --version 2>&1), $("$p/bin/ansible-playbook" --version 2>/dev/null | head -1)"
done
echo "logs: $logs"
echo

# the number before a word in pytest's summary line ("1 failed, 2 passed, 1 error in 0.10s")
count() {
  local n
  n=$(printf '%s\n' "$1" | grep -oE "[0-9]+ $2" | head -1 | grep -oE '^[0-9]+')
  echo "${n:-0}"
}

bad=0
fmt="%-10s %-24s %7s %7s %8s  %s\n"
# shellcheck disable=SC2059
printf "$fmt" group venv passed failed skipped result
for g in $GROUPS_ORDER; do
  for i in "${!paths[@]}"; do
    v=${paths[$i]}
    log="$logs/$g-$i.txt"
    # shellcheck disable=SC2046
    PATH="$v/bin:$PATH" DAOLAB_TEST_ANSIBLE_PLAYBOOK="$v/bin/ansible-playbook" \
      "$v/bin/python" -m pytest -q -rsf -p no:cacheprovider $(files_of "$g") > "$log" 2>&1
    rc=$?
    summary=$(grep -E '(passed|failed|errors?|skipped|no tests ran).* in [0-9.]+s' "$log" | tail -1)
    passed=$(count "$summary" passed)
    failed=$(( $(count "$summary" failed) + $(count "$summary" error) ))
    skipped=$(count "$summary" skipped)
    result=ok
    if [ "$rc" -ne 0 ] || [ "$failed" -ne 0 ] || [ "$passed" -eq 0 ]; then
      result=FAIL
      bad=1
    fi
    # shellcheck disable=SC2059
    printf "$fmt" "$g" "${venvs[$i]}" "$passed" "$failed" "$skipped" "$result"
  done
done
echo
echo "capacity (30 users, in lifecycle): headroom and retention tested."
echo "quotas: not tested, they need B-108a. key rotation: no tests yet, it needs B-106b."
exit "$bad"
