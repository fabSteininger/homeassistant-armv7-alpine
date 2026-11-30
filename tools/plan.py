#!/usr/bin/env python3
"""Plan armv7 musl wheel build chunks from a uv-resolved, fully pinned requirement set.

PYTHON_FULL_VERSION (environment, e.g. 3.14.6) is the target CPython.

Packages in SKIP_BINARY (the builder's --skip-binary list, ';'-separated) are always built from
source, like the builder does when they are not in the index.

Writes to the output directory:
  skip-binary.txt   packages whose only armv7 wheel on PyPI is a glibc linux_armv7l one
  unbuildable.txt   pins with neither an armv7 musl wheel nor an sdist, left out
  not-installable.txt  pins whose release no file of supports PYTHON_FULL_VERSION
                    (Requires-Python), left out: no device could install them either
  download.txt      pins not in the local index that have a usable wheel on PyPI
  NN-layerK.txt     compiled build dependencies, layered by build-dependency depth
  NN-runtime.txt    remaining packages to build from source, dependencies first (one file;
                    the builder queues one job per line)
"""

import io
import logging
import os
import re
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import httpx
from beartype import beartype
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.tags import Tag, compatible_tags, cpython_tags
from packaging.utils import NormalizedName, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.net import robust_response

logger = logging.getLogger(__name__)

PYTHON_FULL = os.environ["PYTHON_FULL_VERSION"]
PYTHON = tuple(int(n) for n in PYTHON_FULL.split(".")[:2])
ABI = f"cp{PYTHON[0]}{PYTHON[1]}"
MUSL_PLATFORMS = [f"musllinux_1_{minor}_armv7l" for minor in (2, 1, 0)]
GLIBC_PLATFORM = "linux_armv7l"
# pip's default when a sdist has no [build-system]
DEFAULT_BUILD_REQUIRES = ["setuptools>=40.8.0"]
RESOLVED_LINE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>\S+)\s+# via (?P<via>.+)$")


@beartype
def target_tags(platforms: list[str]) -> frozenset[Tag]:
    return frozenset([*cpython_tags(PYTHON, abis=[ABI], platforms=platforms), *compatible_tags(PYTHON, ABI, platforms)])


MUSL_TAGS = target_tags(MUSL_PLATFORMS)
GLIBC_TAGS = target_tags([GLIBC_PLATFORM]) - target_tags([])
MARKER_ENV = {
    **default_environment(),
    "implementation_name": "cpython",
    "platform_machine": "armv7l",
    "platform_python_implementation": "CPython",
    "platform_system": "Linux",
    "python_full_version": PYTHON_FULL,
    "python_version": f"{PYTHON[0]}.{PYTHON[1]}",
    "sys_platform": "linux",
    "os_name": "posix",
}


@dataclass(frozen=True)
class Pin:
    name: NormalizedName
    version: Version


@dataclass(frozen=True)
class Release:
    has_musl_wheel: bool
    has_glibc_wheel: bool
    sdist_url: str | None
    python_ok: bool


@beartype
def releases_by_version(project: dict) -> dict[Version, list[dict]]:
    """Release files keyed by version; legacy non-PEP 440 versions are skipped, as pip does."""
    result = {}
    for v, files in project["releases"].items():
        try:
            result[Version(v)] = files
        except InvalidVersion:
            continue
    return result


@beartype
def parse_resolved(path: Path) -> tuple[dict[NormalizedName, list[Pin]], dict[NormalizedName, set[NormalizedName]]]:
    """Return pins (per package, newest first: merged resolutions may hold several versions) and
    dependents (package -> packages requiring it) from `uv pip compile --annotation-style line`."""
    pins: dict[NormalizedName, list[Pin]] = {}
    via: dict[NormalizedName, set[str]] = {}
    for line in path.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        m = RESOLVED_LINE.match(line)
        assert m, f"unexpected line in {path}: {line!r}"
        name = canonicalize_name(m["name"])
        pin = Pin(name, Version(m["version"]))
        if pin not in pins.setdefault(name, []):
            pins[name].append(pin)
        via.setdefault(name, set()).update(v.strip() for v in m["via"].split(","))
    for versions in pins.values():
        versions.sort(key=lambda p: p.version, reverse=True)
    dependents: dict[NormalizedName, set[NormalizedName]] = {}
    for name, sources in via.items():
        dependents[name] = {canonicalize_name(s) for s in sources if not s.startswith("-")}
        unknown = dependents[name] - pins.keys()
        assert not unknown, f"{name} required by unresolved {unknown}"
    return pins, dependents


@beartype
def local_index(wheels_dir: Path, skip_binary: set[NormalizedName]) -> set[tuple[NormalizedName, Version]]:
    """Pins with a wheel in the index for this Python; for SKIP_BINARY packages (built from
    source, for their compiled variant) only a compiled wheel counts, not a pure-Python
    fallback. Another CPython's wheels are skipped, not an error."""
    result = set()
    for whl in wheels_dir.glob("*.whl"):
        name, version, _, tags = parse_wheel_filename(whl.name)
        # A file may advertise several platform tags; pip installs it if any
        # tag is supported and ignores the rest, so one tag of ours suffices.
        # Glibc-only or foreign-only files still fail here.
        assert any(t.platform in ("any", *MUSL_PLATFORMS) for t in tags), f"non armv7 musl wheel in index: {whl.name}"
        if not tags & MUSL_TAGS:
            continue
        if name not in skip_binary or any(t.platform != "any" for t in tags):
            result.add((name, version))
    return result


