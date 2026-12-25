#!/usr/bin/env python3
"""Discover P102-100 endpoints and write the boot x16 target JSON.

Run as root. Read-only with respect to PCI hardware. The --x16 list contains
only cards that have ALREADY passed the physical AC-coupling rework checklist;
this tool does not decide whether soldering is present or correct.
"""
import argparse
import json
import os
import re
import sys

VID, DID = "0x10de", "0x1b07"
BDF_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")


def read(path):
    with open(path, "r") as f:
        return f.read().strip().lower()


def discover(root="/sys"):
    out = []
    base = os.path.join(root, "bus/pci/devices")
    for bdf in sorted(os.listdir(base)):
        d = os.path.join(base, bdf)
        try:
            if read(d + "/vendor") != VID or read(d + "/device") != DID:
                continue
            real = os.path.realpath(d)
            up = os.path.basename(os.path.dirname(real))
            driver = os.path.basename(os.path.realpath(d + "/driver")) if os.path.exists(d + "/driver") else "unbound"
            speed = open(d + "/current_link_speed").read().strip() if os.path.exists(d + "/current_link_speed") else "?"
            width = open(d + "/current_link_width").read().strip() if os.path.exists(d + "/current_link_width") else "?"
            out.append({"gpu": bdf, "upstream": up if BDF_RE.match(up) else None,
                        "driver": driver, "speed": speed, "width": width})
        except OSError as e:
            print("warning: cannot inspect %s: %s" % (bdf, e), file=sys.stderr)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--list", action="store_true", help="only print discovered topology; write nothing")
    ap.add_argument("--x16", default="", help="comma-separated GPU BDFs approved for physical x16 (e.g. 0000:51:00.0,0000:8a:00.0)")
    ap.add_argument("--output", default="/etc/p102-x16/targets.json")
    args = ap.parse_args()
    found = discover()
    if not found:
        print("No NVIDIA P102-100 (10de:1b07) found")
        return 1
    print("Discovered P102-100 cards:")
    for x in found:
        print("  gpu=%s upstream=%s driver=%s current=%s x%s" %
              (x["gpu"], x["upstream"] or "UNKNOWN", x["driver"], x["speed"], x["width"]))
    if args.list:
        return 0
    wanted = [x.strip().lower() for x in args.x16.split(",") if x.strip()]
    if not wanted:
        print("ERROR: --x16 requires at least one approved BDF; use --list to inspect only")
        return 2
    by_gpu = {x["gpu"]: x for x in found}
    targets = []
    for gpu in wanted:
        if not BDF_RE.match(gpu) or gpu not in by_gpu:
            print("ERROR: %s is not a discovered 10de:1b07 endpoint" % gpu)
            return 3
        up = by_gpu[gpu]["upstream"]
        if not up:
            print("ERROR: cannot determine parent root port for %s" % gpu)
            return 4
        if {"gpu": gpu, "upstream": up} not in targets:
            targets.append({"gpu": gpu, "upstream": up})
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    text = json.dumps({"targets": targets}, indent=2) + "\n"
    with open(args.output, "w") as f:
        f.write(text)
    print("Wrote %s:\n%s" % (args.output, text), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
