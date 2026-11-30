#!/bin/sh
# Build the curl-cffi wheel against a locally built libcurl-impersonate.
# Mounts: /src = patched curl-cffi sdist, /imp = impersonate install
# (libcurl-impersonate.a + include/), /out = wheel output dir.
# Env: INDEX = local wheel index URL, CFFI_PIN = pinned cffi version (e.g. cffi==2.0.0).
# Patchelf 0.19.3 is expected at /usr/local/bin/patchelf (mounted over the image's one).
set -ex
patchelf --version
ls -lh /imp/libcurl-impersonate.a /imp/include/curl/curl.h
pip3 install --no-cache-dir --index-url "$INDEX/musllinux-index/" --extra-index-url https://pypi.org/simple/ "$CFFI_PIN" setuptools wheel cffi
export IMPERSONATE_BUILD_DIR=/imp
export IMPERSONATE_LINK_TYPE=static
mkdir -p /out/wheel /out/repaired
# /src is mounted read-only; setuptools writes build/ + egg-info next to setup.py.
rm -rf /out/src
cp -r /src /out/src
cd /out/src
pip3 wheel --no-deps --no-build-isolation --no-cache-dir -w /out/wheel .
auditwheel show /out/wheel/*.whl || true
auditwheel repair --plat musllinux_1_2_armv7l -w /out/repaired /out/wheel/*.whl
auditwheel show /out/repaired/*.whl
ls -lh /out/repaired/
# Smoke gate before the wheel may enter the shared index.
pip3 install --no-cache-dir --index-url "$INDEX/musllinux-index/" --extra-index-url https://pypi.org/simple/ /out/repaired/*.whl
# Run from outside /out/src: cwd shadows the installed package otherwise
# (the source tree has no compiled _wrapper), masking a good wheel.
cd /tmp && python3 -c "from curl_cffi import requests; print('curl-cffi smoke ok')"
# Drop the copied sources: they are root-owned, and leaving them would deny the
# host-side cleanup of wheel-out on rerun for a rootless run.
rm -rf /out/src
