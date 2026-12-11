# HA monthly versions vs current script + patches (static check, no builds)

Checked 2026-11-17 by sparse-checking out `core`, `docker`, `docker-base` and
`wheels` at each monthly tag and running build.py's own parsers (`wheels_version`,
`wheels_job_inputs`, `BASE_IMAGE_VERSION` / `BUILD_FROM` / `PYTHON_VERSION`
regexes), `git apply --check` for all four `patches/*.patch`, and PyPI sdist
checks for `patch_sdist.py`. Image builds, boot test, freeze-from-official-image
and publish are runtime-only and not covered.

Base image tag form: `armv7-base-python:<python>-alpine<alpine>-<docker_base>`
(locally `local/<wheels-dir>/…`, upstream `ghcr.io/home-assistant/…` for other arches).

| HA | wheels | docker (ha-base) | python | base image tag | works as-is? | notes |
|---|---|---|---|---|---|---|
| 2025.12.0 | 2025.11.0 | 2025.11.3 | 3.13 (full unknown) | 3.13-alpine3.22-2025.11.3 | No | anchor regex; multi-stage BUILD_FROM; docker.patch N/A; docker-base.patch N/A (3.13 era) |
| 2026.1.0 | 2025.12.0 | 2025.12.0 | 3.13 (full unknown) | 3.13-alpine3.22-2025.12.1 | No | same as 2025.12 |
| 2026.2.0 | 2025.12.0 | 2025.12.0 | 3.13 (full unknown) | 3.13-alpine3.22-2025.12.1 | No | same as 2025.12 |
| 2026.3.0 | 2025.12.0 | 2026.01.0 | 3.14 (full unknown) | 3.14-alpine3.22-2025.12.2 | No | multi-stage BUILD_FROM; docker.patch N/A; docker-base.patch context mismatch |
| 2026.4.0 | 2025.12.0 | 2026.01.0 | 3.14 (full unknown) | 3.14-alpine3.22-2025.12.2 | No | same as 2026.3 |
| 2026.5.0 | 2025.12.0 | 2026.01.0 | 3.14 (full unknown) | 3.14-alpine3.22-2025.12.2 | No | same as 2026.3 |
| 2026.6.0 | 2025.12.0 | 2026.05.0 | 3.14.5 | 3.14-alpine3.22-2026.05.0 | Yes | see caveats |
| 2026.7.0 | 2026.07.0 | 2026.07.0 | 3.14.6 | 3.14-alpine3.24-2026.06.1 | Yes | see caveats |
| 2026.8.0 | 2026.07.0 | 2026.07.0 | 3.14.6 | 3.14-alpine3.24-2026.06.1 | Yes | see caveats |
| 2026.9.0 | 2026.07.0 | 2026.07.0 | 3.14.6 | 3.14-alpine3.24-2026.06.1 | Yes | see caveats |
| 2026.10.0 | 2026.07.0 | 2026.07.0 | 3.14.6 | 3.14-alpine3.24-2026.06.1 | Yes | triple verified; full sweep not rerun |
| 2026.12.0–2026.12.2 | 2026.10.0 | 2026.10.3 | 3.14.10 | 3.14-alpine3.24-2026.10.3 | Yes (delta) | all four patches `git apply --check` clean (checked 2026-12-11); identical chain across 12.0/12.1/12.2, so the delta pipeline (.github/workflows/build.yml) reuses upstream's published base images and wheel index and builds only the missing pins |

## Caveats for "Yes" rows

- `core` index ARGs (`PIP_FIND_LINKS`/`UV_*`) come from `patches/core.patch`
  (verified they land), not from the upstream Dockerfile.
- `curl-cffi`: none of these versions pins it (`pywaze` only gained a
  `curl-cffi` dependency in 1.2.4, i.e. 2026.10+), so `stage_wheels_curl_cffi`
  falls back to building 0.16.3, which succeeds with the current sdist/patch
  but is unneeded work. Consider skipping the stage when the freeze lacks it.
- Runtime-only stages (official-image freeze, image builds, boot test, R2
  publish, HACS resolve of that era's integration set) were not checked.

## What would unblock the "No" rows

1. `wheels_version` regex: tolerate a YAML anchor between `uses:` and the
   action (`uses: (?:&\S+ )?home-assistant/wheels@…`). One line; jobs already
   parse through the alias (verified).
2. `versions()`: when the docker Dockerfile has the old multi-stage layout
   (bare `ARG BUILD_FROM`, tags ≤ 2026.01.0), fall back to `build.yaml`
   `build_from.aarch64` (`…-base-python:<py>-alpine<alpine>-<base>`), verified
   working for all five failing versions.
3. Era variants: `docker.patch` for the multi-stage Dockerfile (add
   `ARG PIP_FIND_LINKS` after the final `FROM`), and `docker-base.patch` for
   the 3.13 Dockerfiles (2025.12–2026.2) and the old 3.14 context (2026.3–2026.5).
4. Old `docker-base` Dockerfiles declare bare `ARG PYTHON_VERSION` with no
   default, so `python_full` needs a manual per-version pin (only major.minor
   is derivable from the `python/` dir name).
