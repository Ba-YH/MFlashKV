#!/bin/bash
set -eu
umask 077
: "${CUDA_VISIBLE_DEVICES:?canhazgpu must assign a GPU}"
repo=$(git rev-parse --show-toplevel)
cd "$repo"
out=${1:?usage: run.sh OUTPUT_DIRECTORY}
for name in 51.csv cc.csv 51-summary.csv cc-summary.csv comparison.csv comparison.png; do
    [[ ! -e "$out/$name" ]] || { echo "refusing to overwrite $out/$name" >&2; exit 1; }
done
mkdir -p "$out/source" "$out/build" "$out/target"
cp bench/doorbell/{read.cu,summarize.py,report.py,plot.py,run.sh,Makefile,integrate.py} "$out/source/"
cp bench/refill.cuh bench/controller.py "$out/source/"
cp build/doorbell/read-bench "$out/build/"
cp target/target_ctl target/mflashkv_target.ko "$out/target/"
printf '# 4.1 Doorbell 合并对照\n\nGPU 测试尚未完整通过。请先查看 run.log 和设备恢复状态。\n' > "$out/README.md"
for bus in 51 cc; do
    sudo -n /usr/bin/python3 -I bench/controller.py "$bus" "$CUDA_VISIBLE_DEVICES" build/doorbell/read-bench > "$out/$bus.csv"
    /usr/bin/python3 bench/doorbell/summarize.py < "$out/$bus.csv" > "$out/$bus-summary.csv"
    [[ -L "/sys/bus/pci/devices/0000:$bus:00.0/driver" && ! -d /sys/module/mflashkv_target ]]
done
/usr/bin/python3 bench/doorbell/report.py "$out"
if command -v uv >/dev/null; then
    uv run --offline --isolated --no-project --with matplotlib==3.10.8 \
        python -B bench/doorbell/report.py "$out" --plot ||
        echo "Optional plot skipped; raw data, CSV, and Markdown report are available." >&2
fi
/usr/bin/python3 bench/doorbell/report.py "$out"
/usr/bin/python3 bench/doorbell/integrate.py "$out" runs/mflashkv-read-1213a/README.md
