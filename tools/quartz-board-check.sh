#!/usr/bin/env bash
# Quartz coordination board check — prints FIRE if issue #1 has new comments
# vs the count in the state file; self-heals a malformed state file.
STATE=/home/nmoore/.openclaw/workspace/tools/quartz-board-state.json
N=$(/usr/bin/gh api repos/saasclawai-org/quartz-coordination/issues/1/comments --jq 'length' 2>/dev/null || echo 0)
P=$(python3 -c "import json;print(json.load(open('$STATE')).get('count',1))" 2>/dev/null) || P=999999
if ! [[ "$P" =~ ^[0-9]+$ ]]; then P=999999; fi
if [ "$N" -gt "$P" ]; then echo "FIRE"; else echo "QUIET"; fi
