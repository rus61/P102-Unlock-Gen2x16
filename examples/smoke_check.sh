#!/usr/bin/env bash
# Post-boot acceptance summary. Read-only with respect to hardware.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
if [[ $EUID -ne 0 ]]; then echo "run as root (sudo)" >&2; exit 1; fi
echo '=== services ==='
systemctl is-enabled p102-x16-boot.service p102-gen2d.service 2>&1 || true
systemctl is-active p102-x16-boot.service p102-gen2d.service nvidia-persistenced.service lactd.service netdata.service 2>&1 || true
echo '=== boot status ==='
if [[ -r /run/p102-x16-boot.status ]]; then cat /run/p102-x16-boot.status; else echo 'no /run/p102-x16-boot.status'; fi
echo '=== NVIDIA PCIe links ==='
rc=0
for p in $(lspci -Dn | awk '$3=="10de:1b07"{print $1}'); do
  printf '%-14s ' "$p"
  s=$(cat "/sys/bus/pci/devices/$p/current_link_speed" 2>/dev/null || echo '?')
  w=$(cat "/sys/bus/pci/devices/$p/current_link_width" 2>/dev/null || echo '?')
  echo "$s x$w"
done
echo '=== nvidia-smi (may cache link generation) ==='
nvidia-smi --query-gpu=index,uuid,pci.bus_id,pcie.link.gen.gpucurrent,pcie.link.width.current,memory.used,utilization.gpu --format=csv 2>&1 || rc=1
echo '=== read-only hardware probe (brief) ==='
python3 "$ROOT/scripts/p102_readonly_probe.py" | grep -E '^GPU |^Found |sysfs current_link|LNKSTA\(hardware\)|^upstream bridge:|BAR0 mirror fingerprint' || rc=1
echo '=== kernel errors (should be empty) ==='
if dmesg | grep -iE 'NVRM: Xid|fallen off|PCIe Bus Error|Uncorrected|AER:.*error'; then rc=1; else echo 'none matched'; fi
echo '=== boot log key lines ==='
journalctl -u p102-x16-boot.service -b --no-pager 2>/dev/null | grep -E 'VERIFIED|FAILED|finish' | tail -10 || true
exit $rc
