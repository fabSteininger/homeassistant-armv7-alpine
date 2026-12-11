#!/usr/bin/env python3
"""Seed a local wheels directory from the public armv7 wheel index over plain HTTP.

Usage: seed_index.py PINS... [--index-url URL] [--wheels-dir DIR] [--python 3.14] [--report FILE]

PINS are requirements-style files (a freeze/official-<ver>.txt, requirements.txt,
requirements_all.txt, a wheels-builder requirements file, ...); every `name==version`
pin in them is wanted. The flat listing at --index-url (default upstream's public
index, https://ha-armv7-wheels.scopeful.io/musllinux/) is fetched once and only the
wheels matching those pins are downloaded (musllinux armv7l for --python preferred,
pure none-any second) into DIR/<file> -- the full cumulative index is ~19k wheels and
several GB, a delta build needs only this release's pins.

Source preference: official sources first. With --prefer-pypi, pins PyPI itself can
serve for this Python/platform (pure none-any, or a musllinux armv7 wheel PyPI ships)
are NOT seeded -- plan/core_download fetches them from PyPI in the delta stages. The
public index is then used only where it is the sole prebuilt source: compiled wheels
PyPI has no armv7 musl build of (HA's own musl index likewise carries no cp314 armv7
wheels). Pins with no wheel in either place are reported (and written to --report if
given) but are not an error: they are compiled in stage wheels_chunks. Download
failures are fatal. No R2 credentials are needed, unlike tools/r2sync.py seed.
"""

import argparse
import logging
import os
import re
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin

import httpx
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

logger = logging.getLogger(__name__)

DEFAULT_INDEX = "https://ha-armv7-wheels.scopeful.io/musllinux/"
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#,]+)")
WORKERS = 16


def read_pins(paths: list[Path]) -> dict[tuple[str, Version], str]:
    """(normalized name, version) -> original pin text, from every `name==version` line."""
    pins: dict[tuple[str, Version], str] = {}
    for path in paths:
        for line in path.read_text().splitlines():
            m = PIN.match(line.strip())
            if m:
                try:
                    pins[(canonicalize_name(m.group(1)), Version(m.group(2)))] = f"{m.group(1)}=={m.group(2)}"
                except Exception:  # legacy non-PEP 440 version: pip cannot use it either
                    logger.warning("skipping unparseable pin %s in %s", line.strip(), path)
    return pins


def acceptable(filename: str, cp_tag: str) -> int:
    """Preference score for a wheel file of the right name+version, -1 if unusable for
    this Python/platform. Musl armv7l beats pure; abi3 wheels serve every newer CPython."""
    if f"-{cp_tag}-" in filename or "abi3" in filename or filename.endswith("-none-any.whl"):
        pass
    elif "-py3-none-any.whl" in filename or "-py2.py3-none-any.whl" in filename:
        pass
    else:
        return -1
    for score, plat in ((3, "musllinux_1_2_armv7l"), (2, "musllinux_1_1_armv7l"), (1, "musllinux_1_0_armv7l")):
        if plat in filename:
            return score
    return 0 if filename.endswith("-none-any.whl") else -1


def listing(index_url: str, pins: dict[tuple[str, Version], str], cp_tag: str) -> dict[tuple[str, Version], str]:
    """(name, version) -> best wheel filename in the flat index listing, for wanted pins only."""
    logger.info("+ fetch %s", index_url)
    text = httpx.get(index_url, timeout=180, follow_redirects=True).raise_for_status().text
    best: dict[tuple[str, Version], tuple[int, str]] = {}
    wanted = set(pins)
    for filename in re.findall(r'href="([^"]+\.whl)"', text):
        try:
            name, version, _, _ = parse_wheel_filename(filename)
        except Exception:
            continue
        key = (name, version)
        if key not in wanted:
            continue
        score = acceptable(filename, cp_tag)
        if score >= 0 and (key not in best or score > best[key][0]):
            best[key] = (score, filename)
    return {k: v[1] for k, v in best.items()}


def download_one(job: tuple[str, Path]) -> str:
    url, dest = job
    last: Exception | None = None
    for attempt in range(5):
        try:
            data = httpx.get(url, timeout=600, follow_redirects=True).raise_for_status().content
            fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".part")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.replace(tmp, dest)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return dest.name
        except Exception as exc:  # noqa: BLE001 - retried below, raised after the last attempt
            last = exc
            logger.warning("download failed (%s), retry %d: %s", url, attempt + 1, exc)
            time.sleep(2 ** attempt)
    raise RuntimeError(f"downloading {url} failed after 5 attempts") from last


def pypi_serves(key: tuple[str, Version], cp_tag: str) -> bool:
    """True if PyPI has a usable wheel (pure, or musllinux armv7 for this CPython) of
    this exact pin. Any lookup failure counts as not served (seed falls back to the
    public index, then to compiling)."""
    name, version = key
    try:
        files = httpx.get(f"https://pypi.org/pypi/{name}/{version}/json", timeout=60).raise_for_status().json()["urls"]
    except Exception:  # noqa: BLE001 - fallback is seeding/compiling, logged by caller counts
        return False
    return any(f["packagetype"] == "bdist_wheel" and acceptable(f["filename"], cp_tag) >= 0 for f in files)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pins", nargs="+", type=Path, help="requirements-style files with name==version pins")
    parser.add_argument("--index-url", default=DEFAULT_INDEX)
    parser.add_argument("--wheels-dir", type=Path, default=Path("wheels/musllinux"))
    parser.add_argument("--python", default="3.14", help="target CPython major.minor (default 3.14)")
    parser.add_argument("--report", type=Path, help="write pins missing from the public index here")
    parser.add_argument("--prefer-pypi", action="store_true",
                        help="skip seeding pins PyPI can serve (fetched later from PyPI); seed only what PyPI cannot")
    args = parser.parse_args()

    cp_tag = "cp" + args.python.replace(".", "")
    pins = read_pins(args.pins)
    logger.info("%d distinct pins from %d files", len(pins), len(args.pins))
    found = listing(args.index_url, pins, cp_tag)
    served_by_pypi: set[tuple[str, Version]] = set()
    if args.prefer_pypi:
        with ThreadPoolExecutor(WORKERS) as pool:
            served_by_pypi = {k for k, ok in zip(pins, pool.map(lambda k: pypi_serves(k, cp_tag), pins), strict=True) if ok}
        found = {k: v for k, v in found.items() if k not in served_by_pypi}
        logger.info("%d pins served by PyPI (not seeded; fetched in core_download)", len(served_by_pypi))
    missing = sorted(text for key, text in pins.items() if key not in found and key not in served_by_pypi)
    args.wheels_dir.mkdir(parents=True, exist_ok=True)
    todo = [(urljoin(args.index_url, fn), args.wheels_dir / fn) for fn in sorted(set(found.values()))
            if not (args.wheels_dir / fn).is_file()]
    logger.info("%d pins to seed from the public index (%d files, %d to download), %d neither on PyPI nor in the public index",
                len(found), len(set(found.values())), len(todo), len(missing))
    if todo:
        with ThreadPoolExecutor(WORKERS) as pool:
            for name in pool.map(download_one, todo):
                logger.info("seeded %s", name)
    if missing:
        logger.warning("not in the public index (build or download from PyPI in the delta stages):\n%s",
                       "\n".join(missing))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text("".join(f"{m}\n" for m in missing))
        logger.info("missing pins written to %s", args.report)


if __name__ == "__main__":
    main()
