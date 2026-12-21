#!/usr/bin/env bash
# Runs inside the narration terminal that demo/record.sh opens (wt.exe splits its command line at
# ';', so the logic lives here, not in record.sh). Waits for the GO file, then tells the story.
#   demo/narrate.sh GO_FILE MARKS_FILE [story.py options]
cd "$(dirname "$0")/.."
go=$1 marks=$2
shift 2
printf '\033]0;Devon demo\007\033[2J\033[H'
echo "Getting ready to record…"
while [ ! -f "$go" ]; do sleep 0.3; done
uv run python demo/story.py --marks "$marks" "$@"
echo
read -rp "Recording stopped. Press Enter to close this window."
