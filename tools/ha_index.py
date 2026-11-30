#!/usr/bin/env python3
"""Bring our wheel index in line with HA's index, for what the official arm64 image can install.

Usage:
  ha_index.py pure CONSTRAINTS WHEELS_DIR CACHE_DIR PYTHON_FULL_VERSION [STAGING_DIR]
      Import the pure-Python wheels of HA's index that both images can install. Official images
      install custom integration requirements with HA's index first (unsafe-first-match), so they
      get the highest version there; our index is first on armv7, so holding HA's pure-Python
      wheels makes armv7 devices pick the same versions. Left out: versions CONSTRAINTS rules out
      (HA's package_constraints.txt, which every runtime install of both images uses: pins,
      minimums, bans), wheels whose Requires-Python excludes PYTHON_FULL_VERSION, and files
      WHEELS_DIR already has. Downloads are kept in CACHE_DIR, so a rerun only fetches new files.
      Imports stage outside the served WHEELS_DIR first: STAGING_DIR (per-run tmp, e.g.
      v.tmp/ha-index-import) holds a unique ha-index-* subdirectory whose .part files are
      atomically renamed into WHEELS_DIR. STAGING_DIR must be on the same filesystem as
      WHEELS_DIR; a mismatch fails before any copy rather than importing non-atomically.
      Without STAGING_DIR, staging uses CACHE_DIR/.ha-index-import, which must share a
      filesystem with WHEELS_DIR (a mismatch fails before any copy).
  ha_index.py compiled CONSTRAINTS UNBUILDABLE PURE_ONLY WHEELS_DIR PYTHON_FULL_VERSION OUT_DIR
      Target: for each project with compiled wheels in HA's index that the official arm64 image
      can install, its newest version V(P) allowed by CONSTRAINTS and UNBUILDABLE. Target state:
      WHEELS_DIR holds a compiled wheel of P==V(P) that armv7 can install (a pure-Python fallback
      doesn't count: arm64 gets the fast variant), or any wheel of it for projects in PURE_ONLY
      (their compiled variant can't be built from the sdist). Writes the pairs not in that state to
      OUT_DIR/resolved.txt (plan.py input) and, to OUT_DIR/skip.txt, those of them that PyPI has
      no compiled armv7 wheel of, which must be built from source (--skip-binary). Versions PyPI
      doesn't have at all can be neither, and are only reported.

Compiled wheels are never imported from HA's index: its aarch64 ones don't run on armv7 and its
armv7 ones are years old.
"""

import logging
import os
import re
import shutil
import sys
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from email.parser import HeaderParser
from pathlib import Path

import httpx
from beartype import beartype
from packaging.requirements import Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.tags import Tag, compatible_tags, cpython_tags
from packaging.utils import NormalizedName, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.net import robust_response

logger = logging.getLogger(__name__)

INDEX = "https://wheels.home-assistant.io/musllinux/"
WORKERS = 16


@beartype
def parse_constraints(text: str) -> dict[NormalizedName, SpecifierSet]:
    """Combined version specifiers per project of a constraints file."""
    result: dict[NormalizedName, SpecifierSet] = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        req = Requirement(line)
        assert req.marker is None and not req.url and not req.extras, f"unsupported constraint {line!r}"
        name = canonicalize_name(req.name)
        result[name] = result.get(name, SpecifierSet()) & req.specifier
    return result


@beartype
def allowed(constraints: dict[NormalizedName, SpecifierSet], project: NormalizedName, version: Version) -> bool:
    return constraints.get(project, SpecifierSet()).contains(version, prereleases=True)


@beartype
def listing_wheels(listing: str) -> list[str]:
    return sorted(set(re.findall(r'href="(?:[^"]*/)?([^"/]+\.whl)"', listing)))


