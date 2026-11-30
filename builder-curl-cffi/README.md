# curl-cffi for armv7 musl

Builds the real upstream `curl-cffi` (version pinned by the official HA freeze,
currently 0.16.3 for HA 2026.10.1) for armv7 musl, enabling `pywaze` and HACS
consumers. This is the upstream package retaining its name/version/API, not a shim.

## Why a custom recipe

`curl-cffi` 0.16.3 ships prebuilt `libcurl-impersonate` binaries but no
`arm-linux-musl` one (only `arm-linux-gnueabihf`), and its `libs.json` has no
`armv7l`/`musl` entry. Its platform detection (`scripts/build.py:detect_arch`)
raises `Unsupported arch` on armv7 Alpine before `IMPERSONATE_BUILD_DIR` is even
consulted, so setting that variable alone is insufficient. The fix has two parts:

1. Patch the sdist (`patch_sdist.py`, idempotent, so reruns and version bumps keep
   working): an `armv7l`/32-bit/`musl` static entry in `libs.json`, plus
   `-Wl,-Bstatic -lstdc++ -Wl,-Bdynamic` in the Linux static link of
   `scripts/build.py` (the merged archive carries BoringSSL C++; static linking
   keeps the wheel self-contained, like upstream's musl wheels; bare
   `-static-libstdc++` is inert with gcc, the explicit `-lstdc++` scoped by
   `-Bstatic` is what pulls in libstdc++.a).
2. Compile the matching `curl-impersonate` sources (curl-cffi 0.16.3 expects
   curl-impersonate 2.2.2, read from the sdist's `scripts/build.py`) natively inside
   the ARMv7 Alpine builder, producing a combined static `libcurl-impersonate.a`
   plus headers, then build curl-cffi against it via `IMPERSONATE_BUILD_DIR`.
   Static linking embeds the library in the extension, so no separate runtime
   library install is needed in the HA image.

## Layout

- `patch_sdist.py` - host-side, prepares an extracted sdist for armv7 musl: the
  `libs.json` entry plus the static libstdc++ link flags (no-ops when present).
- `build-impersonate.sh` - runs inside the armv7 builder (`/build` = curl-impersonate
  sources read-only, `/out` = work dir with `build/` and `install/`). Installs the
  toolchain (`ninja go gperf python3-dev unzip`), then the upstream Alpine recipe
  (`make prepare-libidn2/build/checkbuild/install-strip`). Incremental: reruns reuse
  `/out/build` (cmake ExternalProject stamps); network steps (apk, libidn2 fetch,
  dep downloads) retry with backoff, each retry resuming from stamps; `apk` itself
  stays fail-fast with only its native `--timeout 300`. Then replicates upstream's
  release packaging (their build.yml "Create tar release files" step): merges
  libcurl's archive with every static dependency (zlib, zstd, brotli x3, nghttp2,
  nghttp3, ngtcp2 x2, BoringSSL x2, libidn2 when built) into one
  `libcurl-impersonate.a` via `cc -r -Wl,--whole-archive` + `ar rcs`, so the
  archive is tens of MB like upstream's instead of libcurl's ~1.4 MB. Native gcc
  keeps a dynamic libstdc++ (present in the HA image); no libc++ merge.
  The stage freezes a copy of this script per run into
  `tmp/<HA>/curl-cffi/build-impersonate-run.sh` and mounts that, so recipe edits
  can never shift a live-read script again. Delete `tmp/<HA>/curl-cffi/build` to
  force a clean rebuild.
- `build-wheel.sh` - runs inside the armv7 builder (`/src` = patched curl-cffi sdist,
  `/imp` = impersonate install with `libcurl-impersonate.a` + `include/`, `/out` =
  wheel output). Installs pinned build deps from the local index, builds the wheel
  with `IMPERSONATE_BUILD_DIR=/imp` (`--no-build-isolation` for determinism,
  after copying read-only `/src` to writable `/out/src` since setuptools writes
  `build/` next to `setup.py`), then `auditwheel repair` to
  `musllinux_1_2_armv7l` (patchelf 0.19.3 is mounted over the image's 0.18, as in
  `wheels_run_cmd`).

## Locations

- Sources/downloads: `cache/curl-cffi/` (`curl_cffi-<ver>.tar.gz` sdist from PyPI,
  `curl-impersonate-<iver>` git checkout).
- Intermediate builds: `tmp/<HA_VERSION>/curl-cffi/` (`upstream/` extracted sdist,
  `patched/` patched sdist, `build/` + `install/` impersonate build, `wheel/` output).
- Output: `<wheels-dir>/musllinux/curl_cffi-<ver>-...-musllinux_1_2_armv7l.whl` plus
  the PEP 503 index update (`index_update`, same as every other stage).

## Stage

`wheels_curl_cffi` in `build.py`, after `freeze` and before `uv_resolve`, so core and
HACS builds can consume the wheel. Skips when the pinned-version wheel is already in
the index (delete it to force a rebuild). Keeps the `curl-cffi<0` ban in
`unbuildable.txt` and the `pywaze` `EXCLUDE` entry until a built wheel passes import,
HTTPS, and impersonation checks in the target image; only then are they removed.

## Verification (target image, armv7)

- `auditwheel show` the repaired wheel.
- `docker run --rm --platform linux/arm/v7 <core-or-builder-image> python3 -c
  "from curl_cffi import requests"` (no SIGBUS/ImportError).
- HTTPS GET plus one impersonated request (`impersonate=chrome`) from inside the
  armv7 container using the built wheel.
