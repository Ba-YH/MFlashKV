#!/bin/bash
set -eu
umask 077
: "${CUDA_VISIBLE_DEVICES:?canhazgpu must assign a GPU}"
out=${1:?missing output directory}
for file in README.md 51.csv cc.csv 51-summary.csv cc-summary.csv comparison.csv comparison.png; do
    if [[ -e "$out/$file" ]]; then
        echo "Use a fresh output directory, found $out/$file" >&2
        exit 1
    fi
done
printf '# %s\n\n尚未完成两块盘的数据校验。请查看运行日志。\n' "$(basename "$(realpath "$out")")" > "$out/README.md"
rc=0
for bus in 51 cc; do
    if sudo -n /usr/bin/python3 -I bench/controller.py "$bus" "$CUDA_VISIBLE_DEVICES" > "$out/$bus.csv" &&
        /usr/bin/python3 bench/summarize.py < "$out/$bus.csv" > "$out/$bus-summary.csv"; then
        cat "$out/$bus-summary.csv"
    else
        echo "FAILED $bus, see diagnostics above" >&2
        rc=1
    fi
    if [[ -d /sys/module/mflashkv_target || ! -L /sys/bus/pci/devices/0000:$bus:00.0/driver ]]; then
        echo "Check target and driver recovery before continuing" >&2
        exit 1
    fi
done
if (( rc == 0 )); then
    /usr/bin/python3 bench/report.py "$out"
    if command -v uv >/dev/null; then
        uv run --offline --isolated --no-project --with matplotlib==3.10.8 \
            python -B bench/report.py "$out" --plot || echo "Optional plot skipped. See README.md." >&2
    fi
fi
exit "$rc"
