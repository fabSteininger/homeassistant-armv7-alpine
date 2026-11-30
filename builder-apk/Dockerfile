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
# Rust from edge: crates keep raising their MSRV past the frozen Alpine's toolchain
# (deebot-client 18.7.0 needs rustc 1.99, Alpine 3.24 ships 1.96.1)
RUN apk upgrade --no-cache --repository=https://dl-cdn.alpinelinux.org/alpine/edge/main rust cargo
RUN apk add --no-progress --no-cache -u $(echo "${APK}" | tr ';' ' ')

# Our extras that upstream's list lacks, as a separate layer so changing them does
# not rebuild the layer above. Hardcoded here; keep in sync with APK_EXTRA in build.py:
# aiortc (opus, vpx), pylibsrtp (srtp2), psycopg2 (postgresql), mysqlclient (mariadb),
# shapely (geos), py-spy (libunwind), ijson (yajl), pyproj (proj, proj-util),
# pillow-heif (heif).
RUN apk add --no-progress --no-cache -u \
    opus-dev libvpx-dev libsrtp-dev postgresql-dev mariadb-dev geos-dev \
    libunwind-dev yajl-dev proj-dev proj-util libheif-dev
