#!/bin/bash
#
# CurveTracker Automated Export Cron Job
# Runs hourly to update Google Sheets, JSON files, and Google Drive
#
# What this does:
# - Fetches pool data from Curve, StakeDAO, and Beefy APIs
# - Updates Google Sheets (category sheets + Log sheet with 30-day history)
# - Exports JSON files (latest + cumulative history)
# - Creates daily archive (once per day)
# - Uploads all files to Google Drive
# - Cleans up old data (>30 days from Sheets and Drive)
#
# Setup:
# 1. Make executable: chmod +x cronjob_export.sh
# 2. Add to crontab: crontab -e
# 3. Add line: 0 * * * * /home/danger/CurveTracker/cronjob_export.sh
#

# --- Overlap guard + hard timeout --------------------------------------------
# Added 2026-08-23 after a run started 2026-08-08 03:00 was found still alive
# FIFTEEN DAYS later: 5 seconds of CPU total, asleep in a socket read with no
# timeout, holding 10 open connections and pinning a 603KB log inode that the
# script's own `find -mtime +7 -delete` had already unlinked.
#
# It did not block anything — without flock, later runs simply started alongside
# it — which is exactly why nobody noticed. The hourly exports stayed current the
# whole time. A stray that neither blocks nor errors is invisible until someone
# reads `ps`.
#
# Same failure and same fix as LendingMarketTracker, which found a 55-day-old run
# on 2026-07-21 (see scripts/cron_lending_update.sh there).

# Configuration
SCRIPT_DIR="/home/danger/CurveTracker"
PYTHON_BIN="python3"
LOG_DIR="${SCRIPT_DIR}/logs"
LOG_FILE="${LOG_DIR}/export_$(date +\%Y\%m\%d).log"

# Create log directory if it doesn't exist
mkdir -p "$LOG_DIR"

# Only one run at a time. A run that outlives the hour otherwise stacks with the
# next one indefinitely.
# ⚠️ Hold the lock on an fd rather than re-execing under flock. The obvious
# `exec flock -n "$LOCK_FILE" "$0" "$@" || { log; exit 0; }` form does NOT work:
# exec replaces this shell with flock, so when flock cannot acquire, the `||`
# branch is unreachable — the run is correctly skipped but silently, and the
# script exits 1, which makes a routine skip look like a failure to cron.
LOCK_FILE="/tmp/curvetracker_export.lock"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Another run holds $LOCK_FILE; skipping" \
        >> "$LOG_FILE"
    exit 0
fi

# Hard ceiling on a single run. Normal runs take ~2 minutes (14:00:01 -> 14:01:58
# measured 2026-08-23); anything past 50 is hung and must die before the next tick.
RUN_TIMEOUT="${CURVETRACKER_RUN_TIMEOUT:-3000}"

# Log function
log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG_FILE"
}

# Start execution
log "========================================="
log "Starting CurveTracker JSON export"
log "========================================="

# Change to script directory
cd "$SCRIPT_DIR" || {
    log "ERROR: Could not change to directory: $SCRIPT_DIR"
    exit 1
}

# Run the tracker with JSON export
log "Running curve_tracker.py with JSON export..."

timeout --kill-after=60 "$RUN_TIMEOUT" \
    $PYTHON_BIN curve_tracker.py \
    --pools pools.json \
    --export-json \
    --archive \
    >> "$LOG_FILE" 2>&1

EXIT_CODE=$?

if [ $EXIT_CODE -eq 0 ]; then
    log "✅ Export completed successfully"
elif [ $EXIT_CODE -eq 2 ]; then
    # Ran to completion, but an upstream API failed or a snapshot was
    # rejected by the sanity gate. The data written is incomplete, not wrong.
    log "⚠️  Export completed with DATA QUALITY ISSUES - see log above for skipped pools"
    log "    Some values may be missing rather than genuinely zero."
elif [ $EXIT_CODE -eq 124 ] || [ $EXIT_CODE -eq 137 ]; then
    # timeout(1) exits 124 on TERM, 137 when --kill-after had to SIGKILL.
    log "❌ Export HUNG and was killed after ${RUN_TIMEOUT}s (exit $EXIT_CODE)"
else
    log "❌ Export failed with exit code: $EXIT_CODE"
fi

# Keep only last 7 days of logs
log "Cleaning up old logs..."
find "$LOG_DIR" -name "export_*.log" -type f -mtime +7 -delete

log "========================================="
log "Finished"
log "========================================="

exit $EXIT_CODE