@beartype
def supports_python(requires_python: str | None) -> bool:
    if not requires_python:
        return True
    try:
        return SpecifierSet(requires_python).contains(Version(PYTHON_FULL), prereleases=True)
    except InvalidSpecifier:
        return False


@beartype
def classify(files: list[dict]) -> Release:
    musl = glibc = False
    sdist_url = None
    python_ok = any(supports_python(f.get("requires_python")) for f in files)
    for f in files:
        if f["packagetype"] == "sdist":
            sdist_url = f["url"]
            continue
        if f["packagetype"] != "bdist_wheel":
            continue
        _, _, _, tags = parse_wheel_filename(f["filename"])
        musl |= bool(tags & MUSL_TAGS)
        glibc |= bool(tags & GLIBC_TAGS)
    return Release(musl, glibc, sdist_url, python_ok)


class PyPI:
    @beartype
    def __init__(self, client: httpx.Client, sdist_cache: Path) -> None:
        self.client = client
        self.sdist_cache = sdist_cache
        self.projects: dict[NormalizedName, dict] = {}

    @beartype
    def project(self, name: NormalizedName) -> dict:
        if name not in self.projects:
            r = robust_response(self.client.get, f"https://pypi.org/pypi/{name}/json")
            self.projects[name] = r.json()
        return self.projects[name]

    @beartype
    def release(self, pin: Pin) -> Release:
        releases = releases_by_version(self.project(pin.name))
        assert pin.version in releases, f"{pin} not found on PyPI"
        return classify(releases[pin.version])

    @beartype
    def sdist(self, url: str) -> bytes:
        path = self.sdist_cache / url.rsplit("/", 1)[1]
        if not path.exists():
            r = robust_response(self.client.get, url)
            fd, tmp = tempfile.mkstemp(dir=self.sdist_cache, prefix=f".{path.name}.", suffix=".part")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(r.content)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        return path.read_bytes()

    @beartype
    def choose_build_version(self, req: Requirement, pins: dict[NormalizedName, list[Pin]], built: set[tuple[NormalizedName, Version]]) -> Pin:
        """Version an isolated build env installs for `req`: the newest resolved one it allows, else
        pip prefer-binary's (newest with a wheel, on PyPI or in the local index, else newest)."""
        name = canonicalize_name(req.name)
        for pin in pins.get(name, []):
            if req.specifier.contains(pin.version, prereleases=True):
                return pin
        releases = {v: files for v, files in releases_by_version(self.project(name)).items() if files}
        candidates = sorted(req.specifier.filter(releases), reverse=True)
        assert candidates, f"no PyPI release satisfies build requirement {req}"
        for v in candidates:
            if (name, v) in built or classify(releases[v]).has_musl_wheel:
                return Pin(name, v)
        return Pin(name, candidates[0])


@beartype
def build_requires(sdist: bytes, url: str) -> list[Requirement]:
    pyproject: bytes | None = None
    if url.endswith((".tar.gz", ".tgz")):
        with tarfile.open(fileobj=io.BytesIO(sdist)) as tar:
            members = [m for m in tar.getmembers() if re.fullmatch(r"[^/]+/pyproject\.toml", m.name)]
            if members:
                pyproject = tar.extractfile(members[0]).read()
    elif url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(sdist)) as z:
            names = [n for n in z.namelist() if re.fullmatch(r"[^/]+/pyproject\.toml", n)]
            if names:
                pyproject = z.read(names[0])
    else:
        raise ValueError(f"unknown sdist format: {url}")
    requires = DEFAULT_BUILD_REQUIRES
    if pyproject is not None:
        requires = tomllib.loads(pyproject.decode()).get("build-system", {}).get("requires", DEFAULT_BUILD_REQUIRES)
    reqs = [Requirement(r) for r in requires]
    return [r for r in reqs if r.marker is None or r.marker.evaluate(MARKER_ENV)]


@beartype
def topo_order(nodes: Iterable[NormalizedName], dependents: dict[NormalizedName, set[NormalizedName]]) -> list[NormalizedName]:
    """Kahn's algorithm, dependencies first; fails on cycles."""
    nodes = sorted(nodes)
    deps_count = {n: 0 for n in nodes}
    for n in nodes:
        for d in dependents[n]:
            deps_count[d] += 1
    ready = sorted(n for n in nodes if deps_count[n] == 0)
    order = []
    while ready:
        n = ready.pop(0)
        order.append(n)
        for d in sorted(dependents[n]):
            deps_count[d] -= 1
            if deps_count[d] == 0:
                ready.append(d)
    cycle = [n for n in nodes if deps_count[n] > 0]
    assert not cycle, f"dependency cycle among {cycle}"
    return order


