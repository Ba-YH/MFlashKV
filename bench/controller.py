"""For explicitly configured benchmark hosts only. Run under sudo after canhazgpu assigns a single GPU."""
import fcntl
import json
import os
from pathlib import Path
import random
import signal
import struct
import subprocess as sp
import sys
import time

CONFIG = json.loads(Path(__file__).with_name("host.json").read_text())
SERIALS = CONFIG["serials"]
DRIVER = Path("/sys/bus/pci/drivers/nvme")
MODULE = Path("/sys/module/mflashkv_target")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def identity(dev, serial):
    require((dev / "driver").resolve() == DRIVER, "unexpected driver")
    require((dev / "vendor").read_text().strip() == "0x025e", "unexpected vendor")
    ctrl, = (dev / "nvme").glob("nvme*")
    require((ctrl / "serial").read_text().strip() == serial, "wrong SSD")
    disk, = ctrl.glob("nvme*n[0-9]*")
    require((disk / "nsid").read_text().strip() == "1", "unexpected namespace")
    return ctrl, disk


def preflight(dev, serial):
    require(not MODULE.exists() and not Path("/dev/mflashkv_target").exists(), "target busy")
    require((dev / "driver_override").read_text().strip() in ("", "(null)"), "driver override set")
    ctrl, disk = identity(dev, serial)
    node = Path("/dev") / disk.name
    ns = json.loads(sp.check_output(["nvme", "list-ns", "/dev/" + ctrl.name, "-a", "-o", "json"]))
    require(ns["nsid_list"] == [{"nsid": 1}], "multiple namespaces")
    require(not any(disk.glob("*p[0-9]*")) and not any((disk / "holders").iterdir()), "partitions/holders")
    require((disk / "queue/logical_block_size").read_text().strip() == "4096", "wrong LBA")
    require(not sp.check_output(["lsblk", "-nr", "-o", "MOUNTPOINTS", node]).strip(), "mounted")
    require(str(node) not in Path("/proc/swaps").read_text(), "swap")
    names = [node, "/dev/" + ctrl.name, "/dev/" + disk.name.replace("nvme", "ng")]
    check = sp.run(["fuser", *names], capture_output=True)
    require(check.returncode == 1 and not check.stderr and not check.stdout, "open devices or fuser error")
    stat = (disk / "stat").read_text()
    time.sleep(1)
    require(stat == (disk / "stat").read_text() and not any(map(int, (disk / "inflight").read_text().split())),
            "recent block I/O")
    fd = os.open(node, os.O_RDONLY | os.O_EXCL)
    try:
        data = bytearray()
        for block in random.Random(2026).sample(range(262144, 262144 + 2**24), 1024):
            page = os.pread(fd, 4096, block * 4096)
            require(len(page) == 4096, "short reference read")
            data.extend(struct.pack("<Q", block))
            data.extend(page)
    finally:
        os.close(fd)
    unique = len({bytes(data[i+8:i+4104]) for i in range(0, len(data), 4104)})
    print(dev.name, disk.name, "distinct pages", unique, file=sys.stderr)
    require(identity(dev, serial) == (ctrl, disk), "identity changed")
    check = sp.run(["fuser", *names], capture_output=True)
    require(check.returncode == 1 and not check.stderr and not check.stdout, "busy before takeover")
    os.close(os.open(node, os.O_RDONLY | os.O_EXCL))
    return data


def run(bus, gpu, binary="build/read-bench"):
    serial = SERIALS[bus]
    dev = Path("/sys/bus/pci/devices") / ("0000:" + bus + ":00.0")
    data = preflight(dev, serial)
    if gpu == "check":
        return
    require(gpu and "," not in gpu, "expected one reserved GPU")
    os.environ["CUDA_VISIBLE_DEVICES"] = gpu
    override = dev / "driver_override"
    require(not MODULE.exists(), "target busy")
    try:
        override.write_text("mflashkv-bench\n")
        (DRIVER / "unbind").write_text(dev.name + "\n")
        require(not (dev / "driver").exists(), "still bound")
        sp.run(["insmod", "target/mflashkv_target.ko", "bdfs=" + dev.name, "serials=" + serial,
                "vendor_ids=0x025e", "queue_count=1", "queue_depth=256"], check=True)
        try:
            sp.run(["udevadm", "settle", "--timeout=10"], check=True)
            sp.run([binary], input=data, check=True, timeout=600)
        finally:
            # STOP failure must retain the module, mappings and driver override.
            sp.run(["target/target_ctl", "stop", "0"], check=True, stdout=sys.stderr)
            sp.run(["rmmod", "mflashkv_target"], check=True)
    finally:
        require(not MODULE.exists(), "target still loaded, manual recovery required, do not rebind")
        override.write_text("\n")
        if not (dev / "driver").exists():
            (DRIVER / "bind").write_text(dev.name + "\n")
        for _ in range(100):
            if list(dev.glob("nvme/nvme*/nvme*n1")):
                break
            time.sleep(.1)
        sp.run(["udevadm", "settle", "--timeout=10"], check=True)
        ctrl, disk = identity(dev, serial)
        require((Path("/dev") / disk.name).is_block_device(), "block device missing")
        print("restored", dev.name, disk.name, file=sys.stderr)


if __name__ == "__main__":
    require(os.uname().nodename == CONFIG["host"] and os.sysconf("SC_PAGESIZE") == 4096, "wrong host")
    with open(f"/run/lock/mflashkv-{os.uname().nodename}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        require(2 <= len(sys.argv[1:]) <= 3, "usage: controller.py BUS GPU [BENCH_BINARY]")
        args = sys.argv[1:]
        run(args[0], args[1], args[2] if len(args) == 3 else "build/read-bench")