@beartype
def platform_tags(python: Version, arch: str) -> set[Tag]:
    """Tags the musl CPython of that version accepts on arch (aarch64, armv7l)."""
    major_minor, cp = (python.major, python.minor), f"cp{python.major}{python.minor}"
    platforms = [f"musllinux_1_{m}_{arch}" for m in (2, 1, 0)] + [f"linux_{arch}"]
    return set(cpython_tags(major_minor, abis=[cp, "abi3", "none"], platforms=platforms)) | set(compatible_tags(major_minor, cp, platforms))


@beartype
def compiled(tags: frozenset[Tag], supported: set[Tag]) -> bool:
    """Installable with supported, as a compiled (platform-specific) wheel."""
    return any(t.platform != "any" for t in tags & supported)


@beartype
def candidates(listing: str, python: Version, constraints: dict[NormalizedName, SpecifierSet]) -> list[str]:
    """Pure-Python wheel files of the index page that python's tags accept and the constraints allow."""
    supported = set(compatible_tags((python.major, python.minor), f"cp{python.major}{python.minor}", []))
    result = []
    for name in listing_wheels(listing):
        project, version, _, tags = parse_wheel_filename(name)
        if tags & supported and allowed(constraints, project, version):
            result.append(name)
    return result


@beartype
def compiled_targets(listing: str, python: Version, constraints: dict[NormalizedName, SpecifierSet]) -> dict[NormalizedName, Version]:
    """V(P): per project, the newest version with a compiled wheel the arm64 image can install."""
    arm64 = platform_tags(python, "aarch64")
    result: dict[NormalizedName, Version] = {}
    for name in listing_wheels(listing):
        project, version, _, tags = parse_wheel_filename(name)
        if compiled(tags, arm64) and allowed(constraints, project, version):
            result[project] = max(result.get(project, version), version)
    return result


@beartype
def unmet(targets: dict[NormalizedName, Version], wheels: list[str], python: Version, pure_only: set[NormalizedName]) -> dict[NormalizedName, Version]:
    """Targets without a compiled wheel of exactly that version that armv7 can install (any
    installable wheel for pure_only projects)."""
    armv7 = platform_tags(python, "armv7l")
    have = set()
    for name in wheels:
        project, version, _, tags = parse_wheel_filename(name)
        if compiled(tags, armv7) or (project in pure_only and tags & armv7):
            have.add((project, version))
    return {p: v for p, v in targets.items() if (p, v) not in have}


@beartype
def requires_python(wheel: Path) -> str:
    with zipfile.ZipFile(wheel) as z:
        (metadata,) = [n for n in z.namelist() if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)]
        return HeaderParser().parsestr(z.read(metadata).decode())["Requires-Python"] or ""


@beartype
def accepts(spec: str, python: Version) -> bool:
    if not spec:
        return True
    try:
        return SpecifierSet(spec).contains(python, prereleases=True)
    except InvalidSpecifier:
        return False


@beartype
def cmd_pure(constraints: Path, wheels: Path, cache: Path, python: Version, staging: Path | None = None) -> None:
    assert wheels.is_dir(), wheels
    cache.mkdir(parents=True, exist_ok=True)
    have = {p.name for p in wheels.glob("*.whl")}

    with httpx.Client(timeout=300, follow_redirects=True) as client:
        names = candidates(robust_response(client.get, INDEX).text, python, parse_constraints(constraints.read_text()))
        todo = [n for n in names if n not in have]
        fetch = [n for n in todo if not (cache / n).exists()]
        logger.info("%d installable pure-Python wheels in HA's index, %d not in ours, downloading %d", len(names), len(todo), len(fetch))

        def download(name: str) -> None:
            fd, tmp = tempfile.mkstemp(dir=cache, prefix=f".{name}.", suffix=".part")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(robust_response(client.get, INDEX + name).content)
                os.replace(tmp, cache / name)
            except BaseException as exc:
                url = INDEX + name
                if isinstance(exc, httpx.HTTPError):
                    try:
                        request_url = exc.request.url
                    except (AttributeError, RuntimeError):
                        pass
                    else:
                        url = str(request_url)
                logger.warning("download failed %s: %s %s: %s", name, url, type(exc).__name__, exc)
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

        with ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(download, fetch))

    if staging is not None:
        base_root = staging
    else:
        base_root = cache / ".ha-index-import"
    base_root.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="ha-index-", dir=base_root))
    try:
        if os.stat(workdir).st_dev != os.stat(wheels).st_dev:
            raise OSError(f"staging {workdir} and wheels {wheels} are on different filesystems; stage on the same filesystem for an atomic import")
        imported = 0
        for name in todo:
            if accepts(requires_python(cache / name), python):
                fd, tmp = tempfile.mkstemp(dir=workdir, prefix=f".{name}.", suffix=".part")
                os.close(fd)
                try:
                    shutil.copy2(cache / name, tmp)
                    os.replace(tmp, wheels / name)
                    logger.info("merged %s", name)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                imported += 1
        logger.info("imported %d, left out %d for Requires-Python", imported, len(todo) - imported)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@beartype
