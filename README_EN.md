# P102-100: Gen2 x4 and physical Gen2 x16 on Linux

[Русская версия](README.md) · **English version**

> **Attribution.** All work — research, development, testing, measurements, documentation, and publication — was performed with the assistance of **DeepSeek-V4.1-Flash-1214**.

A practical handbook and reproducible toolkit for NVIDIA P102-100 (`10de:1b07`) on Linux: moving a stock card from Gen1 x4 to **Gen2 x4**, validating and bringing up **physical Gen2 x16** after hardware rework, keeping the link at speed, and enabling x16 automatically at boot.

This is **not a VBIOS modification, not an `nvidia.ko` patch, and not a driver replacement**: the tools temporarily modify the advertised PCIe capabilities and link-training registers through PCI config space and MMIO. A keeper corrects the speed that the NVIDIA driver periodically resets. Every change is **volatile** and disappears on power-off/reboot; a boot script is used to restore it.

> **Fundamental limit.** Software cannot create more physical lanes than are routed and electrically connected. A stock P102-100 is physically x4. Achieving **x16** requires hardware rework of the link — in our case adding the missing AC-coupling capacitors — with sound signal integrity. The software does not add missing lanes and cannot guarantee that a particular card, slot, or riser is capable of training x16.

## 1. Results verified on hardware

With `p102-x16-boot.service` enabled, the server completes a full reboot and reaches the working state without manual intervention:

| Card / upstream root | Hardware link | H2D / D2H, pinned 256 MiB ×10 | Data check |
|---|---|---|---:|
| `0000:51:00.0` / `0000:50:02.0` | **Gen2 x16**, `LNKSTA 0x1102 / 0x3102` | **6.428 / 6.711 GB/s** | PASS |
| `0000:8a:00.0` / `0000:89:02.0` | **Gen2 x16**, `LNKSTA 0x1102 / 0x3102` | 6.532 / 6.711 GB/s; another run 6.481 / 6.706 GB/s | PASS |
| `0000:c3:00.0`, x4 riser | Gen2 x4, `LNKSTA 0x1042` | steady-state H2D/D2H ~1.5–1.7 GB/s | PASS |
| `0000:c4:00.0`, x4 riser | Gen2 x4, `LNKSTA 0x1042` | steady-state H2D/D2H ~1.5–1.7 GB/s | PASS |

What has been verified:

- stock P102-100 cards on x4 risers move from Gen1 x4 to Gen2 x4 and are kept there by the keeper; CUDA H2D/D2H improves from roughly 0.82–0.855 to ~1.6–1.71 GB/s;
- after proper hardware rework and the cold-width protocol, two cards achieved physical **Gen2 x16** and **6.4–6.7 GB/s** — about four times the Gen2 x4 result;
- full validation of 67,108,864 words in each H2D and D2H direction passes with zero mismatches, the CUDA kernel runs, and the link remains Gen2 x16;
- a real reboot with `p102-x16-boot.service` enabled finished with `Result=success` in ~22 s; the keeper then brought both x4 cards up to Gen2 x4 and kept both x16 cards at x16;
- `cuda_bw` now selects the GPU from the supplied PCI BDF instead of always using a zero ordinal; this was verified on all four cards.

## 2. Requirements

### 2.1. Hardware

- The GPU must be **NVIDIA P102-100, PCI ID `10de:1b07`** (reference: GP102 A1, 10240 MiB). Other Pascal/CMP cards (P104, P106, CMP100-100, etc.) may share registers but **were not tested in this project**; do not run the protocol on another ID.
- **Gen2 x4** only needs a stock card and a root port supporting 5.0 GT/s. A physical x4 riser does not prevent Gen2 x4.
- For **x16**:
  - the card must be modified in hardware: on the reference boards the missing series AC-coupling capacitors on the upper-lane lines were added. Exact locations and values depend on the PCB revision — consult your board, verified photos of the same rework, and schematics. This project does not invent a universal list of component positions;
  - the slot and riser must physically carry all 16 lanes. x16 through an x4 riser is impossible regardless of soldering;
  - the root port (or upstream bridge) must advertise Gen2 and at least x16 width and support Link Disable/Retrain/TLS correctly. The reference used Intel Ice Lake root ports (`060400`, Gen4 x16, `LNKCAP 0x057A4104` and `0x0D7A4104`). **PLX/PCIe switches, Thunderbolt, non-standard root ports, and adapters were not tested**;
  - BIOS/UEFI must not force the slot to Gen1/x4; `Auto` PCIe speed and Above 4G Decoding are recommended.
