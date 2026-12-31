"""Open an authorized, idle namespace read-only, then drop root before exec."""

import fcntl
import json
import os
import pwd
import stat
import subprocess
import sys
import time
from pathlib import Path

CONFIG = json.loads(Path(__file__).with_name("host.json").read_text())
ALLOWED = CONFIG["serials"]


def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def open_idle(bus, serial):
    dev = Path("/sys/bus/pci/devices") / f"0000:{bus}:00.0"
    require((dev / "driver").resolve() == Path("/sys/bus/pci/drivers/nvme"), "driver")
    require(
        (dev / "driver_override").read_text().strip() in ("", "(null)"),
        "driver override",
    )
    (ctrl,) = (dev / "nvme").glob("nvme*")
    require((ctrl / "serial").read_text().strip() == serial, "serial")
    (disk,) = ctrl.glob("nvme*n[0-9]*")
    require((disk / "nsid").read_text().strip() == "1", "namespace")
    require((disk / "queue/logical_block_size").read_text().strip() == "4096", "LBA")
    require(
        not any(disk.glob("*p[0-9]*")) and not any((disk / "holders").iterdir()),
        "partitions/holders",
    )
    node = Path("/dev") / disk.name
    require(
        not subprocess.check_output(
            ["/usr/bin/lsblk", "-nr", "-o", "MOUNTPOINTS", node]
        ).strip(),
        "mount",
    )
    require(str(node) not in Path("/proc/swaps").read_text(), "swap")

    def unused():
        check = subprocess.run(
            [
                "/usr/bin/fuser",
                node,
                "/dev/" + ctrl.name,
                "/dev/" + disk.name.replace("nvme", "ng"),
            ],
            capture_output=True,
            check=False,
        )
        require(
            check.returncode == 1 and not check.stdout and not check.stderr,
            "open device",
        )

    unused()
    before = (disk / "stat").read_text()
    time.sleep(1)
    require(
        before == (disk / "stat").read_text()
        and not any(map(int, (disk / "inflight").read_text().split())),
        "recent block I/O",
    )
    unused()
    fd = os.open(node, os.O_RDONLY | os.O_EXCL | os.O_DIRECT | os.O_NOFOLLOW)
    try:
        s = os.fstat(fd)
        require(
            stat.S_ISBLK(s.st_mode)
            and f"{os.major(s.st_rdev)}:{os.minor(s.st_rdev)}"
            == (disk / "dev").read_text().strip(),
            "device changed",
        )
        require((ctrl / "serial").read_text().strip() == serial, "identity changed")
        print("read-only", dev.name, disk.name, serial, file=sys.stderr, flush=True)
        return fd
    except BaseException:
        os.close(fd)
        raise


def main():
    require(os.uname().nodename == CONFIG["host"] and os.getuid() == 0, "wrong host/uid")
    mode, gpu = sys.argv[1:]
    require(
        mode in ("check", "gpu") and (mode == "check" or (gpu and "," not in gpu)),
        "reservation",
    )
    uid, gid = int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
    require(uid and gid, "expected unprivileged caller")
    user = pwd.getpwuid(uid)
    lock = os.open(
        f"/run/lock/mflashkv-{os.uname().nodename}.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    require(not Path("/sys/module/mflashkv_target").exists(), "target active")
    for bus, serial in ALLOWED.items():
        try:
            fd = open_idle(bus, serial)
            break
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print("skipping", bus, str(exc), file=sys.stderr)
    else:
        raise RuntimeError("No authorized idle SSD")
    os.initgroups(user.pw_name, gid)
    os.setgid(gid)
    os.setuid(uid)
    require(os.geteuid() == uid and os.getegid() == gid, "privilege drop failed")
    os.set_inheritable(lock, True)
    os.set_inheritable(fd, True)
    exe = "./check/cpu" if mode == "check" else "./gpu"
    os.execve(
        exe,
        [exe, str(fd), bus],
        {
            "PATH": "/usr/bin:/bin",
            "HOME": user.pw_dir,
            "LD_LIBRARY_PATH": "/usr/local/cuda-12.8/lib64",
            "CUDA_VISIBLE_DEVICES": gpu,
        },
    )


if __name__ == "__main__":
    main()
