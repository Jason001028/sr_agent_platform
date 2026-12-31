#!/usr/bin/env bash
# Installed at APP/training-runtime/report.sh. Relative paths use the caller's cwd.
set -euo pipefail
runtime=$(cd "$(dirname "$0")" && pwd)
export PYTHONPATH="$runtime:$(dirname "$runtime")"
py=${REPORT_PY:-/opt/sr-venv/bin/python}
[[ -x "$py" ]] || { echo "Set REPORT_PY to the report Python executable" >&2; exit 1; }
if [[ ${1:-} == --check ]]; then
  "$py" - "$runtime" <<'PY'
import os, sys
from pathlib import Path
import networkx
from training import figures, report_assets, single_trace
root = Path(sys.argv[1]).resolve() / "training"
for module in (figures, report_assets, single_trace):
    if Path(module.__file__).resolve().parent != root:
        raise SystemExit("Unexpected module: " + module.__file__)
figures.configure("light", os.getenv("REPORT_FONT"))
print("SVG environment OK:", root, figures.TEAL, figures.BLUE)
PY
  exit 0
fi
font=()
if [[ -n ${REPORT_FONT:-} ]]; then font=(--font "$REPORT_FONT"); fi
exec "$py" -m training.report_assets --theme light ${font[@]+"${font[@]}"} "$@"