- After soldering, use ESD protection, microscope inspection, checks for shorts/opens, correct value and series connection of each added capacitor, RLC/LCR verification, and flux cleaning. Solder only with power completely removed.
- **Theoretical possibility of soldering problems.** A poor joint, microcrack, open circuit, or incorrectly installed capacitor can impair high-speed signal integrity on the upper lanes. In that case the x16 declaration may be accepted while physical training fails or becomes unstable. Possible consequences: the GPU remains in `training=1`, its config space/MMIO may become inaccessible (`0xFFFFFFFF`), the root port reports width x16 without a working endpoint, `LinkDisable` may fail to clear, and correctable PCIe/AER errors can appear. A reboot may be needed; aggressive repeated writes to the root port could worsen a hang, up to losing server availability. This is why the protocol below is a single gentle attempt with a quiet interval, not a write storm. This is a general warning about potential consequences, not a report of a particular incident in this project.
- Risk notice: temporary writes to raw config/MMIO are outside NVIDIA/PCI-SIG support. The worst case includes an unavailable GPU/root port until reboot, sporadic PCIe errors, a system hang, or data corruption. Use a test server with physical access.

### 2.2. Software

- x86_64 Linux with systemd for boot automation, root access.
- **Tested:** Ubuntu-like kernel `7.0.0-48-generic`, NVIDIA `580.196.07`, modules `nvidia`, `nvidia-drm`, `nvidia-modeset`, `nvidia_uvm`; Python 3 standard library only, `mmap` of `config`/`resource0`. `iomem=relaxed` was not required, VBIOS/driver were not modified, Secure Boot was disabled in the reference setup, lockdown was `[none]`. With lockdown enabled writes may be denied — this project does not bypass that.
- Python 3.8+; `pciutils` and `psmisc` (`fuser`) for diagnostics; `nvcc`/CUDA runtime for building the tester and for CUDA initialization (`libcuda.so.1` must be available).
- PCI config/resource0 must be accessible O_RDWR as root. The NVIDIA driver must be loaded and bound to the cards.
- `nvidia-persistenced`, `lactd`, `netdata` (its `nvidia-smi` child), `nvtop`, and GNOME `resources` hold `/dev/nvidia*` and block unbind. The boot script runs before them; for manual tests they must be stopped/released.

## 3. Repository layout

| Path | Purpose |
|---|---|
| [scripts/p102_readonly_probe.py](scripts/p102_readonly_probe.py) | Fully read-only discovery of BDF, upstream port, PCIe capability, LNKCAP/LNKSTA/LNKCAP2/TLS and BAR0 registers. Run first. |
| [scripts/p102_gen2d.py](scripts/p102_gen2d.py) | Keeper: brings up/retains Gen2 and preserves the width encoded in `0x8C040[31:27]` (x4 stays x4, trained x16 stays x16). |
| [scripts/p102_width_try.py](scripts/p102_width_try.py) | Manual width tool: `status`, `arm16`, `detect`, `fixbars`, `promote`, etc. |
| [scripts/p102-x16-boot.py](scripts/p102-x16-boot.py) | Automatic boot-time cold-width x16 for a JSON list of cards. |
| [scripts/p102_configure.py](scripts/p102_configure.py) | Discovers local BDFs and upstream ports and writes `/etc/p102-x16/targets.json` for the approved x16 list. |
| [scripts/install.sh](scripts/install.sh) | Installs scripts/units with `--keep-gen2-only` or `--x16 BDF1,BDF2,...`. |
| [scripts/cuda_bw.cu](scripts/cuda_bw.cu) | Pinned CUDA H2D/D2H benchmark, full data validation, and kernel check; BDF is the authoritative GPU selector. |
| [systemd/p102-gen2d.service](systemd/p102-gen2d.service), [systemd/p102-x16-boot.service](systemd/p102-x16-boot.service) | Keeper daemon and boot-time oneshot unit. |
| [tests/](tests/) | Standalone tests requiring no real hardware. |
| [docs/HARDWARE.md](docs/HARDWARE.md) | Hardware requirements, theoretical soldering risks, diagnostics (Russian). |
| [docs/SOURCES.md](docs/SOURCES.md) | Official and community primary sources with scope caveats (Russian). |
| [README_EN.md](README_EN.md) | This full English translation of the handbook. |

