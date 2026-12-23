#!/bin/sh
set -eu
cd "$(dirname "$0")"
exec python3 -B "$HOME/.dlite/bin/dlite_submit.py" -- "$@" batch.pbs
