#!/usr/bin/env bash
# Record the end-to-end demo video on Windows + WSL.
#
#   demo/record.sh               # full demo (needs you to tap Approve and send /trust in Telegram)
#   demo/record.sh --skip-trust  # acts 1 and 2 only
#
# Lays out the scoreboard (left), Telegram (top right) and a narration terminal (bottom right),
# records the screen with ffmpeg (gdigrab), runs demo/story.py, then writes two videos to
# C:\Users\<you>\Videos\Devon: the raw recording and an edited one where machine waits play faster.
# Start the agent first (`make agent`), and make sure no other Devon uses the same bot or repo.
set -euo pipefail
cd "$(dirname "$0")/.."
REPO=$(pwd)

WINUSER=$(cmd.exe /c "echo %USERNAME%" 2>/dev/null | tr -d '\r')
WINHOME=/mnt/c/Users/$WINUSER
FFMPEG=${FFMPEG:-$WINHOME/tools/ffmpeg/ffmpeg.exe}
CHROME=${CHROME:-"/mnt/c/Program Files/Google/Chrome/Application/chrome.exe"}
TELEGRAM=${TELEGRAM:-"$WINHOME/AppData/Roaming/Telegram Desktop/Telegram.exe"}
OUT=$WINHOME/Videos/Devon
WORK=$WINHOME/tools/devon-demo
STAMP=$(date +%Y%m%d-%H%M)
RAW_WIN="C:\\Users\\$WINUSER\\Videos\\Devon\\devon-demo-$STAMP-raw.mkv"
MARKS=$REPO/.work/demo-marks-$STAMP.txt
API=http://localhost:8088
win() { wslpath -w "$1"; }
die() { echo "error: $*" >&2; exit 1; }

echo "==> preflight"
[ -x "$FFMPEG" ] || die "ffmpeg not found at $FFMPEG (see DEMO.md, 'Install the recorder')"
[ -x "$CHROME" ] || die "Chrome not found at $CHROME (set CHROME=...)"
curl -sf $API/api/health >/dev/null || die "the agent isn't running on :8088 (make agent)"
OPEN=$(curl -s $API/api/incidents | python3 -c "import json,sys;print(' '.join(f\"#{i['id']}:{i['state']}\" for i in json.load(sys.stdin)['incidents'] if i['state'] not in ('RESOLVED','ESCALATED','DROPPED')))")
[ -z "$OPEN" ] || die "incidents still open ($OPEN): approve or reject them in Telegram first, so the video starts clean"
[ "$(curl -s $API/api/mode | python3 -c 'import json,sys;print(json.load(sys.stdin)["mode"])')" = notrust ] \
  || die "Devon is in Trust mode: send /notrust in Telegram first"
mkdir -p "$OUT" "$WORK"

echo "==> reset the demo app to its baseline"
uv run devon-chaos reset | tail -2
curl -s -XPOST $API/api/incidents/clear >/dev/null || true
echo "    waiting 40s for ArgoCD and the pods to settle"; sleep 40

echo "==> windows"
if ! tasklist.exe /FI "IMAGENAME eq Telegram.exe" 2>/dev/null | grep -qi telegram; then
  [ -x "$TELEGRAM" ] || die "Telegram Desktop isn't running and isn't at $TELEGRAM (set TELEGRAM=...)"
  (cd /mnt/c && "$TELEGRAM" >/dev/null 2>&1 &)
  sleep 5
fi
cp demo/layout.ps1 "$WORK/layout.ps1"
layout() { (cd /mnt/c && powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(win "$WORK")\\layout.ps1" "$@") | tr -d '\r'; }
if ! layout -List | grep -qE $'\t(\\([0-9]+\\) )?Devon$'; then   # reuse an open scoreboard window
  (cd /mnt/c && "$CHROME" --user-data-dir="$(win "$WORK")\\chrome" --no-first-run --no-default-browser-check \
     --app=$API >/dev/null 2>&1 &)
fi
GO=$REPO/.work/demo-go-$STAMP
rm -f "$GO" "$MARKS"
layout -Snapshot "$(win "$WORK")\\terminals.txt" -Save   # so the layout moves only the terminal opened next
(cd /mnt/c && wt.exe -w new new-tab \
   wsl.exe -d "$WSL_DISTRO_NAME" --cd "$REPO" -- bash -l demo/narrate.sh "$GO" "$MARKS" "$@" >/dev/null 2>&1 &)
sleep 6
layout -Snapshot "$(win "$WORK")\\terminals.txt" | sed 's/^/    /'
echo "    Telegram: open the Devon group chat now if it isn't the one showing (10s)"; sleep 10

echo "==> recording to $RAW_WIN"
FIFO=$(mktemp -u); mkfifo "$FIFO"
(cd /mnt/c && "$FFMPEG" -hide_banner -loglevel error -y -f gdigrab -framerate 24 -draw_mouse 1 -i desktop \
   -c:v libx264 -preset ultrafast -crf 18 -pix_fmt yuv420p "$RAW_WIN" < "$FIFO") &
FF=$!
exec 3>"$FIFO"
sleep 2
echo "$(date +%s.%N | cut -c1-14) 1 rec_start" > "$MARKS.start"
touch "$GO"
echo "    the story runs in the 'Devon demo' terminal; tap in Telegram when it asks"
while ! grep -q " end$" "$MARKS" 2>/dev/null; do sleep 2; done
sleep 3
printf q >&3; exec 3>&-
wait $FF || true
rm -f "$FIFO" "$GO"

echo "==> videos"
RAW=$(wslpath "$RAW_WIN")
uv run python demo/edit.py "$RAW" "$MARKS.start" "$MARKS" "$FFMPEG"
ls -la "$OUT" | grep "$STAMP" | sed 's/^/    /'
echo "Done. Videos are in C:\\Users\\$WINUSER\\Videos\\Devon"