## 4. Quick start

```bash
git clone https://github.com/rus61/P102-Unlock-Gen2x16.git
cd P102-Unlock-Gen2x16

# 1. Writes nothing to hardware: save the log and check your BDFs/root ports.
sudo python3 scripts/p102_readonly_probe.py | tee probe-before.txt
python3 scripts/p102_configure.py --list

# 2. Gen2 x4 only for stock cards (no soldering).
sudo bash scripts/install.sh --keep-gen2-only

# 3. For N hardware-modified, verified x16 cards, list ONLY their BDFs:
sudo bash scripts/install.sh --x16 0000:51:00.0,0000:8a:00.0
# Installation does not train immediately. Test without reboot:
sudo python3 /usr/local/sbin/p102-x16-boot.py
# Then perform the reboot validation in section 9.
```

For an immediate test run `sudo python3 /usr/local/sbin/p102-x16-boot.py`: the script stops and restores active keeper/monitors itself. The normal boot stage now runs **after** the keeper: keeper first brings the cards to warm Gen2 x4, then the service waits 20s and performs cold-width training; details in section 9.

## 5. Stage 1. Read-only discovery

```bash
sudo python3 scripts/p102_readonly_probe.py | tee probe-before.txt
```

For every card verify:

- `GPU ... 10de:1b07`, driver `nvidia`;
- `upstream bridge: DDDD:BB:DD.F` is found — tools need this BDF; it differs by platform and slot;
- `sysfs current_link_speed/width` and hardware `LNKSTA`: stock reference was `2.5 GT/s PCIe x4`, `LNKSTA=0x1041`, `LNKCAP=0x00453C41`;
- the root port's `LNKCAP` supports at least Gen2 and `max_width=x16`; `LNKCTL` exposes LinkDisable/Retrain (bits 4/5); `LNKCTL2.TLS` is readable/writable;
- `BAR0 read-only mmap: OK`, `resource0` is large enough; `BAR0 mirror fingerprint: MATCH` for LNKCAP/LNKCAP2/LNKCTLSTA.

If the probe finds no PCIe capability, BAR0 cannot be mapped, upstream is not a root port, or key values differ — stop. The recipe is validated only for the described family and conditions. `arm16` saves the original config/BAR snapshot; `fixbars` uses it to restore decoding.

## 6. Stage 2. Gen2 x4 without soldering and the keeper

```bash
sudo bash scripts/install.sh --keep-gen2-only
systemctl status p102-gen2d.service --no-pager
sudo journalctl -u p102-gen2d.service -b --no-pager | grep -E 'attached|RECOVERED|applying'
```

`p102_gen2d.py` finds all bound `10de:1b07` devices and remembers **the expected width from `LINKCFG[31:27]`**: 4 for stock cards/risers, 16 for an already-trained x16 card. It is read-only in steady state. When the driver resets link speed it rewrites only the permitted speed bits `0x8C040[19:18]`, applies the short live group if needed, and performs a bounded root-port retrain. It never changes width bits, never writes COMMIT, never resets/unbinds. Useful options: `--dry-run`, `--bdf`, `--duration`.

```bash
for p in $(lspci -Dn | awk '$3=="10de:1b07"{print $1}'); do
  printf '%-14s ' "$p"; cat /sys/bus/pci/devices/$p/current_link_speed /sys/bus/pci/devices/$p/current_link_width | tr '\n' ' '; echo
done
sudo dmesg | grep -iE 'NVRM: Xid|fallen off|PCIe Bus Error|Uncorrected|AER:.*error' || true
```

Expected: `5.0 GT/s PCIe 4`. `nvidia-smi` may **cache** an old `gen.current=1`; trust hardware `LNKSTA`, sysfs/probe, and measured throughput. Before manual width experiments stop the keeper (`systemctl stop p102-gen2d.service`): write phases intentionally honor its flock at `/run/p102-gen2d.lock`.

## 7. Stage 3. Hardware rework for x16

See [docs/HARDWARE.md](docs/HARDWARE.md) for details. Summary:

