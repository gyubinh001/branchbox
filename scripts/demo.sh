#!/bin/bash
# The demo scenario shown in the 3-minute video.
# Needs: bb on PATH, jq, VIRTAX_API, VIRTAX_API_KEY, and a virtax cluster.
set -u

show() { echo; echo "\$ $*"; }

show "bb template"
bb template

show "bb new agent"
bb new agent
B=$(bb --json ls | jq -r '.[] | select(.name == "agent") | .id')

show "bb run $B -- sh -c 'echo v1 > /app.txt; cat /app.txt'"
bb run "$B" -- sh -c 'echo v1 > /app.txt; cat /app.txt'

show "bb run $B -- sh -c 'rm /app.txt; echo broken; exit 1'"
bb run "$B" -- sh -c 'rm /app.txt; echo broken; exit 1' || true

show "bb run $B -- cat /app.txt          # the failed step was undone"
bb run "$B" -- cat /app.txt

show "bb snapshot $B --label before-refactor"
bb snapshot "$B" --label before-refactor

show "bb fork $B --name try-a"
bb fork "$B" --name try-a
show "bb fork $B --name try-b"
bb fork "$B" --name try-b
A=$(bb --json ls | jq -r '.[] | select(.name == "try-a") | .id')
C=$(bb --json ls | jq -r '.[] | select(.name == "try-b") | .id')

show "bb run $A -- sh -c 'echo approach A > /app.txt; cat /app.txt'"
bb run "$A" -- sh -c 'echo approach A > /app.txt; cat /app.txt'
show "bb run $C -- sh -c 'echo approach B > /app.txt; cat /app.txt'"
bb run "$C" -- sh -c 'echo approach B > /app.txt; cat /app.txt'

show "bb run $B -- cat /app.txt          # the parent is untouched by its branches"
bb run "$B" -- cat /app.txt

show "bb ls"
bb ls

show "bb sleep $B   ·   bb wake $B"
bb sleep "$B"
bb wake "$B"

show "bb rewind $B"
bb rewind "$B"

show "bb show $B"
bb show "$B"

show "vx machine list       # the actual Virtax machines"
vx machine list
show "vx point list         # and the points on the cluster"
vx point list

show "bb bench --rounds 3"
bb bench --rounds 3

show "bb destroy ...  (cleanup)"
bb destroy "$A"
bb destroy "$C"
bb destroy "$B"
bb ls
