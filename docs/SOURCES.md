# Первоисточники и материалы сообщества

> Все действия по исследованию, разработке, тестированию и документированию произведены с помощью **DeepSeek-V4.1-Flash-1214**.

Дата обращения: 2026-12-25. Внешние ссылки — сторонние материалы; их утверждения проверяйте на своей ревизии. Ниже отделены официальные источники общего назначения, upstream-исходники и community-эксперименты. Ни один внешний автор не проверял и не поддерживает данный репозиторий.

## Официальные и upstream-источники

1. **PCI-SIG, PCI Express Base Specification** — нормативный источник PCIe, Link Control/Link Status/Link Capabilities 2, Training Sequence и AC coupling.
   - https://pcisig.com/specifications
   - Полный текст доступен от PCI-SIG (часто платно/по подписке) и здесь не перераспространяется. Номера SPEED-кодировок Pascal (`0x8C040`) — внутренняя модель NVIDIA, а не прямое поле стандарта PCIe.
2. **Linux kernel, `drivers/pci/pci.c`** — upstream-реализация retrain link и работы с PCIe-портами.
   - https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/tree/drivers/pci/pci.c
   - https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/plain/include/uapi/linux/pci_regs.h — константы `PCI_EXP_LNKCTL_LD`, `PCI_EXP_LNKCTL_RL`, `PCI_EXP_LNKCTL2_TLS`.
3. **Linux kernel, sysfs ABI для PCI** — `config`, `resource0`, `reset`, `unbind/bind`, `current_link_speed/width`.
   - https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/tree/Documentation/ABI/testing/sysfs-bus-pci
   - https://www.kernel.org/doc/html/latest/PCI/sysfs-pci.html
4. **Linux kernel Nouveau `gk104.c`** — открытый код GP10x PCIe: видны `0x8C1C0` PL link rate/version и `0x8C040` speed mask `0xC0000` с encoding Gen1 `0x80000`, Gen2 `0x40000`, Gen3 `0x00000`. Подтверждает регистровую базу Pascal; закрытые поля PRIV/PUNITS/VSEC в проекте установлены эмпирически, не по Nouveau.
   - https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/plain/drivers/gpu/drm/nouveau/nvkm/subdev/pci/gk104.c
   - https://github.com/torvalds/linux/blob/master/drivers/gpu/drm/nouveau/nvkm/subdev/pci/gk104.c
5. **NVIDIA CUDA Runtime API: Device Management** — `cudaGetDeviceCount`, `cudaGetDeviceProperties` (PCI domain/bus/device), `cudaSetDevice`, `cudaDeviceGetByPCIBusId`; используется для выбора карты по BDF в `cuda_bw`.
   - https://docs.nvidia.com/cuda/archive/13.4.1/cuda-runtime-api/cuda_runtime_api/group__CUDART__DEVICE.html
6. **NVIDIA CUDA Driver API: Device Management** — `cuInit`, `cuDeviceGetCount`, `cuDeviceGet`, `cuDevicePrimaryCtxRetain`, PCI bus id functions; используется в boot-скрипте для короткой CUDA-инициализации через `ctypes`.
   - https://docs.nvidia.com/cuda/archive/12.9.2/cuda-driver-api/group__CUDA__DEVICE.html
7. **NVIDIA CUDA GPU compute capability** — GP102/P102-100 имеет compute capability 6.1, поэтому `-arch=sm_61`.
   - https://developer.nvidia.com/cuda-gpus
8. **NVIDIA nvidia-smi documentation** — телеметрия PCIe; поле может отставать/кэшироваться относительно аппаратного LNKSTA, поэтому диагностика опирается на sysfs/probe/измерения.
   - https://docs.nvidia.com/deploy/nvidia-smi/index.html
9. **Linux kernel PCIe AER** — correctable/uncorrectable статусы и обработка ошибок; `aer_cor_status`/Receiver Error — возможный признак проблем целостности сигнала.
   - https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/tree/drivers/pci/pcie/aer.c
   - https://www.kernel.org/doc/html/latest/PCI/pcieaer-howto.html

## Community-исследования Gen2/Pascal и аппаратной доработки

Это преимущественно reverse-engineering/эксперименты, не официальная документация. Выводы зависят от версии драйвера/ядра/ревизии платы. Мы **не запускали непроверенные патчи драйвера/VBIOS**; наш инструмент и boot-автоматизация — собственная реализация, проверенная на P102-100 `10de:1b07`.

