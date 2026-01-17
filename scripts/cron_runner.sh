#!/bin/bash
# Cron runner script for automated TikTok video generation
#
# Add this to your crontab with: crontab -e
#
# Example cron entries:
#
# Run every 6 hours:
# 0 */6 * * * /path/to/scripts/cron_runner.sh >> /path/to/logs/cron.log 2>&1
#
# Run at 9am, 3pm, and 9pm:
# 0 9,15,21 * * * /path/to/scripts/cron_runner.sh >> /path/to/logs/cron.log 2>&1

# Get the script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

# Change to project directory
cd "$PROJECT_DIR" || exit 1

# Activate virtual environment if it exists
if [ -d "venv" ]; then
    source venv/bin/activate
fi

# Load environment variables
if [ -f ".env" ]; then
    export $(grep -v '^#' .env | xargs)
fi

# Log the run
echo "=========================================="
echo "Cron run started: $(date)"
echo "=========================================="

# Run the scheduled pipeline
python -m reddit_mc_tiktok scheduled

# Log completion
echo "Cron run completed: $(date)"
echo ""
