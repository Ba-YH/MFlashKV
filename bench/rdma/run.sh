#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
case "${1:-}" in
    --check)
        timeout 60 sudo -n /usr/bin/python3 -I source/launch.py check '' >check/verify.csv 2>check/verify.log
        /usr/bin/python3 -I source/report.py --check
        ;;
    "")
        : "${CUDA_VISIBLE_DEVICES:?chg must reserve a GPU}"
        sha256sum --check manifest.sha256
        test ! -e samples.csv
        set -C
        timeout --kill-after=15 900 sudo -n /usr/bin/python3 -I source/launch.py gpu "$CUDA_VISIBLE_DEVICES" >samples.partial.csv
        mv samples.partial.csv samples.csv
        /usr/bin/python3 -I source/report.py
        ;;
    *) exit 2 ;;
esac