1. Power down the server, remove the card, ground yourself. Stock P102-100 boards lack the full set of upper-lane AC-coupling capacitors. Community sources for CMP/P104/P102 describe adding missing parts; verify your PCB revision, positions, values, and series connection against trustworthy photos of the same board. This project is not a substitute for schematics or a repair manual.
2. Solder carefully: ESD protection, flux, proper heat, no bridges. Afterwards check every added capacitor with RLC/LCR for value, open/short, and accidental bridges.
3. Install the card in a slot/riser that physically carries x16 lanes and has a suitable root port. Cards on x4 risers stay stock x4 and must not be put into the x16 boot target list.
4. Even after rework the card still starts at x4: hardware readiness only enables subsequent x16 training. Use the manual protocol or boot automation.

**Theoretical diagnosis of soldering problems.** If x16 training fails, causes fall into two groups: card/soldering (open, short, wrong value, poor joint) or slot/riser/root port (missing lanes, BIOS limitation, incompatible switch). To localize the fault, swap cards and compare behavior: if the problem follows the card, inspect its soldering; if it stays with the slot, inspect slot/riser/BIOS. This is a general method, not a report of a particular incident.

## 8. Stage 4. Manual cold-width x16 protocol

**When:** one card at a time, in a maintenance window without active GPU work. For routine reproduction the boot script in section 9 is easier; the manual protocol is for understanding and debugging. Run as root; substitute your `BDF`, `UPSTREAM`; `WORK=/var/lib/p102-x16`; build `cuda_bw` (section 10).

```bash
B=0000:8a:00.0; UP=0000:89:02.0; WORK=/var/lib/p102-x16
sudo systemctl stop p102-gen2d.service nvidia-persistenced.service lactd.service netdata.service || true
sudo fuser -v /dev/nvidia* || true   # release user holders gracefully
sudo mkdir -p "$WORK"

# 1. Warm snapshot + declare max-width x16 (still physically x4).
sudo python3 /usr/local/sbin/p102_width_try.py arm16 --bdf "$B" --upstream "$UP" --workdir "$WORK" --observe-s 0.2

# 2. Unbind only this GPU. If unbind hangs there is a holder; reboot.
sudo sh -c "echo $B > /sys/bus/pci/drivers/nvidia/unbind"
# 3. Reset endpoint and restore command/BAR.
sudo sh -c "echo 1 > /sys/bus/pci/devices/$B/reset"
sudo python3 /usr/local/sbin/p102_width_try.py fixbars --bdf "$B" --upstream "$UP" --workdir "$WORK"

# 4. Before NVIDIA init write width=16; expected 0x20089000 -> 0x80089000.
sudo python3 /usr/local/sbin/p102_width_try.py arm16 --allow-cold --bdf "$B" --upstream "$UP" --workdir "$WORK" --observe-s 0.2

# 5. ONE Detect with a quiet interval; do not repeat writes if it hangs.
sudo python3 /usr/local/sbin/p102_width_try.py detect --bdf "$B" --upstream "$UP" --workdir "$WORK" \
  --hold-ms 200 --post-clear-wait 4 --poll-s 4 --attempts 4 | tee "detect-${B//:/_}.log"
```

Warm `arm16` saves `backups/prewidth_*.json`, writes `0x8C040 0x20545800→0x80545800` (width code only), gives `LNKCAP maxwidth x16`, but `LNKSTA` remains x4. Cold `arm16` before driver init expects `0x20089000` and writes `0x80089000`, readback OK.

**Successful Gen1 x16 training:** `GPU_LNKSTA=0x1101`, `UP_LNKSTA=0x3101`, training=0, `X16 TRAINED at Gen1`. The built-in promotion attempt then sees the stale mmap BAR (`0xFFFFFFFF`, COMMIT) and returns code1 with `RESULT: width changed but Gen2 promotion not confirmed`. That is expected: BAR must be restored after Detect; code1 here is not a training failure.

**Possible physical-training failure:** `GPU_LNKSTA=0xFFFF`, training=1, GPU config space returns `0xFFFFFFFF`, root `LNKSTA=0x1101` (width16 only on the root side), root `LNKCTL=0x0C50` (LinkDisable did not clear). Theoretical causes include poor contact/open circuit/improper capacitor soldering, missing lanes in the riser, or an incompatible root port. Do not repeat writes: one controlled reboot, then hardware diagnostics from section 7.

On success:

