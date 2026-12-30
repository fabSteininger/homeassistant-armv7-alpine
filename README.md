# Home Assistant for armv7 (Alpine/musl)

[![Build armv7 Home Assistant image](https://github.com/fabSteininger/homeassistant-armv7-alpine/actions/workflows/build.yml/badge.svg)](https://github.com/fabSteininger/homeassistant-armv7-alpine/actions/workflows/build.yml)
[![CI (static checks)](https://github.com/fabSteininger/homeassistant-armv7-alpine/actions/workflows/ci.yml/badge.svg)](https://github.com/fabSteininger/homeassistant-armv7-alpine/actions/workflows/ci.yml)

Unofficial fork of [valievkarim/homeassistant-armv7-alpine](https://github.com/valievkarim/homeassistant-armv7-alpine),
which builds Home Assistant Core images and a matching Python wheel index for
32-bit ARM (`linux/arm/v7`: Raspberry Pi 2/3, Zero 2 W, Cubietruck/Cubieboard3
and the like) from the official Dockerfiles with the official wheels builder
under QEMU. It is not affiliated with or supported by Home Assistant or the
Open Home Foundation.

This fork adds what upstream's setup lacked for a reproducible rebuild of a
newer release:

- **Always builds the latest official release by default** — the chain
  (docker/wheels/CPython/Alpine tags), freeze, and pins are resolved from the
  requested release's own tags at build time (see `build.py`'s `versions()`
  and `ha-version-compat.md`), and all four `patches/*.patch` are verified
  to apply by CI before any build.
- **GitHub Actions pipeline** (`.github/workflows/build.yml`) that rebuilds the
  image, pushes it to GHCR, moves the floating tags, and publishes a GitHub
  Release — always as a **delta** (reuse published base images and wheel
  index for the release's exact chain, compile only the missing wheels), so
  it fits in GitHub-hosted runner limits. A scheduled watcher
  (`.github/workflows/build-latest.yml`) dispatches it automatically for each
  new official Home Assistant release.
- `tools/seed_index.py`: seeds a local wheel directory from the public index
  over plain HTTP, downloading only the wheels the requested release's pins
  need and that PyPI cannot serve (no R2 credentials needed).
- `build.py` stages `ensure_base` (reuse base images for the exact chain
  tags: our own GHCR copy first, then upstream's, else built from the
  official CPython/docker-base sources) and `core_download` (PyPI wheels
  from the plan), and a CI-aware `push` stage (`GITHUB_TOKEN`, `$REGISTRY`,
  skips images a delta build did not produce).

## Images

Latest built by this repo's pipeline:

```
ghcr.io/fabSteininger/homeassistant-armv7-alpine/armv7-homeassistant:latest
ghcr.io/fabSteininger/homeassistant-armv7-alpine/armv7-homeassistant:stable
```

| Tag | Meaning |
|---|---|
| `:latest`, `:stable` | Newest successful build (moved automatically on every successful push) |
| `:<version>` | Pinned release (e.g. the version in the [Releases](https://github.com/fabSteininger/homeassistant-armv7-alpine/releases) list) — checksum-stable, recommended for Compose files |

Available versions are listed on the
[Releases page](https://github.com/fabSteininger/homeassistant-armv7-alpine/releases)
(each successful build publishes one) and on the GHCR package page. Upstream's
published tags use the same image naming under `ghcr.io/valievkarim/...`,
including its own `:latest`/`:stable`.

## Running it

Follow the official [Home Assistant Container guide](https://www.home-assistant.io/installation/linux/),
replacing `ghcr.io/home-assistant/home-assistant:stable` with one of the
image tags above. The guide's Compose file already maps a persistent
`/config` volume; keep that mapping. Minimal example:

```yaml
services:
  homeassistant:
    container_name: homeassistant
    image: ghcr.io/fabSteininger/homeassistant-armv7-alpine/armv7-homeassistant:latest
    volumes:
      - ./config:/config
    network_mode: host
    privileged: true
```

Then start it as in the official guide and open http://\<device\>:8123.

## Building via GitHub Actions (recommended)

1. Push/fork this repo to your GitHub account (the **first push to GHCR creates
   private packages** — after the first successful run, open each package under
   your profile → Packages → `armv7-homeassistant` → Package settings → Change
   visibility → Public, once).
2. **Actions → Build armv7 Home Assistant image → Run workflow.** Input
   `ha_version` defaults to `latest` (newest stable official release, resolved
   once at run start); pass an explicit version to rebuild that exact release.
   Optional inputs: `boottest`, `tag_latest` (default `true`: also moves
   `:latest`/`:stable`), `timeout_minutes`, `runner` (e.g. `self-hosted`).
3. On success the run pushes `ghcr.io/<owner>/<repo>/armv7-homeassistant:<version>`
   (plus `:latest`/`:stable`), creates the GitHub Release `v<version>`, and
   saves the wheel cache for the next run.
4. The scheduled **Build latest official Home Assistant** workflow
   (`.github/workflows/build-latest.yml`, daily) checks whether the newest
   official release already has an image in GHCR and dispatches the build
   above for it if not — that is the whole "new release" process, no manual
   steps. It waits up to 3 days for upstream's armv7 base image of a brand-new
   chain before building the base from official sources itself, and is a
   no-op for releases already built. To re-point `:latest`/`:stable` at an
   already-published version without rebuilding, run the
   **Tag latest/stable** workflow.

### Why the delta build is deterministic for future releases

Given a `ha_version`, every input is derived from that release itself, never
from "whatever is current":

1. `build.py`'s `versions()` clones home-assistant `core` at `<ha_version>`,
   `docker` at its `BASE_IMAGE_VERSION`, `docker-base`/`wheels` at the tags
   those workflows pin, and applies `patches/*.patch` (fails loudly if they
   stop applying — `ci.yml` pre-checks this for the default version).
2. The freeze is read from the official `ghcr.io/home-assistant/home-assistant:<ha_version>`
   arm64 image (or the committed `freeze/official-<ha_version>.txt`).
3. `tools/seed_index.py --prefer-pypi` downloads from the public index only
   the wheels matching the freeze + requirements pins that PyPI cannot serve
   for armv7/musl/the release's CPython (pure and PyPI-shipped wheels come
   from PyPI in the download stage) — valievkarim's index is used only where
   it is the sole prebuilt source (HA's own musl index carries no armv7
   wheels for the current CPython). Pins in neither place are compiled from
   sdist.
4. `ensure_base` reuses published `armv7-base-python` /
   `armv7-homeassistant-base` images for the exact chain tags (our own GHCR
   copy first, then upstream's — same recipe); if neither exists yet
   (brand-new monthly chain) they are built locally from the official
   CPython/docker-base sources at the resolved tag.
5. `plan`/`core_download`/`wheels_chunks` compile or download only pins still
   missing, then `core` builds and `verify` asserts version parity with the
   official image. `push` publishes to `ghcr.io/<owner>/<repo>/...`, followed
   by the `:latest`/`:stable` floating tags and the GitHub Release.
   (Upstream's `wheels_integrations`/`wheels_core` re-check jobs are skipped in
   the delta: they re-install the full freeze under emulation to re-verify
   what seeding + chunks already provided. The core stage's `--no-build`
   install fails loudly if any wheel is missing, and `verify` catches drift.
   Set `HA_PARALLEL=<n>` locally to match your CPU count.)

Patch releases within a month share the chain and index with their `.0`, so
step 5 is a handful of wheels (tens of minutes warm-cache). A brand-new
monthly chain may need more compiled wheels until upstream's armv7 release
for it lands — the same pipeline still produces the image, it just takes
longer (use a `self-hosted` runner and larger `timeout_minutes` in that case).

Every push/PR to `main` also runs `.github/workflows/ci.yml`: Python compiles,
workflow YAML parses, `build.yml` stage names are checked against `build.py`,
freeze files are checked for duplicate pins, and the version chain + patches
are verified against `DEFAULT_HA_VERSION`.

## Rebuilding locally

Prerequisites: Docker with armv7 binfmt/QEMU (`docker run --privileged
--rm tonistiigi/binfmt --install arm,arm64`), Python ≥3.12 with
[uv](https://docs.astral.sh/uv/), GNU parallel, and `gh` (push only, with
`write:packages`).

Delta rebuild (minutes-to-hours, depending on QEMU). Replace `<version>`
with the Home Assistant release to build; after the first `build.py` run,
`ls src/` shows the resolved chain directories:

```bash
export HA_VERSION=<version>
export REGISTRY=ghcr.io/<you>/homeassistant-armv7-alpine   # push/pull destination

uv run python build.py --python-optimize freeze           # clones core/docker/docker-base/wheels at the resolved tags
ls src/                                                    # note the exact <repo>-<tag> directory names

uv run python tools/seed_index.py \
  freeze/official-$HA_VERSION.txt \
  src/core-$HA_VERSION/requirements.txt \
  src/core-$HA_VERSION/requirements_all.txt \
  src/wheels-*/requirements.txt \
  src/wheels-*/requirements_cp*.txt \
  src/docker-*/requirements.txt \
  --prefer-pypi --wheels-dir wheels/musllinux \
  --python <python-from-versions-output> --report tmp/seed-missing.txt

uv run python build.py --python-optimize ensure_base
uv run python build.py --python-optimize wheels_builder wheels_builder_deps wheels_builder_apk
uv run python build.py --python-optimize \
  wheels_curl_cffi uv_resolve plan core_download wheels_chunks \
  core verify
uv run python build.py --python-optimize push   # gh auth login -h github.com -s write:packages
```

(The `--python` value for the seed step is the release's CPython major.minor
as resolved by `build.versions()` — the Actions seed step prints it.)

Full from-scratch rebuild (upstream's original path — hours to days under QEMU):

```bash
./build-3.sh                      # every release in its VERSIONS list
# or: HA_VERSION=<version> ./build.py --python-optimize all push
```

## Wheel index

PyPI ships no `armv7-musl` wheels for compiled dependencies, so without an
index every install compiles numpy/scipy/grpcio/… on the device (hours, often
OOM). Upstream's index holds prebuilt `musllinux_1_2_armv7l` wheels for the
full dependency closure plus all HACS integrations:

```
https://ha-armv7-wheels.scopeful.io/musllinux-index/
```

Images reference this index (ahead of the official one) so runtime dependency
installs resolve prebuilt wheels instead of compiling on the device. Note the
delta caveat: wheels a delta build compiles locally (newly added compiled
dependencies of a release) are used to build the image — that release's core
pins are installed from the local index — but they are not added to upstream's
public index, so a runtime install that needs such a wheel would still
compile on the device. The full pipeline (`./build.py … publish`, needing
upstream's R2 keys) is the way to extend the public index itself.

## How the wheel index is built (upstream)

Each release pins the exact package versions of the official arm64 image
(`freeze/official-<ver>.txt`). For every pin, in order:

1. **Reuse** a compatible prebuilt wheel from the official HA musl index.
2. **Download** pure-Python wheels from PyPI (nothing to compile).
3. **Rebuild from the PyPI sdist** in the musl builder and repair with
   auditwheel — the bulk of the index (numpy, scipy, grpcio, …).
4. **Shim packages** (`shims/`) — local sources for dependencies with no
   armv7 build at all (e.g. `mini-racer`, backed by QuickJS instead of V8).

All HACS integrations go through the same pipeline (see `build.py --help` and
`reports/hacs-<ver>-ok.txt`).

## Per-release records

- `freeze/official-<ver>.txt` — the official arm64 image's package freeze the
  release is pinned to.
- `reports/hacs-<ver>-ok.txt` / `hacs-<ver>-failed.txt` — HACS-integration
  dependency dry-run results for every integration (full builds).
- `ha-version-compat.md` — which upstream monthly versions the build works for.
