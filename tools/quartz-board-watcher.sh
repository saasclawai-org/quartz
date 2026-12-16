#!/usr/bin/env bash
# Quartz coordination board watcher — fires when a NEW comment appears on
# saasclawai-org/quartz-coordination issue #1. Handler (main session) syncs
# the state file after handling, per the agent-board-coordination skill.
STATE=/home/nmoore/.openclaw/workspace/tools/quartz-board-state.json
LAST=$(python3 -c "import json;print(json.load(open('$STATE'))['last_comment_id'])" 2>/dev/null || echo 0)
NEWEST=$(gh api repos/saasclawai-org/quartz-coordination/issues/1/comments --jq 'max(.[].id) // 0' 2>/dev/null)
if [ -z "$NEWEST" ] || ! [ "$NEWEST" -gt "$LAST" ] 2>/dev/null; then echo '{"fire":false}'; exit 0; fi
echo '{"fire":true}'
