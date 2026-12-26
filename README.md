# P102-100: Gen2 x4 и физический Gen2 x16 на Linux

**Русская версия** · [English version](README_EN.md)

> **Авторство работ.** Все действия — исследование, разработка, тестирование, измерения, подготовка документации и публикация — произведены с помощью **DeepSeek-V4.1-Flash-1214**.

Практическое руководство и воспроизводимый набор инструментов для NVIDIA P102-100 (`10de:1b07`) на Linux: перевод штатной карты из Gen1 x4 в **Gen2 x4**, проверка и запуск **физического Gen2 x16** после аппаратной доработки, постоянное удержание скорости и автоматическое включение при загрузке.

Это **не модификация VBIOS, не патч `nvidia.ko` и не подмена драйвера**: инструменты временно меняют объявленные возможности PCIe и регистры обучения через config space/MMIO. Keeper исправляет скорость, которую драйвер NVIDIA периодически сбрасывает. Все изменения **волатильны** и исчезают после выключения/перезагрузки; для сохранения используется boot-скрипт.

> **Главное ограничение.** Программно нельзя получить больше физических линий, чем разведено и электрически подключено. Штатная P102-100 имеет физически x4. Получить **x16** можно только после аппаратной доработки цепи — в нашем случае добавления отсутствующих AC-coupling конденсаторов — при исправной целостности сигнала. Программа не создаёт отсутствующие линии и не гарантирует, что конкретная карта, слот или райзер вообще способны обучиться x16.

## 1. Что подтверждено на практике

После включения `p102-x16-boot.service` сервер проходит полную перезагрузку и приходит в рабочий режим без ручных действий:

| Карта / upstream root | Аппаратный режим | H2D / D2H, pinned 256 MiB ×10 | Проверка данных |
|---|---|---|---:|
| `0000:51:00.0` / `0000:50:02.0` | **Gen2 x16**, `LNKSTA 0x1102 / 0x3102` | **6.428 / 6.711 GB/s** | PASS |
| `0000:8a:00.0` / `0000:89:02.0` | **Gen2 x16**, `LNKSTA 0x1102 / 0x3102` | 6.532 / 6.711 GB/s; в другом прогоне 6.481 / 6.706 GB/s | PASS |
| `0000:c3:00.0`, райзер x4 | Gen2 x4, `LNKSTA 0x1042` | установившийся H2D/D2H ~1.5–1.7 GB/s | PASS |
| `0000:c4:00.0`, райзер x4 | Gen2 x4, `LNKSTA 0x1042` | установившийся H2D/D2H ~1.5–1.7 GB/s | PASS |

Что подтверждено:

- штатные P102-100 на x4-райзерах переводятся из Gen1 x4 в Gen2 x4 и удерживаются keeper’ом; CUDA H2D/D2H растёт примерно с 0.82–0.855 до ~1.6–1.71 GB/s;
- после корректной аппаратной доработки карты и cold-width протокола получены физический **Gen2 x16** на двух картах и скорость **6.4–6.7 GB/s** — примерно в 4 раза выше, чем на Gen2 x4;
- полная проверка 67 108 864 слов в каждом направлении H2D и D2H проходит без ошибок, CUDA-ядро исполняется, линк остаётся Gen2 x16;
- реальная перезагрузка с включённым `p102-x16-boot.service` завершилась `Result=success` за ~22 с; keeper затем поднял обе x4-карты до Gen2 x4 и удержал обе x16-карты;
- `cuda_bw` исправлен так, что выбор GPU производится по переданному PCI BDF, а не по всегда нулевому ordinal; проверка выполнена на всех четырёх картах.

## 2. Обязательные условия

### 2.1. Аппаратные

- GPU именно **NVIDIA P102-100, PCI ID `10de:1b07`**, в эталоне GP102 A1, 10240 MiB. Другие Pascal/CMP (P104, P106, CMP100-100 и т.п.) могут иметь сходные регистры, но **в этом проекте не проверялись**; не запускайте протокол на другом ID.
- Для **Gen2 x4** достаточно штатной карты и root-порта, поддерживающего 5.0 GT/s. Физический x4-райзер не мешает Gen2 x4.
- Для **x16**:
  - карта должна быть аппаратно доработана: на эталонных платах добавлены отсутствующие последовательные AC-coupling конденсаторы линий верхних lane. Конкретные позиции и номиналы зависят от ревизии PCB — сверяйтесь с платой, фотографиями идентичной доработки и схемой. В проекте нет выдуманной универсальной карты позиций;
  - слот и райзер должны физически проводить все 16 lane. Через x4-райзер x16 невозможен независимо от пайки;
  - root port (или upstream bridge) должен объявлять Gen2 и ширину не менее x16, корректно поддерживать Link Disable/Retrain/TLS. В эталоне использованы Intel Ice Lake root ports (`060400`, Gen4 x16, `LNKCAP 0x057A4104` и `0x0D7A4104`). **PLX/PCIe switches, Thunderbolt, нестандартные root-порты и переходники не проверялись**;
  - BIOS/UEFI не должен принудительно ограничивать слот на Gen1/x4; желательно `Auto` для PCIe speed и Above 4G Decoding.
