#!/bin/sh
# Build curl-impersonate natively inside the ARMv7 Alpine builder.
# Mounts: /build = curl-impersonate sources (read-only), /out = work dir (build/, install/).
# Incremental: reruns reuse /out/build (cmake ExternalProject stamps). Network steps retry:
# container DNS/mirrors are intermittently flaky, and every retry resumes from stamps.
set -ex
# No retry/backoff around apk by design: it must fail fast on no network.
# --timeout is apk's own flag (apk-tools 3.0.9: timeout network connections if
# no progress is made), so a stalled mirror fails instead of hanging forever.
# -u: a frozen image resolving a fresh index must heal split-out subpackages
# out of the way instead of dying on file collisions (e.g. python3-ndbm).
apk add --timeout 300 --no-progress --no-cache -u ninja go gperf python3-dev unzip
apk info -e ninja go gperf python3-dev unzip
cd /build
mkdir -p /out/install
# Same flags as upstream docker/alpine.dockerfile.
ARGS="-DCMAKE_INSTALL_PREFIX=/out/install -DCURL_CA_PATH=/etc/ssl/certs -DCURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt"
export JOBS="${JOBS:-4}"
for i in 1 2 3 4 5; do make prepare-libidn2 BUILD_DIR=/out/build && break || { if [ "$i" -eq 5 ]; then exit 1; fi; sleep 30; }; done
for i in 1 2 3; do make build BUILD_DIR=/out/build CMAKE_CONFIGURE_ARGS="$ARGS" && break || { if [ "$i" -eq 3 ]; then exit 1; fi; sleep 60; }; done
make checkbuild BUILD_DIR=/out/build CMAKE_CONFIGURE_ARGS="$ARGS"
make install-strip BUILD_DIR=/out/build CMAKE_CONFIGURE_ARGS="$ARGS"
# install-strip only ships libcurl's own objects; upstream's release packaging
# merges every static dependency into one archive (their build.yml "Create tar
# release files" step, same member list). Replicate it so IMPERSONATE_BUILD_DIR
# carries BoringSSL/nghttp2/etc. inside a single libcurl-impersonate.a.
cd /out/install/lib
for a in libz.a libzstd.a libbrotlidec.a libbrotlicommon.a libbrotlienc.a libnghttp2.a libnghttp3.a libngtcp2.a libngtcp2_crypto_boringssl.a libssl.a libcrypto.a; do
  cp "/out/build/deps/install/lib/$a" .
done
mv libcurl-impersonate.a libcurl-impersonate.orig.a
lib_list="libcurl-impersonate.orig.a libz.a libzstd.a libbrotlidec.a libbrotlicommon.a libbrotlienc.a libnghttp2.a libnghttp3.a libngtcp2.a libngtcp2_crypto_boringssl.a libssl.a libcrypto.a"
if [ -f /out/build/deps/install/lib/libidn2.a ]; then
  cp /out/build/deps/install/lib/libidn2.a .
  lib_list="$lib_list libidn2.a"
fi
cc -r -o libcurl-impersonate.full.o -Wl,--whole-archive $lib_list -Wl,--no-whole-archive
ar rcs libcurl-impersonate.a libcurl-impersonate.full.o
rm -f libcurl-impersonate.full.o
# Informational (upstream fails here; their zig path merges libc++ too): native
# gcc keeps a dynamic libstdc++ like every other C++ extension in the HA image
# (/usr/lib/libstdc++.so.6 is present there).
nm -u libcurl-impersonate.a | grep -E '[[:space:]]U (_Z|__cxa|__gxx|_Unwind)' || true
rm -f libz.a libzstd.a libbrotlidec.a libbrotlicommon.a libbrotlienc.a libnghttp2.a libnghttp3.a libngtcp2.a libngtcp2_crypto_boringssl.a libssl.a libcrypto.a libidn2.a
rm -f libcurl-impersonate.orig.a
ls -lh /out/install/lib/libcurl-impersonate.a /out/install/include/curl/curl.h
ar t /out/install/lib/libcurl-impersonate.a | wc -l