```bash
# 6. Restore command/BAR after Detect; bind nvidia; short CUDA initialization.
sudo python3 /usr/local/sbin/p102_width_try.py fixbars --bdf "$B" --upstream "$UP" --workdir "$WORK"
sudo sh -c "echo $B > /sys/bus/pci/drivers/nvidia/bind"
./cuda_bw 0 16 1 "$B" 0      # first argument is ignored when BDF is present
# Expected: Gen1 x16 (~3.2 GB/s), data=PASS; after init LINKCFG=0x80085800 for width16.

# 7. Latch Gen2 keeping width code 16, TLS=2, root retrain.
sudo python3 /usr/local/sbin/p102_width_try.py promote --bdf "$B" --upstream "$UP" --workdir "$WORK" --poll-s 1.5 --attempts 4
sudo python3 /usr/local/sbin/p102_width_try.py status --bdf "$B" --upstream "$UP" --workdir "$WORK"
```

Success criteria for x16:

```text
LNKCAP GPU=0x00454D02 (maxspeed Gen2, maxwidth x16), LNKCAP2=0x06, EXP_HEAD v2
LNKCTL2 GPU TLS=2, upstream TLS=2
LNKSTA GPU=0x1102 (Gen2 x16 training=0), root=0x3102 (Gen2 x16)
0x8C040=0x80045800 (width code16, SPEED Gen2, COMMIT=0)
0x8C080 PPCI_2.WIDTH=0x00001010
sysfs: 5.0 GT/s PCIe, width 16
```

Then restart `p102-gen2d`, `nvidia-persistenced`, `lactd`, `netdata`. `arm16`/`detect`/`promote` require the keeper to be stopped. Without the keeper width x16 usually survives speed resets, but the keeper is what maintains stable Gen2 speed.

### Register model (empirical)

The P102-100/GP102 model agrees with open Nouveau code, which exposes `0x8C040` SPEED[19:18], `0x8C1C0` PL_LINK_RATE, and Gen1/2/3 encodings ([gk104.c](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/plain/drivers/gpu/drm/nouveau/nvkm/subdev/pci/gk104.c)). Names of closed fields come from experiments/community and are not official NVIDIA documentation.

- `BAR0 0x8C040 LINK_CONFIG`: `[31:27]` width code (4/16), `[19:18]` speed (2=vendor Gen1 request, 1=Gen2), bit0 COMMIT — **never set it**. Warm `arm16` changes width only; `promote` changes speed only. Before init at width16 we observed `0x20089000`; after NVIDIA init, `0x80085800`.
- `LNKCTL2.TLS`: root starts at2, temporarily1 during Detect; GPU TLS=1 before init; after promote TLS=2 on both ends.
- Root `LNKCTL 0x0C40`: LinkDisable is bit4 (`0x10`), Retrain Link bit5 (`0x20`, self-clearing). Detect: `0x0C40→0x0C50` for200ms→`0x0C40`, then a quiet interval. Retrain: `0x0C40→0x0C60`.
- Short live group after CUDA init: `LTSSM trigger [0x8872C] 0→6`, `PUNITS.PCI [0x2241C] 0→0x81`, `PRIV_MISC_1 [0x8841C] 0xC0B46500→0xC0B40500`, `LINKCFG` speed→Gen2, `PL_LINK_RATE [0x8C1C0] 0x00110036→0x00120036`, `VSEC_HIERARCHY [0x88610]→1`; then Root Retrain. Every write is read back. `CYA_0 0x8C2C0` and `UNK300 0x8C300` already had required bits in the reference and were not changed.
- Closed values `C0B46500/0x81` were observed for this GP102/driver combination. The script checks preconditions and never writes sentinel values (`0xFFFFFFFF`/`DEADBEEF`/COMMIT=1). Another revision may differ; do not force values blindly.

## 9. Stage 5. Automatic x16 at boot

`p102-x16-boot.service` is a oneshot, `enabled`, `WantedBy=multi-user.target`, `After=p102-gen2d.service`, `Wants=p102-gen2d.service`, `Before=display-manager.service graphical.target`. Keeper starts first and, during its normal 10s startup delay, brings all cards into the **warm Gen2 x4** state. The boot service then waits `ExecStartPre=/usr/bin/sleep 20` seconds and begins x16 training. The script stops active keeper/monitors, works from the warm configuration, and restores the services. This ordering matters: an early attempt on the raw firmware/driver state (`root LNKCTL2 TLS=4`, `GPU PL_RATE=0x00030036`) was unreliable after warm resets; after warm normalization by the keeper both cards train reliably on the first attempt. Do not replace this with a manual “Before=… monitors” ordering without revalidation on your hardware.

