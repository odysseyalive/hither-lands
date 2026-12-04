#!/bin/sh
# Session-start nudge for the upstream sync: one line when something needs the user
# (a FAILED or unseen run, a pin awaiting commit, upstream ahead of the FAangband
# clone), nothing otherwise. It never fails a session: bounded by timeout, exit 0.
# Wire it as a SessionStart hook command:  sh <repo>/tools/upstream-nudge.sh
cd "$(dirname "$0")/.." 2>/dev/null || exit 0
timeout 15 python3 tools/upstream_sync.py check --nudge 2>/dev/null
exit 0
