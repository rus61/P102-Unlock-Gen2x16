#!/usr/bin/env python3
"""Boot-time x16 bring-up for the two reworked P102-100 cards.

Runs as a systemd oneshot AFTER p102-gen2d has started and normalized the
cards to warm Gen2 x4 (the service waits 20 s first), and before display-manager.
It stops the active keeper/monitors itself, performs the cold-width operation,
then restores them. This warm-normalized starting state is the one used in
the successful manual recovery; early-boot raw TLS=4/PL_RATE=3 state was not
reliable across warm reboots.
For each configured (BDF, upstream root port):
  1. wait until nvidia is bound;
  2. snapshot current config/BAR words;
  3. unbind only this GPU, bus-reset it, restore its BAR decoding;
  4. arm 0x8C040[31:27]=16 while still in pre-init state;
  5. quiet full-Detect cycle on its root port -> train Gen1 x16;
  6. restore BARs, bind nvidia, initialize CUDA (ctypes libcuda);
  7. preserve width 16 and promote the link to Gen2 x16;
  8. verify LNKSTA speed=2/width=16 on GPU AND upstream.
If a target fails, the error is logged and the remaining targets/services are
still handled. The Gen2 keeper later protects whatever widths were achieved.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime
import glob
import json
import os
import re
import subprocess
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import p102_width_try as w  # installed at /usr/local/sbin/p102_width_try.py

WORKDIR = "/var/lib/p102-x16"
LOGFILE = "/var/log/p102-x16-boot.log"
STATUSFILE = "/run/p102-x16-boot.status"
# Edit /etc/p102-x16/targets.json (preferred), point P102_X16_CONFIG to another
# JSON file, or edit DEFAULT_TARGETS.  Every target is (GPU BDF, root-port BDF).
CONFIG_PATH = os.environ.get("P102_X16_CONFIG", "/etc/p102-x16/targets.json")
DEFAULT_TARGETS = [("0000:51:00.0", "0000:50:02.0"), ("0000:8a:00.0", "0000:89:02.0")]
MANAGED = ["p102-gen2d.service", "nvidia-persistenced.service", "lactd.service", "netdata.service"]


def log(msg):
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = "%s [p102-x16-boot] %s" % (stamp, msg)
    print(line, flush=True)
    try:
        with open(LOGFILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def systemctl(*args, timeout=25):
    try:
        return subprocess.run(["systemctl", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=timeout).stdout.strip()
    except Exception as e:
        return "systemctl error: %s" % e


def is_active(unit):
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=8).returncode == 0
    except Exception:
        return False


def load_targets():
    """Return [(gpu_bdf, upstream_bdf), ...] from JSON config or defaults.

    Accepted JSON:
      [{"gpu": "0000:51:00.0", "upstream": "0000:50:02.0"}, ...]
      or {"targets": [ ...same... ]}
    Missing file keeps the known-working two-card defaults for backward
    compatibility on the reference server.  Invalid explicit config is fatal:
    we never guess targets when the operator supplied one.
    """
    if not os.path.exists(CONFIG_PATH):
        log("config %s not found; using built-in defaults %s" % (CONFIG_PATH, DEFAULT_TARGETS))
        return list(DEFAULT_TARGETS)
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        data = data.get("targets")
    if not isinstance(data, list) or not data:
        raise ValueError("config must be a non-empty JSON list or {'targets': [...]}")
    out = []
    rx = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$")
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError("target %d is not an object" % i)
        gpu, up = str(item.get("gpu", "")).lower(), str(item.get("upstream", "")).lower()
        if not rx.match(gpu) or not rx.match(up) or gpu == up:
            raise ValueError("target %d has invalid gpu/upstream BDF: %r" % (i, item))
        if (gpu, up) not in out:
            out.append((gpu, up))
    return out


def holders():
    """PIDs with an open fd to an NVIDIA char device (Linux /proc scan)."""
    out = {}
    for pdir in glob.glob("/proc/[0-9]*"):
        pid = os.path.basename(pdir)
        if pid == str(os.getpid()):
            continue
        try:
            for fd in os.listdir(pdir + "/fd"):
                try:
                    t = os.readlink(pdir + "/fd/" + fd)
                except OSError:
                    continue
                if t.startswith("/dev/nvidia") or t.startswith("/dev/char/195:") or t.startswith("/dev/char/510:"):
                    try:
                        comm = open(pdir + "/comm").read().strip()
                    except OSError:
                        comm = "?"
                    out[int(pid)] = comm
        except OSError:
            pass
    return out


def stop_monitors():
    active = [u for u in MANAGED if is_active(u)]
    for u in active:
        out = systemctl("stop", u)
        log("stopped %s%s" % (u, (" (%s)" % out) if out else ""))
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        h = holders()
        if not h:
            return active
        # A monitor may briefly respawn a child; ask again to stop it.
        time.sleep(0.4)
    raise RuntimeError("NVIDIA device holders still present, refusing unbind: %s" % holders())


def restart_services(active):
    # Start keeper first so that driver resets triggered by monitors are healed.
    for u in active:
        out = systemctl("start", u)
        log("restarted %s%s" % (u, (" (%s)" % out) if out else ""))
    # Give keeper its 10-s startup delay plus a moment to settle before reporting.
    if "p102-gen2d.service" in active:
        time.sleep(1.0)


def make_args(bdf, upstream):
    return argparse.Namespace(
        phase="boot", bdf=bdf, upstream=upstream, workdir=WORKDIR, sysfs_root="/sys",
        observe_s=0.1, attempts=4, poll_s=4.0, hold_ms=200.0, post_clear_wait=4.0,
        allow_cold=True, retry=False,
    )


def wait_bound(bdf, timeout=90.0):
    end = time.monotonic() + timeout
    drv = "/sys/bus/pci/devices/%s/driver" % bdf
    last = ""
    while time.monotonic() < end:
        try:
            if os.path.exists(drv) and os.path.realpath(drv).endswith("/nvidia"):
                vendor = open("/sys/bus/pci/devices/%s/vendor" % bdf).read().strip()
                dev = open("/sys/bus/pci/devices/%s/device" % bdf).read().strip()
                if int(vendor, 16) == 0x10DE and int(dev, 16) == 0x1B07:
                    return True
                last = "unexpected id %s:%s" % (vendor, dev)
            else:
                last = "nvidia not bound yet"
        except Exception as e:
            last = str(e)
        time.sleep(0.25)
    log("[%s] wait_bound timeout: %s" % (bdf, last))
    return False


def read_state(bdf, upstream, args):
    d = w.Dev(args.sysfs_root, bdf, upstream)
    try:
        gcap, ucap = d.gcap, d.ucap
        gs, us = d.gcfg16(gcap + 0x12), d.ucfg16(ucap + 0x12)
        return {"gpu_lnksta": gs, "up_lnksta": us, "gpu_speed": gs & 0xF, "gpu_width": (gs >> 4) & 0x3F,
                "up_speed": us & 0xF, "up_width": (us >> 4) & 0x3F, "training_g": (gs >> 11) & 1,
                "training_u": (us >> 11) & 1, "lnkcap": d.gcfg32(gcap + 0x0C),
                "lnkcap2": d.gcfg32(gcap + 0x2C), "linkcfg": d.bar32(w.R_LINKCFG),
                "ppci_width": d.bar32(w.R_WIDTH)}
    finally:
        d.close()


CUDA_HELPER = r"""
import ctypes, sys
lib = ctypes.CDLL("libcuda.so.1")
rc = lib.cuInit(0)
if rc != 0:
    print("cuInit rc=%d" % rc); sys.exit(2)