For every pair from the JSON config the script:

1. Waits for NVIDIA and `10de:1b07` to be bound.
2. Saves a fresh config/BAR snapshot under `/var/lib/p102-x16/backups`.
3. Stops only managed services that are actually active; checks that no process holds `/dev/nvidia*`, otherwise refuses to unbind.
4. Unbinds the target GPU → sysfs reset → `fixbars` → cold `arm16` (`0x20089000→0x80089000`).
5. Detect: TLS1, LinkDisable200ms, one clear, quiet interval4s; verifies Gen1 x16 from config space.
6. `fixbars` → bind `nvidia`.
7. Performs CUDA initialization in a **separate short-lived child process** through `ctypes`/`libcuda`; the child must exit before promotion. A live process holding CUDA contexts prevents Gen2 from sticking (the driver restores the Gen1 speed request during retrain) and keeps `/dev/nvidia*` open, blocking unbind of the next card.
8. After the child exits waits1s, applies the Gen2 group with widthcode16 and Root Retrain; verifies `speed=2,width=16,training=0` on the GPU and upstream and `PPCI_WIDTH=0x1010`.

systemd then starts `p102-gen2d` (`After=… p102-x16-boot.service`, internal delay10s) and monitors. The keeper retains trained x16 cards and brings other P102 cards up as Gen2 x4.

### Configuration for any layout

```bash
python3 scripts/p102_configure.py --list
# Example: gpu=0000:51:00.0 upstream=0000:50:02.0 ...
```

The x16 target list must contain **only hardware-verified cards in slots with x16 lanes**. The number is arbitrary (1,2,3,…); BDFs and upstream ports depend on the motherboard. `/etc/p102-x16/targets.json`:

```json
{
  "targets": [
    {"gpu": "0000:51:00.0", "upstream": "0000:50:02.0"},
    {"gpu": "0000:8a:00.0", "upstream": "0000:89:02.0"}
  ]
}
```

Template: [examples/targets.json](examples/targets.json). If the file is absent, built-in reference-server defaults are used — **always create your own config on another server**. To generate and install:

```bash
sudo python3 scripts/p102_configure.py --x16 0000:51:00.0,0000:8a:00.0
sudo bash scripts/install.sh --x16 0000:51:00.0,0000:8a:00.0
```

- Do **not** list cards on x4 risers: the keeper brings them up as Gen2 x4. Mistakenly listing such a card as an x16 target can lead to incomplete training and an unavailable endpoint until reboot.
- `--keep-gen2-only` installs only the keeper for all P102 cards, with no boot x16.
- Disable the boot task: `sudo systemctl disable p102-x16-boot.service` (until reboot the unit may remain active-exited; the keeper still maintains current speed).
- Moved slots or added a card → rerun `p102_configure.py --x16 …`, then reboot.

### Boot validation

```bash
systemctl status p102-x16-boot.service p102-gen2d.service --no-pager
systemctl is-enabled p102-x16-boot.service p102-gen2d.service
cat /run/p102-x16-boot.status
sudo journalctl -u p102-x16-boot.service -b --no-pager | grep -E 'VERIFIED|FAILED|finish'
sudo journalctl -u p102-gen2d.service -b --no-pager | grep -E 'attached|RECOVERED|applying|ACCESS ERROR'
```

Success: `Result=success`, `ExecMainStatus=0`, for each target `VERIFIED: GPU LNKSTA=0x1102 gen2 width=x16 | upstream LNKSTA=0x3102 gen2 width=x16`, and `/run/p102-x16-boot.status` contains `"ok": true`. The keeper logs `RECOVERED Gen2 x16` for x16 and `RECOVERED Gen2 x4`/`applying short live group` for x4. In the reference the boot stage took ~22s and keeper initial setup finished by ~30s from start. Log: `/var/log/p102-x16-boot.log`. On failure a target is marked `FAILED` with traceback, remaining targets are still attempted, and the keeper still starts. Avoid automatic reboot loops; investigate soldering/slot instead.

Manual test without reboot: run **directly** `sudo python3 /usr/local/sbin/p102-x16-boot.py` while services are active; the script stops/restores them itself. Expected: `boot x16 automation finish: SUCCESS`. A follow-up reboot is required to validate normal systemd ordering.

