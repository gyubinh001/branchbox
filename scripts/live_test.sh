#!/bin/bash
# End-to-end test of Branchbox against a real Virtax cluster.
# Needs: bb on PATH (pip install . from the repository root), jq, VIRTAX_API and VIRTAX_API_KEY.
set -uo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }
ok()   { echo "ok    $*"; }

command -v jq >/dev/null || fail "jq is required"
[ -n "${VIRTAX_API:-}" ] || fail "VIRTAX_API is not set"
[ -n "${VIRTAX_API_KEY:-}" ] || fail "VIRTAX_API_KEY is not set"

echo "== template"
bb template | sed 's/^/  /' || fail "template"

# Count boxes that were already there (a shared cluster may have some) so the
# final check only says this test cleaned up after itself.
BEFORE=$(bb --json ls | jq 'length') || fail "ls"

echo "== new box"
B=$(bb --json new live-test | jq -r .id) || fail "new"
[ -n "$B" ] && [ "$B" != "null" ] || fail "new returned no id"
ok "box $B"

cleanup() { bb destroy "$B" >/dev/null 2>&1 || true; }
trap cleanup EXIT

echo "== transactional run, success"
R=$(bb --json run "$B" -- sh -c 'echo hello > /tmp/live; cat /tmp/live')
[ "$(jq -r .exit_code <<<"$R")" = "0" ] || fail "run 1 exit $R"
[ "$(jq -r .rolled_back <<<"$R")" = "false" ] || fail "run 1 rolled back"
grep -q "hello" <(jq -r .output <<<"$R") || fail "run 1 output"
ok "run ok ($(jq -r '.timings | "capture=\(.capture_ms)ms exec=\(.exec_ms)ms total=\(.total_ms)ms"' <<<"$R"))"

echo "== transactional run, failure rolls back"
R=$(bb --json run "$B" -- sh -c 'rm /tmp/live; echo gone; exit 3')
[ "$(jq -r .exit_code <<<"$R")" = "3" ] || fail "run 2 exit code: $R"
[ "$(jq -r .rolled_back <<<"$R")" = "true" ] || fail "run 2 was not rolled back"
ok "rolled back ($(jq -r '.timings | "rollback=\(.rollback_ms)ms"' <<<"$R"))"

echo "== state after rollback"
R=$(bb --json run "$B" -- cat /tmp/live)
[ "$(jq -r .exit_code <<<"$R")" = "0" ] || fail "file lost after rollback: $R"
grep -q "hello" <(jq -r .output <<<"$R") || fail "file content wrong after rollback"
ok "/tmp/live survived the rollback"

echo "== snapshot"
SNAP=$(bb --json snapshot "$B" --label live-1 | jq -r .point.id) || fail "snapshot"
[ -n "$SNAP" ] && [ "$SNAP" != "null" ] || fail "snapshot returned no point"
ok "snapshot $SNAP"

echo "== fork a branch"
C=$(bb --json fork "$B" --name live-child | jq -r .id) || fail "fork"
[ -n "$C" ] && [ "$C" != "null" ] && [ "$C" != "$B" ] || fail "fork returned no child id"
PARENT=$(bb --json show "$C" | jq -r .parent)
[ "$PARENT" = "$B" ] || fail "child parent is $PARENT, not $B"
ok "child $C (parent $B)"
R=$(bb --json run "$C" -- cat /tmp/live)
grep -q "hello" <(jq -r .output <<<"$R") || fail "child did not inherit the parent state"
ok "child sees the parent's state"

echo "== sleep / wake"
ST=$(bb --json sleep "$B" | jq -r .state) || fail "sleep"
[ "$ST" = "asleep" ] || fail "sleep state $ST"
ST=$(bb --json wake "$B" | jq -r .state) || fail "wake"
[ "$ST" = "running" ] || fail "wake state $ST"
ok "sleep/wake"

echo "== rewind"
OLD=$(bb --json show "$B" | jq -r .machine)
NEW=$(bb --json rewind "$B" | jq -r .machine)
[ "$OLD" != "$NEW" ] || fail "rewind did not replace the machine"
ok "rewound to a new machine $NEW"

echo "== destroy"
bb destroy "$C" || fail "destroy child"
bb destroy "$B" || fail "destroy parent"
trap - EXIT
LEFT=$(bb --json ls | jq 'length')
[ "$LEFT" = "$BEFORE" ] || fail "$LEFT boxes left after destroy (was $BEFORE before the test)"
ok "no boxes left behind ($LEFT before, $LEFT after)"

echo "ALL LIVE CHECKS PASSED"
