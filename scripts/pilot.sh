#!/bin/sh
# Reads one real day and shows the note it would produce. Writes nothing to the vault.
# Usage: scripts/pilot.sh [--date YYYY-MM-DD] [--out FOLDER]
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python="$root/.venv/bin/python"
if [ ! -x "$python" ]; then
  echo "No Python environment at $root/.venv. Follow the install steps in README.md first." >&2
  exit 1
fi
PYTHONPATH="$root/src${PYTHONPATH:+:$PYTHONPATH}" exec "$python" -m ghsync.pilot "$@"
