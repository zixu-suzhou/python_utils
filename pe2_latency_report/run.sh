#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PYTHON=${PE2_REPORT_PYTHON:-/home/hdz2szh/workspace/anaconda3/envs/ped/bin/python}
exec "$PYTHON" "$ROOT/pe2_report.py" "$@"