- После пайки обязательны ESD-меры, микроскопический осмотр, проверка отсутствия КЗ/обрывов, правильности номинала и последовательного включения каждого добавленного конденсатора, контроль RLC/LCR, отмывка флюса. Паять только при полностью снятом питании.
- **Теоретическая возможность проблем с плохой пайкой.** Некачественный контакт, микротрещина, обрыв или неверная установка конденсатора могут нарушить целостность высокоскоростного сигнала на верхних lane. В таком случае объявление x16 может выставляться, но физическая тренировка не завершится или будет нестабильной. Возможные последствия: GPU останется в `training=1`, её config space/MMIO могут стать недоступны (`0xFFFFFFFF`), root-порт будет показывать width x16 без рабочего endpoint, `LinkDisable` может не сбрасываться, возможны корректируемые PCIe/AER errors. При неудачной тренировке может потребоваться перезагрузка; повторные агрессивные записи в root-порт способны усугубить зависание вплоть до потери доступности сервера. Поэтому протокол ниже — однократный, с тихой паузой, а не серия записей. Это общее предупреждение о возможных последствиях, а не описание конкретного нашего случая.
- Риск: временные записи в raw config/MMIO находятся вне официальной поддержки NVIDIA/PCI-SIG. Худший сценарий — недоступность GPU/root-порта до перезагрузки, спорадические PCIe-ошибки, зависание или повреждение данных. Используйте тестовый сервер с физическим доступом.

### 2.2. Программные

- Linux x86_64 с systemd для автозагрузки, root.
- **Проверено:** Ubuntu-подобное ядро `7.0.0-48-generic`, NVIDIA `580.196.07`, модули `nvidia`, `nvidia-drm`, `nvidia-modeset`, `nvidia_uvm`; Python 3 только stdlib, `mmap` файлов `config`/`resource0`. `iomem=relaxed` не требовался, VBIOS/драйвер не изменялись, Secure Boot в эталоне был выключен, lockdown `[none]`. При включённом lockdown записи могут быть запрещены — это не обходится.
- Python 3.8+; `pciutils`, `psmisc` (`fuser`) для диагностики; `nvcc`/CUDA runtime — для сборки тестера и CUDA-инициализации (`libcuda.so.1` должна быть доступна).
- Root-порты/устройства должны позволять `config` O_RDWR и `resource0` mmap O_RDWR. Драйвер NVIDIA должен быть загружен и привязан к картам.
- `nvidia-persistenced`, `lactd`, `netdata`/его `nvidia-smi`, `nvtop`, GNOME `resources` держат `/dev/nvidia*` и блокируют unbind. Boot-скрипт запускается до них; при ручном тесте их надо остановить/освободить.

## 3. Состав репозитория

| Путь | Назначение |
|---|---|
| [scripts/p102_readonly_probe.py](scripts/p102_readonly_probe.py) | Полностью read-only разведка BDF, upstream, PCIe capability, LNKCAP/LNKSTA/LNKCAP2/TLS и BAR0-регистров. Запускать первым. |
| [scripts/p102_gen2d.py](scripts/p102_gen2d.py) | Keeper: поднимает/удерживает Gen2 и сохраняет ширину из `0x8C040[31:27]` (x4 остаётся x4, обученный x16 — x16). |
| [scripts/p102_width_try.py](scripts/p102_width_try.py) | Ручной width-инструмент: `status`, `arm16`, `detect`, `fixbars`, `promote` и др. |
| [scripts/p102-x16-boot.py](scripts/p102-x16-boot.py) | Автоматический cold-width x16 при загрузке для списка карт из JSON. |
| [scripts/p102_configure.py](scripts/p102_configure.py) | Находит локальные BDF и upstream, формирует `/etc/p102-x16/targets.json` по списку разрешённых x16-карт. |
| [scripts/install.sh](scripts/install.sh) | Устанавливает скрипты/units: `--keep-gen2-only` либо `--x16 BDF1,BDF2,...`. |
| [scripts/cuda_bw.cu](scripts/cuda_bw.cu) | CUDA pinned H2D/D2H + полная проверка + ядро; BDF — авторитетный селектор GPU. |
| [systemd/p102-gen2d.service](systemd/p102-gen2d.service), [systemd/p102-x16-boot.service](systemd/p102-x16-boot.service) | Keeper и oneshot boot-этап. |
| [tests/](tests/) | Автономные тесты без реального железа. |
| [docs/HARDWARE.md](docs/HARDWARE.md) | Аппаратные условия, теоретические риски пайки, диагностика. |
| [docs/SOURCES.md](docs/SOURCES.md) | Официальные и community-первоисточники с областью применимости. |
| [README_EN.md](README_EN.md) | Полный перевод этого руководства на английский. |

