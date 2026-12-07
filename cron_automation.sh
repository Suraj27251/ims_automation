#!/bin/bash
# ============================================================
# IMS Automated Renewal Reminders - cPanel cron wrapper
#
# Crontab (times are server time; the script also forces IST):
#   0 9  * * * /bin/bash /home/countrylinks/public_html/ims_automation/cron_automation.sh today-am
#   0 18 * * * /bin/bash /home/countrylinks/public_html/ims_automation/cron_automation.sh today-pm
#   0 10 * * * /bin/bash /home/countrylinks/public_html/ims_automation/cron_automation.sh daily
# ============================================================

set -u

PROJECT_DIR="/home/countrylinks/public_html/ims_automation"
VENV_ACTIVATE="/home/countrylinks/virtualenv/public_html/ims_automation/3.13/bin/activate"
# The app writes its own audit trail to logs/automation.log; this wrapper
# keeps the raw cron/stdout copy separate so lines are not duplicated.
LOG_FILE="$PROJECT_DIR/logs/automation-cron.log"

JOB="${1:-}"
if [ -z "$JOB" ]; then
    echo "Usage: $0 <today-am|today-pm|daily>"
    exit 2
fi

# Ensure log directory exists
mkdir -p "$PROJECT_DIR/logs"

# Redirect all output to log file
exec >> "$LOG_FILE" 2>&1

echo ""
echo "=============================================="
echo "Automation job '$JOB' started: $(date '+%Y-%m-%d %H:%M:%S')"
echo "=============================================="

# Activate virtual environment
if [ -f "$VENV_ACTIVATE" ]; then
    source "$VENV_ACTIVATE"
    echo "Virtualenv activated: $(which python)"
else
    echo "ERROR: Virtualenv not found at $VENV_ACTIVATE"
    exit 1
fi

cd "$PROJECT_DIR" || { echo "ERROR: Cannot cd to $PROJECT_DIR"; exit 1; }

python send_automated.py --job "$JOB"
EXIT_CODE=$?

echo "Automation job '$JOB' finished: $(date '+%Y-%m-%d %H:%M:%S') (exit=$EXIT_CODE)"
echo "=============================================="

deactivate 2>/dev/null
exit $EXIT_CODE
