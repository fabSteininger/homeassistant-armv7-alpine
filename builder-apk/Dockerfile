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
# rustc 1.99+, Alpine 3.24 ships 1.96.1). Doing edge as a separate `apk upgrade`
# transaction breaks when edge ships an incompatible soname bump (libxml2
# 2.15 in edge vs 2.13 in stable broke every build from 2026-12-20: the edge
# transaction dragged libxml2.so.16 in, then the stable apk-add below could
# not reconcile). One resolver pass picks a consistent set (edge rust/cargo,
# stable everything else) and cannot leave a half-upgraded edge state behind.
RUN apk add --no-progress --no-cache -u --repository=https://dl-cdn.alpinelinux.org/alpine/edge/main \
        rust cargo \
        $(echo "${APK}" | tr ';' ' ') \
        opus-dev libvpx-dev libsrtp-dev postgresql-dev mariadb-dev geos-dev \
        libunwind-dev yajl-dev proj-dev proj-util libheif-dev

# Our extras that upstream's list lacks are part of the same transaction above (one
# resolver pass; a separate layer reintroduces the split-transaction conflict).
# Keep in sync with APK_EXTRA in build.py: aiortc (opus, vpx), pylibsrtp (srtp2),
# psycopg2 (postgresql), mysqlclient (mariadb), shapely (geos), py-spy (libunwind),
# ijson (yajl), pyproj (proj, proj-util), pillow-heif (heif).