## 4. Быстрый старт

```bash
git clone https://github.com/rus61/P102-Unlock-Gen2x16.git
cd P102-Unlock-Gen2x16

# 1. Ничего не пишет в железо: сохраните вывод, проверьте свои BDF/root.
sudo python3 scripts/p102_readonly_probe.py | tee probe-before.txt
python3 scripts/p102_configure.py --list

# 2. Только Gen2 x4 для штатных карт (без пайки).
sudo bash scripts/install.sh --keep-gen2-only

# 3. Для N аппаратно доработанных и проверенных карт перечислите ТОЛЬКО их BDF:
sudo bash scripts/install.sh --x16 0000:51:00.0,0000:8a:00.0
# Установка не запускает тренировку немедленно. Проверка без reboot:
sudo python3 /usr/local/sbin/p102-x16-boot.py
# Затем контрольная перезагрузка и проверки из раздела 9.
```

Для немедленного теста можно запустить `sudo python3 /usr/local/sbin/p102-x16-boot.py`: скрипт сам останавливает и возвращает активные keeper/мониторы. Штатный boot-этап теперь запускается **после** keeper’а: сначала keeper приводит карты в тёплое состояние Gen2 x4, затем штатный сервис ждёт 20с и выполняет cold-width тренировку; подробности в разделе 9.

## 5. Этап 1. Read-only разведка

```bash
sudo python3 scripts/p102_readonly_probe.py | tee probe-before.txt
```

Проверьте для каждой карты:

- `GPU ... 10de:1b07`, драйвер `nvidia`;
- найден `upstream bridge: DDDD:BB:DD.F` — этот BDF нужен инструментам; у разных плат/слотов он разный;
- `sysfs current_link_speed/width` и аппаратный `LNKSTA`: штатно в эталоне `2.5 GT/s PCIe x4`, `LNKSTA=0x1041`, `LNKCAP=0x00453C41`;
- root `LNKCAP` поддерживает минимум Gen2 и `max_width=x16`; `LNKCTL` содержит LinkDisable/Retrain (биты 4/5), `LNKCTL2.TLS` читается/пишется;
- `BAR0 read-only mmap: OK`, `resource0` достаточного размера; `BAR0 mirror fingerprint: MATCH` для LNKCAP/LNKCAP2/LNKCTLSTA.

Если probe не находит PCIe capability, BAR0 нельзя mmap, upstream не root port или ключевые значения отличаются — остановитесь. Рецепт подтверждён только для описанного семейства и условий. `arm16` сам сохраняет оригинальный снимок config/BAR; `fixbars` использует его для восстановления декодирования.

## 6. Этап 2. Gen2 x4 без пайки и keeper

```bash
sudo bash scripts/install.sh --keep-gen2-only
systemctl status p102-gen2d.service --no-pager
sudo journalctl -u p102-gen2d.service -b --no-pager | grep -E 'attached|RECOVERED|applying'
```

`p102_gen2d.py` находит все привязанные `10de:1b07`, запоминает **ожидаемую ширину из `LINKCFG[31:27]`**: 4 для штатных карт/райзеров, 16 для уже обученной x16-карты. В норме он read-only; при сбросе скорости драйвером переписывает только разрешённые биты скорости `0x8C040[19:18]`, при необходимости применяет короткую live-группу и ограниченный retrain root-порта. Он не меняет width-биты, не пишет COMMIT, не делает reset/unbind. Полезны `--dry-run`, `--bdf`, `--duration`.

```bash
for p in $(lspci -Dn | awk '$3=="10de:1b07"{print $1}'); do
  printf '%-14s ' "$p"; cat /sys/bus/pci/devices/$p/current_link_speed /sys/bus/pci/devices/$p/current_link_width | tr '\n' ' '; echo
done
sudo dmesg | grep -iE 'NVRM: Xid|fallen off|PCIe Bus Error|Uncorrected|AER:.*error' || true
```

Ожидается `5.0 GT/s PCIe 4`. `nvidia-smi` может **кэшировать** старое `gen.current=1`; доверяйте аппаратному `LNKSTA`, sysfs/probe и реальной скорости. Перед ручными width-экспериментами остановите keeper (`systemctl stop p102-gen2d.service`): write-фазы намеренно блокируются его flock-файлом `/run/p102-gen2d.lock`.

## 7. Этап 3. Аппаратная доработка x16

Подробнее — [docs/HARDWARE.md](docs/HARDWARE.md). Кратко:

