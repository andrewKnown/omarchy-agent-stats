#!/bin/bash
# Run every test: bash tests/run.sh. Offline; uses temporary folders and
# stand-in commands only, never your real keys, config or the network.
set -euo pipefail
cd "$(dirname "$0")"
bash -n ../launch.sh
python3 -m json.tool ../manifest.json >/dev/null
python3 -B -m unittest discover -s . -p 'test_*.py' "$@"
