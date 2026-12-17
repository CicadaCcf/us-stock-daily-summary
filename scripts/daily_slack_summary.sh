#!/bin/bash
# Daily Slack #summary → macro/theme ingest wrapper (READ-ONLY on Slack).
#
# Mirrors daily_alphapai.sh. Drives the already-logged-in :9222 debug Chrome to
# read the company Slack #summary channel, routes posts by sender
# (Shichong Cai→macro, Yijie He→theme), downloads their chart images, and replays
# the Admin /api/upload → /api/ingest → /api/save requests so the output matches
# a manual classify exactly. Images land in public/uploads/{date}/ (served +
# git-committed); nothing is pushed to Notion. See memory slack-read-only.
#
# Cadence (posts lag one day): macro every workday, theme Mon–Wed. We fire
# Tue–Sat BJT mornings and let sender-routing + per-kind markers decide what's
# actually there — a kind with no fresh post, or one already published, no-ops.
#
# Dependencies this wrapper guarantees:
#   - :9222 debug Chrome up (scripts/ensure_debug_chrome.sh) + logged into Slack
#   - :5180 vite dev server up (serves /api/ingest); started if down
#
# Manual run:
#   bash scripts/daily_slack_summary.sh
#   bash scripts/daily_slack_summary.sh --force          # ignore markers
#   bash scripts/daily_slack_summary.sh --kind macro
#
# Logs: ~/Library/Logs/slack-summary.{out,err}.log

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO"

BJT_DOW=$(TZ=Asia/Shanghai date +%u)   # 1=Mon .. 7=Sun
BJT_DATE=$(TZ=Asia/Shanghai date +%Y-%m-%d)
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] $*"; }

log "=== daily_slack_summary.sh start (BJT ${BJT_DATE} DOW=${BJT_DOW}) ==="

# Sun/Mon BJT: no new US-session post overnight (Monday's big macro posts BJT
# Tue). Skip — the python also no-ops, this just saves spinning up Chrome.
if [ "$BJT_DOW" -eq 7 ] || [ "$BJT_DOW" -eq 1 ]; then
  log "BJT DOW=${BJT_DOW} (Sun/Mon), skipping"
  exit 0
fi

# 1. Ensure the debug Chrome is up (idempotent; never kills a healthy session).
if [ -x scripts/ensure_debug_chrome.sh ]; then
  bash scripts/ensure_debug_chrome.sh || log "[warn] ensure_debug_chrome returned non-zero"
fi

# 2. Ensure the vite dev server (ingest API) is up on :5180.
if ! curl -sf --max-time 3 http://localhost:5180/api/status >/dev/null 2>&1; then
  log ":5180 down — starting vite dev server"
  nohup npm run dev >"$HOME/Library/Logs/vite-5180.log" 2>&1 &
  for i in $(seq 1 30); do
    sleep 1
    curl -sf --max-time 2 http://localhost:5180/api/status >/dev/null 2>&1 && { log "vite up after ${i}s"; break; }
    [ "$i" -eq 30 ] && { log "ERROR: :5180 did not come up"; exit 1; }
  done
else
  log ":5180 already up"
fi

# 3. Scrape + ingest. The python script is idempotent via per-kind/-date markers
#    (data_archive/slack_summary/.published_{kind}_{date}); a post that's missing
#    or already published is a no-op. Passes through --force / --kind etc.
log "running slack_summary_scrape.py $*"
/usr/bin/python3 -u server/slack_summary_scrape.py "$@"
RC=$?
log "=== done (slack_summary_scrape rc=$RC) ==="
exit "$RC"