1. **ggwpmail2 / p102-100-pcie-gen2-linux** — Linux-метод Gen1→Gen2 x4 для P102-100, регистровые маски/`0x8C040`, обсуждение поведения после CUDA и reboot.
   - https://github.com/ggwpmail2/p102-100-pcie-gen2-linux
2. **KODAMA-TECHNOLOGY / P102-PCIE2.0ULOCKER** — Windows-инструмент Gen2 для P102, MMIO-маска, работа с root port/endpoint. Другая ОС, но полезный независимый источник идеи.
   - https://github.com/KODAMA-TECHNOLOGY/P102-PCIE2.0ULOCKER
3. **WJNKAC / nvidia-p104-unlock-gen2-for-linux и issue #2** — Linux-подход для P104; issue содержит сообщение о запуске на P102-100 с другим набором ядра/драйвера, обсуждаются модификация драйвера и retrain.
   - https://github.com/WJNKAC/nvidia-p104-unlock-gen2-for-linux
   - https://github.com/WJNKAC/nvidia-p104-unlock-gen2-for-linux/issues/2
4. **skbskhud / p104-gen2-unlock, issue #1** — обсуждение расширения метода и инициализации/сбросов Gen2; упоминается модификация функции драйвера. Мы такой подход не применяли.
   - https://github.com/skbskhud/p104-gen2-unlock
   - https://github.com/skbskhud/p104-gen2-unlock/issues/1
5. **luandapipipi91 / P104Unlock** — обсуждение того, что PCIe link rate/width renegotiates при каждой загрузке, а register writes волатильны и сбрасываются после reboot/driver reload; согласуется с необходимостью boot-автоматизации.
   - https://github.com/luandapipipi91/P104Unlock
6. **dartraiden / NVIDIA-patcher, документация** — раздел «Unlocking full x16 PCI-E lines on the CMP-cards»: для полных x16 нужно допаять отсутствующие элементы около PCI-E разъёма, приведены ссылки на фото/видео. Относится к CMP/Pascal-семейству; позиции сверяйте со своей платой.
   - https://github.com/dartraiden/NVIDIA-patcher
   - https://github.com/dartraiden/NVIDIA-patcher/blob/bc7c0c08/docs/README.md?plain=1#L92-L107
7. **6Robert123 / cmp100-100-unlock, issue #1 «CMP100-100 PCIe x16 Unlock»** — обсуждение допайки блокировочных конденсаторов для 16 lane; почему программная декларация без аппаратной целостности не даёт рабочий x16.
   - https://github.com/6Robert123/cmp100-100-unlock/issues/1
8. **kagenouReal / P2UNLOCK, issue #3 «16 PCIe lanes»** — сообщения об x16 после аппаратной доработки и обсуждение fuse/OTP (`FUSE_PCIE_GEN3_DIS`) в семействе Pascal; чужой опыт/гипотеза, не наш рецепт.
   - https://github.com/kagenouReal/P2UNLOCK/issues/3

## Наши результаты

Результаты и измерения этого проекта приведены в [README.md](../README.md) и [README_EN.md](../README_EN.md). Сырые журналы лабораторного сервера в публичный репозиторий не включены: они содержали бы локальные имена пользователя/хоста и не нужны для воспроизведения. Тесты программной логики находятся в [tests](../tests/), инструменты измерения — в [scripts/cuda_bw.cu](../scripts/cuda_bw.cu). Приведённые в README числа относятся к одному эталонному серверу; это ограничение воспроизводимости.

## Что остаётся недоказанным

- переносимость точного набора закрытых значений `PRIV/PUNITS/VSEC/CYA/PL_RATE` на другую ревизию GPU/VBIOS или существенно другой драйвер NVIDIA;
- работа с не-Intel root-портами, PCIe switches/PLX, Thunderbolt, переходниками lane;
- физический x16 через райзеры, не обеспечивающие все 16 lane и целостность; это невозможно без соответствующей электрической цепи;
- долговременная промышленная надёжность после конкретной пайки на вашей плате; `cuda_bw` с длительным таймером — инструмент для проверки, не гарантия;
- другие Pascal/CMP-карты: регистры могут быть сходны, но проект проверен именно на P102-100 `10de:1b07`.
