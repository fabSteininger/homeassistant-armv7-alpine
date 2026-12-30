# Official wheels builder plus the integrations job's apk list preinstalled, for the chunk
# builders: each starts a container per package, and the builder's own `apk add` of this list
# takes minutes under QEMU; with the packages present it only refreshes the index.
ARG BUILD_FROM
FROM ${BUILD_FROM}

# Upstream integrations-job apk list, passed in as ARG APK=semicolon;separated;list.
# Kept as its own layer so edits below do not invalidate it.
ARG APK
# Heal the frozen base against the fresh index first (split-out subpackages
# would otherwise collide with files still owned by the old packages).
RUN apk upgrade --no-cache
# Rust from edge + the integrations apk list in ONE transaction: crates keep
# raising their MSRV past the frozen Alpine's toolchain (deebot-client needs
# rustc 1.99+, Alpine 3.24 ships 1.96.1). Edge must be taken atomically with
# its libxml2 stack: since the libxml2 2.15 soname bump (libxml2.so.16 in
# edge vs .so.2 in stable 3.24, breaking every build from 2026-12-20), a
# separate edge transaction half-upgrades the image (edge rust -> llvm23 ->
# libxml2.so.16 conflicts with stable libxml2-dev's =2.13.9 pin), and even a
# single transaction fails while stable candidates satisfy libxml2-dev/
# libxslt first. Version-constraining the whole stack (libxml2>=2.15, libxslt>=1.1.45
# and their -dev/-utils, plus ffmpeg/gettext/hwloc consumers) to edge
# in the same solve (unversioned names resolve to the stable candidates
# and re-create the conflict; ffmpeg's edge rebuild lives in
# edge/community, which must be listed or libxml2.so.2 ffmpeg blocks it)
# upgrades every dependent together; the builder image is a build tool, so
# running its system libs from edge is contained (wheels are audited).
RUN apk add --no-progress --no-cache -u --repository=https://dl-cdn.alpinelinux.org/alpine/edge/main --repository=https://dl-cdn.alpinelinux.org/alpine/edge/community \
        rust cargo 'libxml2>=2.15' 'libxml2-dev>=2.15' 'libxml2-utils>=2.15' 'libxslt>=1.1.45' 'libxslt-dev>=1.1.45' ffmpeg gettext hwloc \
        $(echo "${APK}" | tr ';' ' ') \
        opus-dev libvpx-dev libsrtp-dev postgresql-dev mariadb-dev geos-dev \
        libunwind-dev yajl-dev proj-dev proj-util libheif-dev

# Our extras that upstream's list lacks are part of the same transaction above (one
# resolver pass; a separate layer reintroduces the split-transaction conflict).
# Keep in sync with APK_EXTRA in build.py: aiortc (opus, vpx), pylibsrtp (srtp2),
# psycopg2 (postgresql), mysqlclient (mariadb), shapely (geos), py-spy (libunwind),
# ijson (yajl), pyproj (proj, proj-util), pillow-heif (heif).