def pypi_files(client: httpx.Client, project: NormalizedName, version: Version) -> list[dict] | None:
    """Files of that release on PyPI, None if PyPI doesn't have it."""
    try:
        response = robust_response(client.get, f"https://pypi.org/pypi/{project}/json")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise
    for release, files in response.json()["releases"].items():
        try:
            if Version(release) == version and files:
                return files
        except InvalidVersion:
            continue
    return None


@beartype
def cmd_compiled(constraints: Path, unbuildable: Path, pure_only_file: Path, wheels: Path, python: Version, out: Path) -> None:
    rules = parse_constraints(constraints.read_text())
    for project, spec in parse_constraints(unbuildable.read_text()).items():
        rules[project] = rules.get(project, SpecifierSet()) & spec
    out.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=300, follow_redirects=True) as client:
        targets = compiled_targets(robust_response(client.get, INDEX).text, python, rules)
        pure_only = set(parse_constraints(pure_only_file.read_text()))
        missing = unmet(targets, [p.name for p in wheels.glob("*.whl")], python, pure_only)
        armv7 = platform_tags(python, "armv7l")
        with ThreadPoolExecutor(WORKERS) as pool:
            files = dict(zip(missing, pool.map(lambda p: pypi_files(client, p, missing[p]), missing), strict=True))
    not_on_pypi = sorted(p for p, fs in files.items() if fs is None)
    todo = {p: v for p, v in missing.items() if files[p] is not None}
    skip = sorted(p for p in todo if not any(f["packagetype"] == "bdist_wheel" and compiled(parse_wheel_filename(f["filename"])[3], armv7) for f in files[p]))
    (out / "targets.txt").write_text("".join(f"{p}=={v}\n" for p, v in sorted(targets.items())))
    (out / "resolved.txt").write_text("".join(f"{p}=={v}  # via -r ha-index\n" for p, v in sorted(todo.items())))
    (out / "skip.txt").write_text("".join(f"{p}\n" for p in skip))
    logger.info("%d projects with compiled arm64 wheels in HA's index: %d in the target state, %d not (%d to build from source, "
                "not on PyPI so neither: %s): %s", len(targets), len(targets) - len(missing), len(missing), len(skip),
                " ".join(f"{p}=={missing[p]}" for p in not_on_pypi) or "none", " ".join(f"{p}=={v}" for p, v in sorted(missing.items())))


@beartype
def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    args = sys.argv[1:]
    if args[:1] == ["pure"] and len(args) in (5, 6):
        cmd_pure(Path(args[1]), Path(args[2]), Path(args[3]), Version(args[4]), Path(args[5]) if len(args) == 6 else None)
    elif args[:1] == ["compiled"] and len(args) == 7:
        cmd_compiled(Path(args[1]), Path(args[2]), Path(args[3]), Path(args[4]), Version(args[5]), Path(args[6]))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