1. Обесточьте сервер, снимите карту, заземлитесь. Штатные P102-100 не имеют полного комплекта AC-coupling конденсаторов верхних lane. Community-источники по CMP/P104/P102 описывают допайку отсутствующих элементов; сверяйте ревизию PCB, позиции, номинал и последовательное включение по проверенным фото именно вашей платы. Проект не заменяет схему и мануал по ремонту.
2. Паяйте аккуратно: ESD, флюс, достаточный нагрев, без перемычек. После пайки проверьте RLC/LCR/ёмкость/обрыв/КЗ каждого элемента и отсутствие случайных перемычек.
3. Установите карту в слот/райзер с физически доступными x16 линиями и подходящим root-портом. Карты на x4-райзерах оставляйте штатными x4 и не включайте в boot-список x16.
4. После доработки карта всё равно стартует как x4: аппаратная готовность позволяет последующей тренировке x16. Используйте ручной протокол или boot-автоматизацию.

**Теоретическая диагностика проблем пайки.** Если тренировка x16 не проходит, возможны две группы причин: карта/пайка (обрыв, КЗ, неверная ёмкость, плохой контакт) либо слот/райзер/root-порт (нет всех линий, ограничение BIOS, несовместимый switch). Для локализации можно поменять карты местами и сравнить поведение: если дефект следует за картой — проверять её пайку; если остаётся на слоте — проверять слот/райзер/BIOS. Это общая методика, а не описание конкретного инцидента.

## 8. Этап 4. Ручной cold-width протокол x16

**Когда:** по одной карте, в maintenance-окне без активных задач GPU. Для обычного воспроизведения проще автоматический скрипт раздела 9; ручной протокол нужен для понимания и отладки. Команды от root; подставьте свои `BDF`, `UPSTREAM`; `WORK=/var/lib/p102-x16`; установите `cuda_bw` (раздел 10).

```bash
B=0000:8a:00.0; UP=0000:89:02.0; WORK=/var/lib/p102-x16
sudo systemctl stop p102-gen2d.service nvidia-persistenced.service lactd.service netdata.service || true
sudo fuser -v /dev/nvidia* || true   # пользовательские держатели завершить штатно
sudo mkdir -p "$WORK"

# 1. Warm snapshot + объявление max-width x16 (физически пока x4).
sudo python3 /usr/local/sbin/p102_width_try.py arm16 --bdf "$B" --upstream "$UP" --workdir "$WORK" --observe-s 0.2

# 2. Отвязать только эту GPU. Завис unbind → есть держатель; reboot.
sudo sh -c "echo $B > /sys/bus/pci/drivers/nvidia/unbind"
# 3. Сброс endpoint и восстановление command/BAR.
sudo sh -c "echo 1 > /sys/bus/pci/devices/$B/reset"
sudo python3 /usr/local/sbin/p102_width_try.py fixbars --bdf "$B" --upstream "$UP" --workdir "$WORK"

# 4. До init NVIDIA записать width=16; ожидается 0x20089000 -> 0x80089000.
sudo python3 /usr/local/sbin/p102_width_try.py arm16 --allow-cold --bdf "$B" --upstream "$UP" --workdir "$WORK" --observe-s 0.2

# 5. ОДИН Detect с тихой паузой; при зависании не повторять записи.
sudo python3 /usr/local/sbin/p102_width_try.py detect --bdf "$B" --upstream "$UP" --workdir "$WORK" \
  --hold-ms 200 --post-clear-wait 4 --poll-s 4 --attempts 4 | tee "detect-${B//:/_}.log"
```

Warm `arm16` сохраняет `backups/prewidth_*.json`, пишет `0x8C040 0x20545800→0x80545800` (меняется только width code), `LNKCAP maxwidth x16`, но `LNKSTA` остаётся x4. Cold `arm16` в состоянии до init ожидает `0x20089000` и пишет `0x80089000`, readback OK.

**Успешная тренировка Gen1 x16:** `GPU_LNKSTA=0x1101`, `UP_LNKSTA=0x3101`, training=0, `X16 TRAINED at Gen1`. Встроенная попытка promote видит устаревший mmap BAR (`0xFFFFFFFF`, COMMIT) и возвращает код1 с `RESULT: width changed but Gen2 promotion not confirmed`. Это ожидаемо: после Detect надо вручную восстановить BAR, а не считать код1 провалом тренировки.

**Возможный провал физической тренировки:** `GPU_LNKSTA=0xFFFF`, training=1, config space GPU читается `0xFFFFFFFF`, root `LNKSTA=0x1101` (width16 только со стороны root), root `LNKCTL=0x0C50` (LinkDisable не сбросился). Теоретические причины — плохой контакт/обрыв/неверная пайка конденсаторов, нехватка lane в райзере или несовместимый root-порт. Не повторяйте записи: один контролируемый reboot, затем физическая диагностика по разделу 7.

При успехе:

