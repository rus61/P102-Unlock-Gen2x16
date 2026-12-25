#!/usr/bin/env bash
# Install the Gen2 keeper and optional automatic boot-time x16 on systemd Linux.
# Usage: sudo ./install.sh --x16 BDF1[,BDF2,...]
#        sudo ./install.sh --keep-gen2-only
set -euo pipefail
if [[ $EUID -ne 0 ]]; then echo "Run as root (sudo)." >&2; exit 1; fi
if [[ $# -lt 2 ]]; then echo "Usage: $0 --x16 BDF1[,BDF2,...] | --keep-gen2-only" >&2; exit 1; fi
MODE="$1"; VALUE="${2:-}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
[[ -f /etc/systemd/system/p102-gen2d.service || -d /run/systemd/system ]] || { echo "systemd Linux required" >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 required" >&2; exit 1; }
install -o root -g root -m 0755 "$SCRIPT_DIR/p102_readonly_probe.py" /usr/local/sbin/p102_readonly_probe.py
install -o root -g root -m 0755 "$SCRIPT_DIR/p102_width_try.py" /usr/local/sbin/p102_width_try.py
install -o root -g root -m 0755 "$SCRIPT_DIR/p102_gen2d.py" /usr/local/sbin/p102-gen2d.py
install -o root -g root -m 0755 "$SCRIPT_DIR/p102-x16-boot.py" /usr/local/sbin/p102-x16-boot.py
install -o root -g root -m 0755 "$SCRIPT_DIR/p102_configure.py" /usr/local/sbin/p102_configure.py
install -o root -g root -m 0644 "$ROOT/systemd/p102-gen2d.service" /etc/systemd/system/p102-gen2d.service
install -o root -g root -m 0644 "$ROOT/systemd/p102-x16-boot.service" /etc/systemd/system/p102-x16-boot.service
mkdir -p /var/lib/p102-x16 /etc/p102-x16
if [[ "$MODE" == "--keep-gen2-only" ]]; then
  systemctl disable p102-x16-boot.service >/dev/null 2>&1 || true
  echo "Installed Gen2 keeper only; boot x16 automation is disabled."
elif [[ "$MODE" == "--x16" && -n "$VALUE" ]]; then
  python3 /usr/local/sbin/p102_configure.py --x16 "$VALUE" --output /etc/p102-x16/targets.json
  systemctl enable p102-x16-boot.service
  echo "Boot x16 automation enabled for: $VALUE"
  echo "It will run on next reboot. For immediate activation of the tested script, run it directly:"
  echo "  sudo python3 /usr/local/sbin/p102-x16-boot.py"
else
  echo "Usage: $0 --x16 BDF1[,BDF2,...] | --keep-gen2-only" >&2; exit 1
fi
systemctl daemon-reload
systemctl enable --now p102-gen2d.service
echo "Installed. Read /var/log/p102-x16-boot.log and: systemctl status p102-gen2d p102-x16-boot"
