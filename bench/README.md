# H100 read experiments

The local NVMe benchmark and doorbell variant use a dedicated, offline SSD.
The RDMA microbenchmark uses a CPU target and Linux AIO on an idle SSD.
Both use 4 KiB reads. See the [experiment slides](../docs/MFlashKV读盘优化.pdf)
for the test conditions. The numbers in the slides are H100 measurements.

The launchers require a private `host.json` next to `controller.py` or
`launch.py` (also in a staged RDMA run directory). Supply the machine's
exact hostname and approved serial numbers for the PCI buses used in the
experiment. The local scripts expect both buses. Keep the config out of Git.

```json
{"host": "YOUR_HOSTNAME", "serials": {"51": "SSD_SERIAL_1", "cc": "SSD_SERIAL_2"}}
```

Review PCI topology, vendor, idle-device checks and local GPU reservation
requirements before using the launchers. The local benchmark unbinds the
NVMe controller and loads the kernel target. See the
[controller ownership precautions](../target/README.md) first.