```bash
# 6. Восстановить command/BAR после Detect; bind nvidia; короткая CUDA-инициализация.
sudo python3 /usr/local/sbin/p102_width_try.py fixbars --bdf "$B" --upstream "$UP" --workdir "$WORK"
sudo sh -c "echo $B > /sys/bus/pci/drivers/nvidia/bind"
./cuda_bw 0 16 1 "$B" 0      # первый аргумент игнорируется при наличии BDF
# Ожидание: Gen1 x16 (~3.2 GB/s), data=PASS; после init LINKCFG=0x80085800 для width16.

# 7. Закрепить Gen2 с width-кодом 16, TLS=2, Root Retrain.
sudo python3 /usr/local/sbin/p102_width_try.py promote --bdf "$B" --upstream "$UP" --workdir "$WORK" --poll-s 1.5 --attempts 4
sudo python3 /usr/local/sbin/p102_width_try.py status --bdf "$B" --upstream "$UP" --workdir "$WORK"
```

Критерий успеха x16:

```text
LNKCAP GPU=0x00454D02 (maxspeed Gen2, maxwidth x16), LNKCAP2=0x06, EXP_HEAD v2
LNKCTL2 GPU TLS=2, upstream TLS=2
LNKSTA GPU=0x1102 (Gen2 x16 training=0), root=0x3102 (Gen2 x16)
0x8C040=0x80045800 (width code16, SPEED Gen2, COMMIT=0)
0x8C080 PPCI_2.WIDTH=0x00001010
sysfs: 5.0 GT/s PCIe, width 16
```

После успеха верните `p102-gen2d`, `nvidia-persistenced`, `lactd`, `netdata`. `arm16`/`detect`/`promote` требуют остановленного keeper. Без keeper’а ширина x16 обычно сохраняется при сбросе скорости, но стабильную Gen2 скорость удерживает именно он.

### Регистры: эмпирическая модель

Модель для P102-100/GP102 согласуется с открытым Nouveau, где видны `0x8C040` SPEED[19:18], `0x8C1C0` PL_LINK_RATE и кодировки Gen1/2/3 ([gk104.c](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/plain/drivers/gpu/drm/nouveau/nvkm/subdev/pci/gk104.c)). Названия закрытых полей взяты из экспериментов/community и не являются официальной документацией NVIDIA.

- `BAR0 0x8C040 LINK_CONFIG`: `[31:27]` width code (4/16), `[19:18]` speed (2=vendor Gen1 request, 1=Gen2), bit0 COMMIT — **никогда не ставить**. Warm `arm16` меняет только width; `promote` — только speed. До init при width16 видели `0x20089000`, после NVIDIA init — `0x80085800`.
- `LNKCTL2.TLS` root исходно2, на Detect временно1; GPU TLS=1 до init; после promote TLS=2 с обеих сторон.
- Root `LNKCTL 0x0C40`: LinkDisable бит4 (`0x10`), Retrain Link бит5 (`0x20`, self-clearing). Detect: `0x0C40→0x0C50` на200мс→`0x0C40`, затем тихая пауза. Retrain: `0x0C40→0x0C60`.
- Короткая live-группа после CUDA init: `LTSSM trigger [0x8872C] 0→6`, `PUNITS.PCI [0x2241C] 0→0x81`, `PRIV_MISC_1 [0x8841C] 0xC0B46500→0xC0B40500`, `LINKCFG` speed→Gen2, `PL_LINK_RATE [0x8C1C0] 0x00110036→0x00120036`, `VSEC_HIERARCHY [0x88610]→1`; далее Root Retrain. Все записи readback. `CYA_0 0x8C2C0` и `UNK300 0x8C300` в эталоне уже имели нужные биты и не менялись.
- Закрытые значения `C0B46500/0x81` — наблюдённые для конкретного GP102/драйвера. Скрипт проверяет pre-state и не пишет в мусор (`0xFFFFFFFF`/`DEADBEEF`/COMMIT=1). На другой ревизии значения могут отличаться; не форсируйте вслепую.

## 9. Этап 5. Автоматическое включение x16 при загрузке

`p102-x16-boot.service` — oneshot, `enabled`, `WantedBy=multi-user.target`, `After=p102-gen2d.service`, `Wants=p102-gen2d.service`, `Before=display-manager.service graphical.target`. Сначала запускается keeper и в течение своей штатной задержки10с приводит все карты в **тёплое состояние Gen2 x4**; затем boot-сервис ждёт `ExecStartPre=/usr/bin/sleep 20` секунд и начинает тренировку x16. Скрипт сам останавливает активные keeper/мониторы, работает с прогретой конфигурацией и восстанавливает сервисы. Такой порядок важен: ранняя попытка на сыром состоянии после firmware/драйвера (`root LNKCTL2 TLS=4`, `GPU PL_RATE=0x00030036`) оказалась нестабильной после тёплых сбросов; после тёплой нормализации keeper’ом обе карты стабильно обучаются с первого раза. Не заменяйте этот порядок ручным «Before=… мониторы» без повторной проверки на своём оборудовании.

