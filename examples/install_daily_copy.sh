#!/bin/bash
# Copy the daily scripts to ~/garmin-tools, where the scheduled job can run them.
#
# macOS doesn't let scheduled jobs read files in ~/Documents, so the job can't use this
# repository directly. Run this again after changing any of the scripts below:
#
#     bash examples/install_daily_copy.sh
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
TOOLS="${GARMIN_TOOLS_DIR:-$HOME/garmin-tools}"
SCRIPTS=(
    download_all_health_data.py
    download_activity_files.py
    convert_fit_files.py
    combine_fit_csv.py
    update_activity_csvs.py
    run_walk_summary.py
    wissahickon_trail_progress.py
)

mkdir -p "$TOOLS/examples"
if [ ! -x "$TOOLS/.venv/bin/python" ]; then
    # Build from the same Python as the repository's own environment, if it has one.
    PYTHON="$REPO/.venv/bin/python"
    [ -x "$PYTHON" ] || PYTHON=python3
    "$("$PYTHON" -c 'import sys; print(sys._base_executable)')" -m venv "$TOOLS/.venv"
fi

# Build from a temporary copy so no build files are left in the repository.
BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
cp -R "$REPO/src" "$REPO/pyproject.toml" "$REPO/README.md" "$REPO/LICENSE" "$BUILD/"
"$TOOLS/.venv/bin/python" -m pip install --quiet --disable-pip-version-check garmin-fit-sdk
"$TOOLS/.venv/bin/python" -m pip install --quiet --disable-pip-version-check --force-reinstall --no-deps "$BUILD"
"$TOOLS/.venv/bin/python" -m pip install --quiet --disable-pip-version-check "$BUILD"

for script in "${SCRIPTS[@]}"; do
    cp "$REPO/examples/$script" "$TOOLS/examples/$script"
done
echo "Installed ${#SCRIPTS[@]} scripts in $TOOLS"
