# Home Assistant for armv7 (Alpine/musl)

Unofficial build: Home Assistant Core images and a matching
Python wheel index for 32-bit ARM (`linux/arm/v7`: Raspberry Pi 2/3,
Zero 2 W, Cubietruck/Cubieboard3 and the like), built from the official Dockerfiles with the
official wheels builder under QEMU. It is not affiliated with or supported
by Home Assistant or the Open Home Foundation.

Every release is pinned to the exact package versions of the official image,
boot-tested, and checked against all HACS integrations. CPython 3.14 is
built with PGO+LTO; the image is preconfigured to install from the wheel
index below.

## Images

Latest:

```
ghcr.io/valievkarim/homeassistant-armv7-alpine/armv7-homeassistant:2026.12.0
```

Other tags: `2026.7.0`, `2026.7.1`, `2026.7.2`, `2026.7.3`, `2026.7.4`,
`2026.8.0`, `2026.8.1`, `2026.8.2`, `2026.8.3`,
`2026.9.0`, `2026.9.1`, `2026.9.2`, `2026.9.3`, `2026.9.4`,
`2026.10.0`, `2026.10.1`, `2026.10.2`, `2026.10.3`, `2026.10.4`,
`2026.11.0`, `2026.11.1`, `2026.11.2`, `2026.11.3`

## Running it

Follow the official [Home Assistant Container guide](https://www.home-assistant.io/installation/linux/),
replacing `ghcr.io/home-assistant/home-assistant:stable` with the image tag
above. The guide's Compose file already maps a persistent `/config` volume;
keep that mapping.

## Wheel index

PyPI ships no `armv7-musl` wheels for compiled dependencies, so without an
index every install compiles numpy/scipy/grpcio/… on the device (hours, often
OOM). This index holds prebuilt `musllinux_1_2_armv7l` wheels for the full
dependency closure plus all HACS integrations:

```
https://ha-armv7-wheels.scopeful.io/musllinux-index/
```

The index is browsable: the project list above, and the flat wheel list at
`https://ha-armv7-wheels.scopeful.io/musllinux/`.

The images reference this index (ahead of the official one) so that
runtime dependency installs — HACS custom integrations and their
requirements, installed on first boot — resolve prebuilt wheels instead of
compiling on the device.

## How the wheel index is built

Each release pins the exact package versions of the official arm64 image
(`freeze/official-<ver>.txt`). For every pin, in order:

1. **Reuse** a compatible prebuilt wheel from the official HA musl index.
2. **Download** pure-Python wheels from PyPI (nothing to compile).
3. **Rebuild from the PyPI sdist** in the musl builder and repair with
   auditwheel — the bulk of the index (numpy, scipy, grpcio, …).
4. **Shim packages** (`shims/`) — local sources for dependencies with no
   armv7 build at all (e.g. `mini-racer`, backed by QuickJS instead of V8).

Build dependencies resolve in isolated environments; the finished wheels are
merged into one shared index that every release builds on.

All HACS integrations go through the same pipeline: their requirements are
resolved, pure-Python wheels are downloaded from PyPI, the rest is rebuilt
from source, and every integration's requirements then go through a dependency
install dry run against the local index (`reports/hacs-<ver>-ok.txt`).

## Rebuilding

Everything needed is in this repo: `./build-3.sh` builds all versions,
`./build.py --wheels <dir> publish` uploads the index, `./build.py push`
(with `HA_VERSION` set) uploads the images. See `./build.py --help`.

## Per-release records

- `freeze/official-<ver>.txt` — the official arm64 image's package freeze the
  release is pinned to.
- `reports/hacs-<ver>-ok.txt` / `hacs-<ver>-failed.txt` — HACS-integration
  dependency dry-run results against the local index for every integration.
- `ha-version-compat.md` — which upstream monthly versions the build works for.