Для каждой пары из JSON-конфига скрипт:

1. Ждёт привязки NVIDIA и `10de:1b07`.
2. Сохраняет свежий config/BAR snapshot в `/var/lib/p102-x16/backups`.
3. Останавливает только реально активные среди managed сервисов; проверяет отсутствие держателей `/dev/nvidia*`, иначе отказывается от unbind.
4. Unbind целевой GPU → sysfs reset → `fixbars` → cold `arm16` (`0x20089000→0x80089000`).
5. Detect: TLS1, LinkDisable200мс, одна очистка, тихая пауза4с; проверяет Gen1 x16 по config space.
6. `fixbars` → bind `nvidia`.
7. Запускает CUDA-инициализацию в **отдельном короткоживущем дочернем процессе** через `ctypes`/`libcuda`; дочерний процесс обязан завершиться до promote. Живой процесс с CUDA-контекстами не даёт закрепить Gen2 (драйвер возвращает speed request Gen1 во время retrain) и держит `/dev/nvidia*`, мешая unbind следующей карты.
8. После выхода child-процесса ждёт 1с, применяет Gen2-группу с widthcode16, Root Retrain; проверяет `speed=2,width=16,training=0` на GPU и upstream, `PPCI_WIDTH=0x1010`.

Затем systemd запускает `p102-gen2d` (`After=… p102-x16-boot.service`, внутренняя задержка10с) и мониторинги. Keeper удерживает обученные x16 и поднимает остальные P102 как Gen2 x4.

### Конфигурация для любой раскладки

```bash
python3 scripts/p102_configure.py --list
# Пример: gpu=0000:51:00.0 upstream=0000:50:02.0 ...
```

Список x16-целей — **только аппаратно проверенные карты в слотах с x16-линиями**. Их число произвольно (1,2,3,…), BDF и upstream зависят от материнской платы. `/etc/p102-x16/targets.json`:

```json
{
  "targets": [
    {"gpu": "0000:51:00.0", "upstream": "0000:50:02.0"},
    {"gpu": "0000:8a:00.0", "upstream": "0000:89:02.0"}
  ]
}
```

Шаблон: [examples/targets.json](examples/targets.json). Если файла нет, скрипт использует встроенные значения эталонного сервера — **на другом сервере обязательно создайте свой конфиг**. Автоматически:

```bash
sudo python3 scripts/p102_configure.py --x16 0000:51:00.0,0000:8a:00.0
sudo bash scripts/install.sh --x16 0000:51:00.0,0000:8a:00.0
```

- Карты на x4-райзерах **не перечисляйте**: keeper поднимает их как Gen2 x4. Ошибочное включение такой карты в x16-цели может привести к незавершённой тренировке и недоступности endpoint до reboot.
- `--keep-gen2-only` включает только keeper на все P102, без boot x16.
- Отключить автозадачу: `sudo systemctl disable p102-x16-boot.service` (до ребута юнит может остаться active-exited; текущую скорость удерживает keeper).
- Сменили слоты/добавили карту → заново `p102_configure.py --x16 …`, затем reboot.

### Проверка автозагрузки

```bash
systemctl status p102-x16-boot.service p102-gen2d.service --no-pager
systemctl is-enabled p102-x16-boot.service p102-gen2d.service
cat /run/p102-x16-boot.status
sudo journalctl -u p102-x16-boot.service -b --no-pager | grep -E 'VERIFIED|FAILED|finish'
sudo journalctl -u p102-gen2d.service -b --no-pager | grep -E 'attached|RECOVERED|applying|ACCESS ERROR'
```

Успех: `Result=success`, `ExecMainStatus=0`, для цели `VERIFIED: GPU LNKSTA=0x1102 gen2 width=x16 | upstream LNKSTA=0x3102 gen2 width=x16`, в `/run/p102-x16-boot.status` — `"ok": true`. Keeper пишет `RECOVERED Gen2 x16` для x16 и `RECOVERED Gen2 x4`/`applying short live group` для x4. В эталоне boot-этап занимал ~22с, первичная настройка keeper завершалась к ~30с от старта. Лог: `/var/log/p102-x16-boot.log`. При ошибке цель получает `FAILED` с traceback, остальные обрабатываются, keeper всё равно стартует. Не делайте автоматических reboot-циклов; разбирайтесь с пайкой/слотом.

Ручной тест без перезагрузки: **напрямую** `sudo python3 /usr/local/sbin/p102-x16-boot.py` при активных сервисах; скрипт сам остановит/вернёт их. Ожидается `boot x16 automation finish: SUCCESS`. После этого обязательна контрольная перезагрузка для проверки штатного systemd-порядка.