Removal/rollback:

```bash
sudo systemctl disable p102-x16-boot.service
sudo rm -f /etc/systemd/system/p102-x16-boot.service /usr/local/sbin/p102-x16-boot.py /var/lib/p102-x16/targets.json
sudo rm -rf /var/lib/p102-x16        # only if backups are no longer needed
sudo systemctl daemon-reload
# keeper can remain (Gen2 x4), or remove it:
# sudo systemctl disable --now p102-gen2d.service
# sudo rm -f /etc/systemd/system/p102-gen2d.service /usr/local/sbin/p102-gen2d.py
```

Reboot restores cold PCIe settings; changes are never written to VBIOS/driver. Without the boot unit cards start in stock state; the keeper only brings Gen2 x4 within the declared width.

## 10. Stage 6. CUDA tester and measurements

```bash
nvcc -O2 -arch=sm_61 -o cuda_bw scripts/cuda_bw.cu
# or: bash examples/build_cuda_bw.sh
```

`sm_61` is compute capability 6.1 (GP102); `-arch=native` or `-gencode arch=compute_61,code=sm_61` are alternatives.

```text
./cuda_bw <legacy_hint> <MiB> <iters> <sysfs_bdf> [hold_s] [min_seconds_per_dir] [progress_s]
```

**The fourth BDF argument is the authoritative selector.** The program enumerates CUDA devices, matches PCI domain/bus/device to the BDF, and calls `cudaSetDevice` with the matching ordinal. The first argument is retained for CLI compatibility and ignored when BDF is supplied; a mismatch prints `NOTE: legacy first argument … ignored as selector`. Output begins with `target: sysfs BDF=… -> CUDA ordinal=N` and `device=… pci=…` — confirm the intended card is being tested. Without BDF, the legacy ordinal-only form derives sysfs BDF from the selected CUDA device properties. The old tool always called `cudaSetDevice(argv[1])`: with `0 … 0000:c4:00.0` it loaded GPU0 x16 while reading sysfs from c4 — explaining impossible ~6.6 GB/s “on x4”. This is fixed and verified on all four cards.

- `iters`: minimum iterations per direction; `0` means no iteration limit.
- `min_seconds_per_dir`: minimum seconds separately for H2D and D2H; `300` means about 5min H2D + 5min D2H + checks.
- `progress_s`: progress-line interval; `hold_s`: hold after copies.
- Each buffer is filled and fully checked; `mismatches=0`, `kernel touch … OK`, `data=PASS` are required. `off_gen2_samples` counts diagnostic samples where speed was not `5.0 GT/s PCIe` (the driver may briefly reset speed and the keeper restore it); `off_width_samples` counts samples differing from actual width after warmup. Use long runs for steady-state evaluation and check the final link.

```bash
B=0000:c4:00.0
./cuda_bw 0 64 3 "$B" 0 | tee "short-${B//:/_}.log"
./cuda_bw 0 128 0 "$B" 0 300 15 | tee "long-${B//:/_}.log"
# Two cards simultaneously — separate processes and log files:
./cuda_bw 0 128 0 0000:51:00.0 0 300 15 | tee long-51.log &
./cuda_bw 0 128 0 0000:8a:00.0 0 300 15 | tee long-8a.log &
wait
```

Reference ranges: Gen2 x16 — H2D ~6.43–6.63, D2H ~6.66–6.71 GB/s; Gen2 x4 — steady-state ~1.5–1.7 GB/s (the first short H2D after init may be lower due to brief driver speed reset); Gen1 x4 baseline ~0.82–0.855 GB/s. These are not guarantees for another platform.

## 11. Automated tests and acceptance checks

```bash
python3 -m py_compile scripts/p102_readonly_probe.py scripts/p102_width_try.py scripts/p102_gen2d.py scripts/p102-x16-boot.py scripts/p102_configure.py
python3 tests/test_readonly_probe.py
python3 tests/test_boot_config.py
bash -n scripts/install.sh examples/build_cuda_bw.sh examples/smoke_check.sh examples/test_cuda_bw.sh
```

`test_readonly_probe.py` creates synthetic sysfs/config/resource0 files and verifies decoding, upstream discovery, and the read-only invariant (SHA256 of all files before/after). `test_boot_config.py` verifies target parsing and rejects invalid configs. These test software logic, not hardware support. With `nvcc`, `scripts/cuda_bw.cu` must compile successfully.

