#!/usr/bin/env python3
"""Requirements of the most downloaded HACS integrations, for prebuilding their wheels.

Usage:
  hacs.py requirements HA_VERSION TOP_N OUT_DIR
      Writes OUT_DIR/<owner>__<repo>.txt with the manifest requirements of the latest release of each
      of the TOP_N integrations by downloads, skipping releases that need a newer HA_VERSION, plus
      home-assistant/wheels-custom-integrations' requirements.txt (libraries HA builds wheels for
      on custom integrations' request) as one more entry, and
      OUT_DIR/../integrations.tsv: repo, release, downloads, and what was left out (tab-separated).
  hacs.py failed PLAN_DIR WHEELS_DIR
      Prints the planned pins (PLAN_DIR/*-layer*.txt, *-runtime.txt) that have no wheel in
      WHEELS_DIR, i.e. failed to build.
  hacs.py merge OUT_FILE RESOLVED...
      Merges `uv pip compile --annotation-style line` outputs into one, keeping every version a
      package was resolved to (integrations may need different ones).
"""

import json
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import httpx
from beartype import beartype
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.net import robust_response

logger = logging.getLogger(__name__)

DATA_URL = "https://data-v2.hacs.xyz/integration/data.json"
RAW_URL = "https://raw.githubusercontent.com/{repo}/{ref}/{path}"
HA_CUSTOM_WHEELS = "home-assistant/wheels-custom-integrations"
RESOLVED_LINE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>\S+)\s+# via (?P<via>.+)$")


@beartype
def fetch_json(client: httpx.Client, url: str) -> dict | None:
    try:
        response = robust_response(client.get, url)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise
    return json.loads(response.content)


@dataclass(frozen=True)
class Integration:
    repo: str
    release: str
    downloads: int
    requirements: list[str]
    left_out: str  # why the integration or some of its requirements are left out, "" if nothing


@beartype
def requirements(client: httpx.Client, entry: dict, ha_version: Version) -> Integration:
    """Manifest requirements of the latest release, unless it needs a newer HA or has no manifest."""
    repo, domain, ref = entry["full_name"], entry["domain"], entry.get("last_version") or "HEAD"

    def found(reqs: list[str], left_out: str) -> Integration:
        if left_out:
            logger.warning("%s %s: %s", repo, ref, left_out)
        return Integration(repo, ref, entry.get("downloads") or 0, reqs, left_out)

    hacs_url = RAW_URL.format(repo=repo, ref=ref, path="hacs.json")
    try:
        hacs = fetch_json(client, hacs_url) or {}
    except json.JSONDecodeError as exc:
        return found([], f"invalid JSON at {hacs_url}: {exc}")
    try:
        minimum = Version(str(hacs.get("homeassistant", "0")))
    except InvalidVersion:
        minimum = Version("0")
    if minimum > ha_version:
        return found([], f"needs Home Assistant {minimum}")
    path = "manifest.json" if hacs.get("content_in_root") else f"custom_components/{domain}/manifest.json"
    manifest_url = RAW_URL.format(repo=repo, ref=ref, path=path)
    try:
        manifest = fetch_json(client, manifest_url)
    except json.JSONDecodeError as exc:
        return found([], f"invalid JSON at {manifest_url}: {exc}")
    if manifest is None:
        return found([], f"no {path}")
    result, dropped = [], []
    for line in manifest.get("requirements", []):
        try:
            req = Requirement(line)
        except InvalidRequirement:
            dropped.append(f"invalid requirement {line!r}")
            continue
        if req.url:
            dropped.append(f"URL requirement {line!r} not checked")
            continue
        result.append(line)
    return found(result, "; ".join(dropped))


@beartype
def cmd_requirements(ha_version: str, top_n: int, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    assert not list(out.iterdir()), f"{out} must be empty"
    with httpx.Client(timeout=120, follow_redirects=True) as client, ThreadPoolExecutor(16) as pool:
        data = fetch_json(client, DATA_URL)
        assert data, f"no data at {DATA_URL}"
        top = sorted(data.values(), key=lambda e: -(e.get("downloads") or 0))[:top_n]
        found = list(pool.map(lambda e: requirements(client, e, Version(ha_version)), top))
        custom = robust_response(client.get, RAW_URL.format(repo=HA_CUSTOM_WHEELS, ref="HEAD", path="requirements.txt")).text
        found.append(Integration(HA_CUSTOM_WHEELS, "HEAD", 0, [r.strip() for r in custom.splitlines() if r.strip() and not r.startswith("#")], ""))
    for i in found:
        if i.requirements:
            # per repository: some integrations share a domain
            (out / f"{i.repo.replace('/', '__')}.txt").write_text("".join(f"{r}\n" for r in i.requirements))
        logger.info("%-8s %s %s: %s", i.downloads, i.repo, i.release, i.requirements)
    (out.parent / "integrations.tsv").write_text("".join(f"{i.repo}\t{i.release}\t{i.downloads}\t{i.left_out}\n" for i in found))


@beartype
def cmd_merge(out: Path, resolved: list[Path]) -> None:
    pins: dict[tuple[str, Version], str] = {}
    via: dict[str, set[str]] = {}
    for path in resolved:
        for line in path.read_text().splitlines():
            if not line or line.startswith("#"):
                continue
            m = RESOLVED_LINE.match(line)
            assert m, f"unexpected line in {path}: {line!r}"
            name = canonicalize_name(m["name"])
            pins[(name, Version(m["version"]))] = m["version"]
            via.setdefault(name, set()).update(v.strip() for v in m["via"].split(",") if not v.strip().startswith("-"))
    out.write_text("".join(f"{n}=={pins[(n, v)]}  # via {', '.join(sorted(via[n])) or '-r hacs'}\n" for n, v in sorted(pins)))
    multi = sorted({n for n, _ in pins if sum(1 for m, _ in pins if m == n) > 1})
    logger.info("%s: %d pins of %d packages from %d integrations; several versions: %s", out, len(pins), len(via), len(resolved), multi)


@beartype
def cmd_failed(plan: Path, wheels: Path) -> None:
    built = {parse_wheel_filename(w.name)[:2] for w in wheels.glob("*.whl")}
    for path in sorted([*plan.glob("*-layer*.txt"), *plan.glob("*-runtime.txt")]):
        for line in path.read_text().splitlines():
            name, version = line.split("==")
            if (canonicalize_name(name), Version(version)) not in built:
                print(line)


@beartype
def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if sys.argv[1:2] == ["requirements"] and len(sys.argv) == 5:
        cmd_requirements(sys.argv[2], int(sys.argv[3]), Path(sys.argv[4]))
    elif sys.argv[1:2] == ["failed"] and len(sys.argv) == 4:
        cmd_failed(Path(sys.argv[2]), Path(sys.argv[3]))
    elif sys.argv[1:2] == ["merge"] and len(sys.argv) >= 4:
        cmd_merge(Path(sys.argv[2]), [Path(p) for p in sys.argv[3:]])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