n = ctypes.c_int(0)
if lib.cuDeviceGetCount(ctypes.byref(n)) != 0 or n.value < 1:
    print("cuDeviceGetCount failed"); sys.exit(3)
out = []
for i in range(n.value):
    dev = ctypes.c_int(0)
    if lib.cuDeviceGet(ctypes.byref(dev), i) != 0:
        print("cuDeviceGet(%d) failed" % i); sys.exit(4)
    name = ctypes.create_string_buffer(256)
    lib.cuDeviceGetName(name, 256, dev)
    ctx = ctypes.c_void_p()
    rc = lib.cuDevicePrimaryCtxRetain(ctypes.byref(ctx), dev)
    if rc != 0:
        print("cuDevicePrimaryCtxRetain(%d) rc=%d" % (i, rc)); sys.exit(5)
    out.append("%d:%s" % (i, name.value.decode(errors="replace")))
print("CUDA initialized: " + ", ".join(out)); sys.stdout.flush()
"""


def init_cuda_all():
    """Initialize NVIDIA RM in a SHORT-LIVED child process.

    The child must exit before promotion: a live process holding CUDA primary
    contexts makes the driver keep re-requesting Gen1 and Root Retrain then
    never sticks at Gen2.  Running this in-process also leaves /dev/nvidia*
    fds open, which blocks unbinding the next target card.
    """
    p = subprocess.run([sys.executable, "-c", CUDA_HELPER], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, timeout=30)
    if p.returncode != 0:
        raise RuntimeError("CUDA init child failed rc=%d: %s" % (p.returncode, p.stdout.strip()))
    return p.stdout.strip()


def bring_up_one(bdf, upstream, active_services):
    args = make_args(bdf, upstream)
    os.makedirs(os.path.join(WORKDIR, "backups"), exist_ok=True)
    log("[%s] ===== target begin (upstream %s) =====" % (bdf, upstream))
    if not wait_bound(bdf):
        raise RuntimeError("GPU not bound to nvidia")
    # Fresh snapshot before touching anything (also used for rollback/fixbars).
    d = w.Dev("/sys", bdf, upstream)
    try:
        st = read_state(bdf, upstream, args)
        log("[%s] initial: GPU LNKSTA=%s (gen%d x%d) up LNKSTA=%s LNKCAP=%s LINKCFG=%s" %
            (bdf, w.h(st["gpu_lnksta"]), st["gpu_speed"], st["gpu_width"], w.h(st["up_lnksta"]), w.h(st["lnkcap"]), w.h(st["linkcfg"])))
        snap = w.save_warm_backup(args, d)
        log("[%s] snapshot saved: %s" % (bdf, snap))
    finally:
        d.close()
    # Unbind only this function. No holders should exist (monitors stopped).
    bind_path = "/sys/bus/pci/drivers/nvidia/unbind"
    with open(bind_path, "w") as f:
        f.write(bdf)
    time.sleep(0.5)
    if os.path.exists("/sys/bus/pci/devices/%s/driver" % bdf):
        raise RuntimeError("unbind did not release driver")
    log("[%s] unbound from nvidia" % bdf)
    with open("/sys/bus/pci/devices/%s/reset" % bdf, "w") as f:
        f.write("1")
    time.sleep(0.8)
    log("[%s] endpoint reset done" % bdf)
    # First fixbars: make BAR0 readable, using the snapshot just written.
    d = w.Dev("/sys", bdf, upstream)
    try:
        if not w.cmd_fixbars(args, d):
            raise RuntimeError("fixbars (pre-arm) failed")
    finally:
        d.close()
    # Arm width16 in the pre-init state and save a second snapshot of that state.
    d = w.Dev("/sys", bdf, upstream)
    try:
        if not w.cmd_arm16(args, d):
            raise RuntimeError("cold arm16 failed")
    finally:
        d.close()
    # Full Detect with a quiet wait (no GPU polling while PHY trains).
    d = w.Dev("/sys", bdf, upstream)
    try:
        w.cmd_detect(args, d)  # returns False only because BAR is stale for the built-in promotion attempt
    finally:
        d.close()
    # Verify from config space (still unbound).
    d = w.Dev("/sys", bdf, upstream)
    try:
        gs = d.gcfg16(d.gcap + 0x12)
        us = d.ucfg16(d.ucap + 0x12)
        log("[%s] after Detect: GPU LNKSTA=%s (gen%d x%d train=%d) upstream LNKSTA=%s (gen%d x%d)" %
            (bdf, w.h(gs), gs & 0xF, (gs >> 4) & 0x3F, (gs >> 11) & 1, w.h(us), us & 0xF, (us >> 4) & 0x3F))
        if (gs & 0xF) < 1 or ((gs >> 4) & 0x3F) != 16 or ((gs >> 11) & 1):
            raise RuntimeError("endpoint did not complete x16 training")
        if ((us >> 4) & 0x3F) != 16:
            raise RuntimeError("root port did not report x16")
    finally:
        d.close()
    # Restore command/BAR words which the fresh Detect cleared, then hand to nvidia.
    d = w.Dev("/sys", bdf, upstream)
    try:
        w.cmd_fixbars(args, d)
    finally:
        d.close()
    with open("/sys/bus/pci/drivers/nvidia/bind", "w") as f:
        f.write(bdf)
    if not wait_bound(bdf, timeout=20):
        raise RuntimeError("nvidia did not re-bind after width training")
    time.sleep(0.7)
    log("[%s] re-bound to nvidia at Gen1 x16; initializing CUDA" % bdf)
    inited = init_cuda_all()
    log("[%s] CUDA init child finished: %s" % (bdf, inited))
    # Let the RM/driver finish its post-context speed-request rewrite after the
    # initializing process has completely exited.
    time.sleep(1.0)
    # Now driver init has set the post-init width16 word; latch Gen2 and promote.
    d = w.Dev("/sys", bdf, upstream)
    try:
        ok = w.cmd_promote(args, d)
    finally:
        d.close()
    if not ok:
        raise RuntimeError("Gen2 promote did not confirm x16")
    time.sleep(0.15)
    st = read_state(bdf, upstream, args)
    log("[%s] VERIFIED: GPU LNKSTA=%s gen%d width=x%d | upstream LNKSTA=%s gen%d width=x%d | LNKCAP=%s LNKCAP2=%s LINKCFG=%s PPCI_WIDTH=%s" %
        (bdf, w.h(st["gpu_lnksta"]), st["gpu_speed"], st["gpu_width"], w.h(st["up_lnksta"]), st["up_speed"], st["up_width"],
         w.h(st["lnkcap"]), w.h(st["lnkcap2"]), w.h(st["linkcfg"]), w.h(st["ppci_width"])))
    if not (st["gpu_speed"] == 2 and st["gpu_width"] == 16 and st["up_speed"] == 2 and st["up_width"] == 16):
        raise RuntimeError("final verification failed: %s" % st)
    return st


def main():
    os.makedirs(WORKDIR, exist_ok=True)
    log("===== boot x16 automation start =====")
    targets = load_targets()
    log("configured targets: %s (config=%s)" % (targets, CONFIG_PATH))
    status = {"time": datetime.datetime.now().isoformat(), "config": CONFIG_PATH, "targets": {}}
    active = []
    ok_all = False
    try:
        active = stop_monitors()
        log("services that were active and will be restored: %s" % active)
        for bdf, upstream in targets:
            try:
                st = bring_up_one(bdf, upstream, active)
                status["targets"][bdf] = {"ok": True, "state": st}
            except Exception as e:
                log("[%s] !!!! FAILED: %s: %s" % (bdf, type(e).__name__, e))
                for line in traceback.format_exc().splitlines():
                    log("[%s] traceback: %s" % (bdf, line))
                status["targets"][bdf] = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        ok_all = bool(status["targets"]) and all(v.get("ok") for v in status["targets"].values())
    except Exception as e:
        log("!!!! FATAL orchestration error: %s: %s" % (type(e).__name__, e))
        for line in traceback.format_exc().splitlines():
            log("traceback: %s" % line)
        status["fatal"] = str(e)
    finally:
        try:
            restart_services(active)
        except Exception as e:
            log("restart_services error: %s" % e)
        status["finished"] = datetime.datetime.now().isoformat()
        status["ok"] = ok_all
        try:
            with open(STATUSFILE, "w") as f:
                json.dump(status, f, indent=1)
        except OSError:
            pass
        log("===== boot x16 automation finish: %s =====" % ("SUCCESS" if ok_all else "INCOMPLETE/FAILED"))
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