After boot: `sudo bash examples/smoke_check.sh` (probe, sysfs, services, dmesg). For x16 expect two cards at `5.0 GT/s PCIe 16` (`LNKSTA 0x1102`); stock x4 cards at `5.0 GT/s PCIe 4` (`0x1042`); all services active; `dmesg` with no Xid/AER/Uncorrected; boot unit `Result=success`, status `"ok":true`.

Acceptance checks after training:

1. `p102_width_try.py status` → LW=16; root LNKCAP Gen2+x16; TLS2 both; `PPCI_WIDTH=0x1010`.
2. `nvidia-smi --query-gpu=index,uuid,pci.bus_id,pcie.link.gen.gpucurrent,pcie.link.width.current --format=csv` → after keeper usually `2,16`, but remember possible caching; hardware `LNKSTA` is authoritative.
3. `cuda_bw`: `device pci` matches BDF, `data=PASS`, full buffer/kernel validation, correct final width/speed.
4. `sudo dmesg | grep -iE 'NVRM: Xid|fallen off|PCIe Bus Error|Uncorrected|AER:.*error'` — no new errors.
5. `systemctl is-active p102-gen2d ...` — active; after CUDA init one or two `RECOVERED Gen2 x16 after ~20–40ms` or temporary `burst=2` are normal retention behavior as long as there is no `ACCESS ERROR` or exhausted burst.

## 12. Diagnostics and recovery

| Symptom | Meaning | Action |
|---|---|---|
| Before training `LNKCAP maxwidth x4`, `LNKSTA 0x1041` | Untrained/stock width | x4: use keeper. x16: hardware verification and protocol. |
| Warm arm16: LNKCAP maxwidth x16, LNKSTA x4/PPCI_WIDTH0x0404 | Declaration changed only | Normal warm step; cold reset/Detect is needed. |
| Detect: GPU `0xFFFF`, training=1, root `0x1101` width16, root LNKCTL `0x0C50` | Endpoint did not complete training; possible soldering/signal defect, missing riser lanes, incompatible root | One reboot. Check RLC/LCR, soldering, slot/riser; swapping cards may help localize. Do not hammer LinkDisable. |
| Detect Gen1x16 succeeds, promote does not stick | Live CUDA context keeps Gen1 speed request, or LINKCFG is not post-init | CUDA init must be a separate exited process; keeper stopped; post-init `0x8C040=0x80085800`; repeat promote. |
| Unbind hangs | Holders of `/dev/nvidia*` or bad GPU state | `fuser -v`; gracefully stop monitors/helpers; if endpoint stuck after failed Detect — reboot. |
| `nvidia-smi` says gen1, sysfs/probe says Gen2 | Telemetry cache | Trust `LNKSTA`, `current_link_speed`, `cuda_bw device pci`, and throughput. |
| After reboot all x4 | Boot unit disabled or no target | Inspect `systemctl status p102-x16-boot`, `/run/p102-x16-boot.status`, `/var/log/p102-x16-boot.log`, config. |
| x4 card reports ~6.5 GB/s | Old `cuda_bw` selected ordinal0 instead of BDF | Update `cuda_bw.cu`, rebuild; verify `target/device pci`, `off_width_samples`. |
| No permission for config/resource0 | Lockdown/driver/not root | Root, inspect `/sys/kernel/security/lockdown`, permissions; do not bypass restrictions. |
| Correctable AER Receiver Error | Possible signal-integrity/soldering/contact issue; uncorrected=0 does not mean harmless for x16 stability | Check RLC/soldering/slot, repeat acceptance tests; do not force retries. |

Emergency restore: stop boot/keeper, `sudo reboot`. All changes are volatile; VBIOS/driver are untouched. If a P102 does not reappear after reboot, inspect power, soldering, and seating physically.

## 13. License and responsibility

Code is provided under the [MIT License](LICENSE), “as is”, without warranty. This is experimental hardware-adjacent automation; you accept the risks of equipment/data damage and warranty loss. NVIDIA, PCI-SIG, and community authors are not affiliated with this repository. Before production use, have a qualified technician check the electrical design for your board revision and back up your data. Primary sources: [docs/SOURCES.md](docs/SOURCES.md) (in Russian).

**Attribution:** all research, development, testing, measurements, documentation, and publication work was performed with the assistance of **DeepSeek-V4.1-Flash-1214**.