@beartype
def layers(build_deps: dict[Pin, set[Pin]]) -> list[list[Pin]]:
    """Group compiled build dependencies by depth: layer 0 needs no compiled build deps."""
    layer: dict[Pin, int] = {}

    @beartype
    def depth(p: Pin, stack: tuple[Pin, ...]) -> int:
        assert p not in stack, f"build dependency cycle: {stack + (p,)}"
        if p not in layer:
            layer[p] = 1 + max((depth(d, stack + (p,)) for d in build_deps[p]), default=-1)
        return layer[p]

    tools = {d for ds in build_deps.values() for d in ds}
    for p in tools:
        depth(p, ())
    return [sorted((p for p in tools if layer[p] == k), key=lambda p: p.name) for k in range(max(layer.values(), default=-1) + 1)]


@beartype
def write_list(path: Path, pins: list[Pin]) -> None:
    path.write_text("".join(f"{p.name}=={p.version}\n" for p in pins))
    logger.info("%s: %d packages", path.name, len(pins))


@beartype
def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    assert len(sys.argv) == 6, "usage: plan.py RESOLVED WHEELS_DIR SDIST_CACHE OUT_DIR SKIP_BINARY"
    resolved, wheels_dir, sdist_cache, out = map(Path, sys.argv[1:5])
    skip_binary = {canonicalize_name(n) for n in sys.argv[5].split(";")}
    assert wheels_dir.is_dir() and sdist_cache.is_dir() and out.is_dir()
    assert not list(out.iterdir()), f"{out} must be empty"

    pins, dependents = parse_resolved(resolved)
    all_pins = [p for versions in pins.values() for p in versions]
    built = local_index(wheels_dir, skip_binary)
    with httpx.Client(timeout=120, follow_redirects=True) as client, ThreadPoolExecutor(16) as pool:
        pypi = PyPI(client, sdist_cache)
        todo = [p for p in all_pins if (p.name, p.version) not in built]
        releases = dict(zip(todo, pool.map(pypi.release, todo), strict=True))
        not_installable = sorted((p for p, r in releases.items() if not r.python_ok), key=lambda p: p.name)
        if not_installable:
            logger.warning("Requires-Python excludes %s, left out: %s", PYTHON_FULL, not_installable)
        for p in not_installable:
            del releases[p]

        glibc = sorted(p.name for p, r in releases.items() if r.has_glibc_wheel and not r.has_musl_wheel)
        need = {p for p, r in releases.items() if not r.has_musl_wheel or p.name in skip_binary}
        download = sorted((p for p in releases if p not in need), key=lambda p: (p.name, p.version))
        unbuildable = sorted((p for p in need if releases[p].sdist_url is None), key=lambda p: (p.name, p.version))
        if unbuildable:
            logger.warning("no armv7 musl wheel and no sdist, left out: %s", unbuildable)
        need -= set(unbuildable)
        logger.info("%d pins, %d in local index, %d to build from source, glibc-only wheels: %s", len(all_pins), len(built & {(p.name, p.version) for p in all_pins}), len(need), glibc)

        # Compiled build dependencies, recursively; build_deps[p] = build deps of p that need building
        sdist_urls = {p: releases[p].sdist_url for p in need}
        build_deps: dict[Pin, set[Pin]] = {}
        queue = list(need)
        while queue:
            batch = [p for p in queue if p not in build_deps]
            queue = []
            reqs = dict(zip(batch, pool.map(lambda p: build_requires(pypi.sdist(sdist_urls[p]), sdist_urls[p]), batch), strict=True))
            for p, rs in reqs.items():
                chosen = list(pool.map(lambda r: pypi.choose_build_version(r, pins, built), rs))
                compiled = set()
                for c in chosen:
                    if (c.name, c.version) in built:
                        continue
                    if c not in sdist_urls:
                        r = pypi.release(c)
                        if r.has_musl_wheel:
                            continue
                        assert r.sdist_url, f"build dependency {c} has no armv7 musl wheel and no sdist"
                        sdist_urls[c] = r.sdist_url
                    compiled.add(c)
                build_deps[p] = compiled
                queue.extend(compiled - build_deps.keys())

    tool_pins = {d for ds in build_deps.values() for d in ds}
    chunks = layers(build_deps)
    names = [f"layer{k}" for k in range(len(chunks))]

    rest = [p for n in topo_order(pins, dependents) for p in pins[n] if p in need and p not in tool_pins]
    if rest:
        chunks.append(rest)
        names.append("runtime")

    (out / "skip-binary.txt").write_text("".join(f"{n}\n" for n in glibc))
    write_list(out / "download.txt", download)
    write_list(out / "unbuildable.txt", unbuildable)
    write_list(out / "not-installable.txt", not_installable)
    for i, (chunk, name) in enumerate(zip(chunks, names, strict=True)):
        write_list(out / f"{i:02d}-{name}.txt", chunk)


if __name__ == "__main__":
    main()