Удаление/откат:

```bash
sudo systemctl disable p102-x16-boot.service
sudo rm -f /etc/systemd/system/p102-x16-boot.service /usr/local/sbin/p102-x16-boot.py /var/lib/p102-x16/targets.json
sudo rm -rf /var/lib/p102-x16        # если бэкапы больше не нужны
sudo systemctl daemon-reload
# keeper можно оставить (Gen2 x4), либо удалить:
# sudo systemctl disable --now p102-gen2d.service
# sudo rm -f /etc/systemd/system/p102-gen2d.service /usr/local/sbin/p102-gen2d.py
```

Перезагрузка возвращает холодные настройки PCIe; изменения не зашиваются в VBIOS/драйвер. Без boot-юнита карты стартуют штатно; keeper лишь поднимает Gen2 x4 в пределах объявленной ширины.

## 10. Этап 6. CUDA-тестер и измерения

```bash
nvcc -O2 -arch=sm_61 -o cuda_bw scripts/cuda_bw.cu
# либо: bash examples/build_cuda_bw.sh
```

`sm_61` — compute capability 6.1 GP102; допустимы `-arch=native` или `-gencode arch=compute_61,code=sm_61`.

```text
./cuda_bw <legacy_hint> <MiB> <iters> <sysfs_bdf> [hold_s] [min_seconds_per_dir] [progress_s]
```

**Четвёртый аргумент BDF — авторитетный селектор.** Программа перечисляет CUDA-устройства, сопоставляет PCI domain/bus/device с BDF и вызывает `cudaSetDevice` для найденного ordinal. Первый аргумент сохранён для совместимости CLI и игнорируется при наличии BDF; при несовпадении печатается `NOTE: legacy first argument … ignored as selector`. Вывод начинается с `target: sysfs BDF=… -> CUDA ordinal=N` и `device=… pci=…` — убедитесь, что тестируется нужная карта. Без BDF старый ordinal-only вызов выводит sysfs BDF из свойств выбранного CUDA-устройства. Ранее инструмент всегда вызывал `cudaSetDevice(argv[1])`: при `0 … 0000:c4:00.0` реально грузился GPU0 x16, а sysfs читался у c4 — отсюда ложные ~6.6 GB/s «на x4». Исправлено и проверено на всех четырёх картах.

- `iters` — минимум итераций на направление; `0` = без ограничения по числу.
- `min_seconds_per_dir` — минимум секунд отдельно для H2D и D2H; `300` = примерно 5мин H2D + 5мин D2H + проверки.
- `progress_s` — период промежуточных строк; `hold_s` — удержание после копирования.
- Каждый буфер заполняется и полностью проверяется; обязательны `mismatches=0`, `kernel touch … OK`, `data=PASS`. `off_gen2_samples` — диагностические сэмплы, когда скорость не `5.0 GT/s PCIe` (драйвер мог кратковременно сбросить скорость, keeper вернул); `off_width_samples` — отличие от фактической ширины после warmup. Для стационарной оценки используйте длинный прогон и смотрите итоговый линк.

```bash
B=0000:c4:00.0
./cuda_bw 0 64 3 "$B" 0 | tee "short-${B//:/_}.log"
./cuda_bw 0 128 0 "$B" 0 300 15 | tee "long-${B//:/_}.log"
# Две карты одновременно — разные процессы и разные tee-файлы:
./cuda_bw 0 128 0 0000:51:00.0 0 300 15 | tee long-51.log &
./cuda_bw 0 128 0 0000:8a:00.0 0 300 15 | tee long-8a.log &
wait
```

Ориентиры эталона: Gen2 x16 — H2D ~6.43–6.63, D2H ~6.66–6.71 GB/s; Gen2 x4 — установившиеся ~1.5–1.7 GB/s (короткий первый H2D после init может быть ниже из-за кратковременного сброса скорости), Gen1 x4 baseline ~0.82–0.855 GB/s. Это не гарантия для другой платформы.

## 11. Автотесты и приёмочные проверки

```bash
python3 -m py_compile scripts/p102_readonly_probe.py scripts/p102_width_try.py scripts/p102_gen2d.py scripts/p102-x16-boot.py scripts/p102_configure.py
python3 tests/test_readonly_probe.py
python3 tests/test_boot_config.py
bash -n scripts/install.sh examples/build_cuda_bw.sh examples/smoke_check.sh examples/test_cuda_bw.sh
```

`test_readonly_probe.py` строит синтетический sysfs/config/resource0 и проверяет декодирование, upstream, read-only инвариант (SHA256 всех файлов до/после). `test_boot_config.py` проверяет парсер целей и отказ на невалидном конфиге. Это проверки логики, не доказательство поддержки железа. При наличии `nvcc` нужна успешная сборка `scripts/cuda_bw.cu`.

