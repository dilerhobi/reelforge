#!/bin/bash
# Daily pipeline runner — her adımı sırayla çalıştırır, süreleri loglar.
# Herhangi bir adım başarısız olursa durur ve Telegram'a bildirim gönderir.
#
# GitHub Actions'ta .github/workflows/daily.yml çalıştırır (cron + workflow_dispatch).
# Yerelde: PYTHON=/path/to/python tools/run_daily.sh

set -e  # Herhangi bir hata → dur

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
PYTHON="${PYTHON:-python}"
LOG_DIR="$PROJECT_DIR/data/logs"

mkdir -p "$LOG_DIR"

CURRENT_STEP="unknown"

on_exit() {
    local exit_code=$?
    if [ $exit_code -ne 0 ]; then
        "$PYTHON" "$PROJECT_DIR/lib/telegram_notifier.py" step_failed "$CURRENT_STEP" "exit code $exit_code" 2>/dev/null || true
    fi
}
trap 'on_exit' EXIT

echo ""
echo "========================================"
echo "DAILY PIPELINE — $(date '+%Y-%m-%d %H:%M:%S')"
echo "========================================"

run_step() {
    local name="$1"
    local flag="$2"
    CURRENT_STEP="$name"
    local t0=$SECONDS
    echo ""
    echo "--- [$name] başlıyor... $(date '+%H:%M:%S')"
    "$PYTHON" "$PROJECT_DIR/pipeline.py" "$flag"
    local elapsed=$(( SECONDS - t0 ))
    echo "--- [$name] tamamlandı — ${elapsed}s"
}

t_total=$SECONDS

run_step "download"      "--download"
run_step "transcript"    "--transcript"
run_step "analysis-long" "--analysis-long"
run_step "clip"          "--clip"
run_step "schedule"      "--schedule"
run_step "upload"        "--upload"

total_elapsed=$(( SECONDS - t_total ))

echo ""
echo "========================================"
echo "TAMAMLANDI — toplam ${total_elapsed}s — $(date '+%H:%M:%S')"
echo "========================================"

# Reset step so on_exit doesn't send a false failure notification
CURRENT_STEP=""