После загрузки: `sudo bash examples/smoke_check.sh` (probe, sysfs, сервисы, dmesg). Для x16 ожидаются две карты `5.0 GT/s PCIe 16` (`LNKSTA 0x1102`), для штатных x4 — `5.0 GT/s PCIe 4` (`0x1042`), все сервисы active, `dmesg` без Xid/AER/Uncorrected, boot unit `Result=success`, status `"ok":true`.

Приёмочные проверки после тренировки:

1. `p102_width_try.py status` → LW=16; root LNKCAP Gen2+x16; TLS2 оба; `PPCI_WIDTH=0x1010`.
2. `nvidia-smi --query-gpu=index,uuid,pci.bus_id,pcie.link.gen.gpucurrent,pcie.link.width.current --format=csv` → после keeper обычно `2,16`, но учитывайте возможный кэш; аппаратный `LNKSTA` важнее.
3. `cuda_bw`: `device pci` совпадает с BDF, `data=PASS`, полные проверки буфера/ядра, итоговая ширина/скорость верные.
4. `sudo dmesg | grep -iE 'NVRM: Xid|fallen off|PCIe Bus Error|Uncorrected|AER:.*error'` — нет новых ошибок.
5. `systemctl is-active p102-gen2d ...` — active; после CUDA init возможны один-два `RECOVERED Gen2 x16 after ~20–40ms` или временно `burst=2`. Это нормальное удержание, пока нет `ACCESS ERROR` и исчерпания burst.

## 12. Диагностика и восстановление

| Симптом | Что означает | Действие |
|---|---|---|
| До тренировки `LNKCAP maxwidth x4`, `LNKSTA 0x1041` | Карта не обучена/штатная ширина | Для x4 — keeper. Для x16 — аппаратная проверка и протокол. |
| Warm arm16: LNKCAP maxwidth x16, LNKSTA x4/PPCI_WIDTH0x0404 | Изменена только декларация | Нормальный warm-шаг; нужен cold reset/Detect. |
| Detect: GPU `0xFFFF`, training=1, root `0x1101` width16, root LNKCTL `0x0C50` | Endpoint не завершил тренировку; возможны дефект пайки/сигнала, нехватка lane в райзере, несовместимый root | Один reboot. RLC/LCR, пайка, слот/райзер; можно поменять карты местами. Не долбить LinkDisable. |
| Detect Gen1x16 удался, promote не закрепляется | Живой CUDA-контекст удерживает driver speed Gen1 либо LINKCFG не post-init | CUDA init должен быть отдельным завершившимся процессом; keeper остановлен; post-init `0x8C040=0x80085800`; повторить promote. |
| Unbind зависает | Держатели `/dev/nvidia*` либо плохое состояние GPU | `fuser -v`; штатно остановить мониторы/helper’ы; если endpoint залип после неудачного Detect — reboot. |
| `nvidia-smi` показывает gen1, sysfs/probe Gen2 | Кэш телеметрии | Доверять `LNKSTA`, `current_link_speed`, `cuda_bw device pci` и скорости. |
| После reboot все x4 | Boot unit disabled/нет цели | `systemctl status p102-x16-boot`, `/run/p102-x16-boot.status`, `/var/log/p102-x16-boot.log`, конфиг. |
| x4-карта показывает ~6.5 GB/s | Старый `cuda_bw` выбирал ordinal0 вместо BDF | Обновить `cuda_bw.cu`, перекомпилировать; проверить `target/device pci`, `off_width_samples`. |
| Нет прав на config/resource0 | lockdown/драйвер/не root | Root, проверить `/sys/kernel/security/lockdown`, права; не обходить ограничения. |
| Корректируемая AER Receiver Error | Возможна проблема целостности сигнала/пайки/контакта; uncorrected=0 не означает безвредность для стабильности x16 | Проверить RLC/пайку/слот, повторить приёмочные тесты; при повторе не форсировать. |

Аварийный возврат: остановить boot/keeper, `sudo reboot`. Все изменения волатильны; VBIOS/драйвер не меняются. Если P102 не появилась после reboot — физически проверить питание/пайку/контакты.

## 13. Лицензия и ответственность

Код — [MIT License](LICENSE), «как есть», без гарантий. Это экспериментальная hardware-adjacent автоматизация; вы принимаете риск повреждения оборудования/данных и потери гарантии. NVIDIA, PCI-SIG и авторы community-проектов не связаны с репозиторием. Перед продакшеном проверьте электрическую схему своей ревизии у квалифицированного специалиста и сделайте резервные копии. Первоисточники — [docs/SOURCES.md](docs/SOURCES.md).

**Attribution:** все действия по исследованию, разработке, тестированию, измерениям, документированию и публикации произведены с помощью **DeepSeek-V4.1-Flash-1214**.
