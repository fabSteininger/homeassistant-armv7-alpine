#!/usr/bin/env -S uv run python3
"""Build Home Assistant Core for armv7 (alpine/musl) with the official Dockerfiles and the
official wheels builder, under QEMU user emulation. Wheels are pinned to the official arm64
image's pip freeze and prebuilt in chunks before the official steps.

Usage: [HA_VERSION=...] ./build.py [--wheels DIR] [--python-optimize] [--bucket public|staging]
                                   [stage...]
Default stage: all, everything for that HA release except push and publish: the image chain
(STAGES), the image checks (verify, boottest), the runtime index extras (ha_index, hacs,
ha_compiled) and hacs_check against the local index. Every stage works from the state of the wheels
directory, so a rerun continues where the last one stopped; a new directory starts fresh, for
the images too: they are named after it (local/<dir>/...), and its base image is built by a
BuildKit builder of its own (ha-armv7-bk-<dir>), so a new directory starts fresh. Tagged images
already present locally are skipped; REBUILD_IMAGES=1 rebuilds them using Docker's cache.
In all mode, preparation whose target image already exists locally is skipped (each target
decided once at the start); request stages explicitly to run them regardless.
  --wheels DIR         wheels directory (default: wheels); its pip caches are separate
  --python-optimize    upstream's PGO + LTO CPython build (hours under QEMU)
  --bucket             R2 bucket of publish and seed (default: public); staging carries build
                       state between machines: publish there, seed from there elsewhere
To start or continue on another machine: ./build.py --bucket staging seed all (or public); to
build more wheels there without rebuilding the images: ./build.py --bucket public seed pull, then
the wheel stages (hacs, ha_compiled, hacs_check), then publish.
Runs in the project venv (uv run, from within the repo), as do the tools/ scripts it calls.

Environment: HA_VERSION (default DEFAULT_HA_VERSION), HACS_TOP (hacs_requirements),
HACS_CHECK_INDEX=local (hacs_check), R2_REPLACE=1 (publish), REGISTRY (push),
REBUILD_IMAGES=1 (rebuild tagged images instead of skipping them).
"""

import argparse
import hashlib
import io
import logging
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import tomllib
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from functools import cache
from pathlib import Path

import httpx
import yaml
from beartype import beartype

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tools.net import robust_response

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(message)s"


class TimestampFormatter(logging.Formatter):
    """Local time with milliseconds and timezone; continuation lines share the prefix."""

    def formatTime(self, record, datefmt=None):  # noqa: N802
        dt = datetime.fromtimestamp(record.created).astimezone()
        return dt.isoformat(sep=" ", timespec="milliseconds")

    def format(self, record):
        s = super().format(record)
        if "\n" in s:
            prefix = self.formatTime(record) + " "
            parts = s.split("\n")
            s = parts[0] + "".join("\n" + prefix + line for line in parts[1:])
        return s


def make_log_formatter() -> TimestampFormatter:
    return TimestampFormatter(LOG_FORMAT)


def atomic_write_text(path: Path, text: str) -> None:
    """Write a file atomically via a unique temp file; a failed write leaves no temp file."""
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        tmp.write_text(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@beartype
def wheels_snapshot() -> set[str]:
    """Names of wheels currently in the index."""
    musllinux = OPT.wheels / "musllinux"
    if not musllinux.is_dir():
        return set()
    return {p.name for p in musllinux.glob("*.whl")}


@beartype
def log_added_wheels(before: set[str], after: set[str]) -> list[str]:
    """Log one line per wheel in after but not before; return the added names."""
    added = sorted(after - before)
    for name in added:
        logger.info("merged %s", name)
    return added


@beartype
def log_new_wheels(before: set[str]) -> list[str]:
    """Snapshot the index now and log every wheel added since before; return added names."""
    return log_added_wheels(before, wheels_snapshot())


@beartype
def merge_staged_wheel(staged: Path) -> Path:
    """Atomically move one staged wheel into the index with one log line; return its destination."""
    dest = OPT.wheels / "musllinux" / staged.name
    os.replace(staged, dest)
    logger.info("merged %s", dest.name)
    return dest


ROOT = Path(__file__).resolve().parent
DEFAULT_HA_VERSION = "2026.12.2"

# Registry upstream's release images are published to (stage_pull_base: the base-python and
# homeassistant-base images a delta build reuses instead of rebuilding them under QEMU).
UPSTREAM_REGISTRY = "ghcr.io/valievkarim/homeassistant-armv7-alpine"

ARCH = "armv7"
PLATFORM = "linux/arm/v7"
INDEX_PORT_BASE = 8765


@beartype
def index_port() -> int:
    """This run's index port: stable per wheels directory, so parallel runs don't collide."""
    if OPT.name == "wheels":
        return INDEX_PORT_BASE
    return INDEX_PORT_BASE + (int(hashlib.sha1(OPT.name.encode()).hexdigest()[:4], 16) % 500)


@beartype
def index_name() -> str:
    return f"ha-armv7-index-{OPT.name}"


@beartype
def index_base() -> str:
    return f"http://127.0.0.1:{index_port()}"

# Public index of all wheels in wheels/ (./build.py publish), baked into the core image ahead
# of HA's index (which has no cp314 armv7 wheels) for runtime installs of custom integrations.
# All of them, not only those built here: HA installs with `uv pip install --upgrade`, which
# would otherwise move dependencies to the newest PyPI release even without an armv7 wheel;
# with unsafe-first-match the image's own versions are tried first.
# Served from R2: GitHub Pages intermittently answers 503 instead of 404 for packages it
# doesn't have, which uv treats as a failed index.
WHEELS_INDEX = "https://ha-armv7-wheels.scopeful.io/musllinux-index/"
HA_WHEELS_INDEX = "https://wheels.home-assistant.io/musllinux-index/"

# Requirements that can't be built for armv7, commented out of requirements_all.txt (used by
# both the wheels build and the Dockerfile), like gen_requirements_all's per-arch wheels excludes
EXCLUDE = []

# patchelf (used by auditwheel): upstream's static build mounted over Alpine 3.24's 0.18.0, which
# breaks armv7 libraries (64 KiB p_align): it aligns the address of the segment it adds for
# rewritten sections to 64 KiB but its file offset to 4 KiB only, and the bundled libraries
# SIGBUS on load. Fixed in 0.19.0 (NixOS/patchelf#566).
PATCHELF_VERSION = "0.19.3"
PATCHELF_SHA256 = "9fd8cfe5eea206219cbc4a13bb3b1e051641976e2069a1146d3d015da0cdd01b"
PATCHELF = ROOT / "cache" / f"patchelf-{PATCHELF_VERSION}"

# Concurrent builders for the remaining packages, one build job each: under QEMU most packages
# spend their time in single-threaded steps, so one builder at -jN leaves most CPUs idle.
# HA_PARALLEL overrides the count (CI sets it to the runner's core count; oversubscribing
# emulated containers beyond the host cores thrashes).
PARALLEL = int(os.environ.get("HA_PARALLEL", "8"))
# Built alone with all CPUs before the parallel builders (hours at one job). awscrt (aws-c-*
# C libraries) and meteorjson (Rust) joined grpcio here: in parallel chunk jobs they were
# serialized to -j1 by SINGLE_JOB_ENV and awscrt alone took >20 min to reach ~60% under QEMU.
HEAVY = ["grpcio", "awscrt", "meteorjson"]
SINGLE_JOB_ENV = ["BUILDER_JOBS=1", "CARGO_BUILD_JOBS=1", "CMAKE_BUILD_PARALLEL_LEVEL=1", "GRPC_PYTHON_BUILD_EXT_COMPILER_JOBS=1"]


def parallel_env() -> list[str]:
    """Job counts for one build container: the host core count when HA_PARALLEL pins total
    parallelism (CI sets it to nproc), else empty (builder defaults)."""
    if "HA_PARALLEL" not in os.environ:
        return []
    return [f"BUILDER_JOBS={PARALLEL}", f"CARGO_BUILD_JOBS={PARALLEL}",
            f"CMAKE_BUILD_PARALLEL_LEVEL={PARALLEL}", f"GRPC_PYTHON_BUILD_EXT_COMPILER_JOBS={PARALLEL}"]

FREEZE_PIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==")

# Compiled packages whose import the verify stage checks in the core image
VERIFY_IMPORTS = ["av", "numpy", "scipy", "PIL.Image", "cryptography", "grpc", "pandas", "aiohttp", "orjson", "pydantic"]
# Boot test: published port, and how long HA may take to answer under QEMU
BOOT_TIMEOUT = 1800
# Errors expected in the boot log under qemu-user (no IPV6_MULTICAST_IF etc.), not image bugs
BOOT_QEMU_ERRORS = ["Errno 92", "zeroconf", "ssdp", "cloud", "default_config", "analytics", "homeassistant_alerts"]


@dataclass(frozen=True)
class Options:
    """Command line options of this run."""

    wheels: Path
    python_optimize: bool
    bucket: str

    @property
    def name(self) -> str:
        """The build's name: its wheels directory's, for local image names and its base builder."""
        return self.wheels.name


OPT = Options(wheels=ROOT / "wheels", python_optimize=False, bucket="public")


@dataclass(frozen=True)
class Versions:
    """HA_VERSION and the rest of the chain as used by its own CI: core builder.yml
    (homeassistant-base), wheels.yml (wheels builder, apk / skip-binary lists), docker
    Dockerfile (base-python)."""

    ha: str
    docker: str
    wheels: str
    python: str
    alpine: str
    docker_base: str
    python_full: str
    apk_core: str
    apk_integrations: str
    skip_core: str
    skip_integrations: str

    @property
    def cpython_abi(self) -> str:
        return "cp" + self.python.replace(".", "")

    @property
    def src_core(self) -> Path:
        return ROOT / "src" / f"core-{self.ha}"

    @property
    def src_docker(self) -> Path:
        return ROOT / "src" / f"docker-{self.docker}"

    @property
    def src_docker_base(self) -> Path:
        return ROOT / "src" / f"docker-base-{self.docker_base}"

    @property
    def src_wheels(self) -> Path:
        return ROOT / "src" / f"wheels-{self.wheels}"

    @property
    def img_base(self) -> str:
        # with the docker-base version, as upstream's second tag: releases of one build share Alpine
        return f"local/{OPT.name}/{ARCH}-base:{self.alpine}-{self.docker_base}"

    @property
    def noopt(self) -> str:
        """Tag suffix of the images on top of an unoptimized Python (all but base), here and in
        the registry: the clean tags are the --python-optimize builds'."""
        return "" if OPT.python_optimize else "-noopt"

    @property
    def img_python(self) -> str:
        return f"local/{OPT.name}/{ARCH}-base-python:{self.python}-alpine{self.alpine}-{self.docker_base}{self.noopt}"

    @property
    def img_wheels(self) -> str:
        return f"local/{OPT.name}/wheels/{ARCH}/musllinux_1_2/{self.cpython_abi}:{self.wheels}{self.noopt}"

    @property
    def img_wheels_apk(self) -> str:
        return f"local/{OPT.name}/wheels/{ARCH}/musllinux_1_2/{self.cpython_abi}:{self.wheels}-apk{self.noopt}"

    @property
    def img_ha_base(self) -> str:
        return f"local/{OPT.name}/{ARCH}-homeassistant-base:{self.docker}{self.noopt}"

    @property
    def img_ha(self) -> str:
        return f"local/{OPT.name}/{ARCH}-homeassistant:{self.ha}{self.noopt}"

    @property
    def images(self) -> list[str]:
        """The images push and pull carry: the chain and both wheels builders."""
        return [self.img_base, self.img_python, self.img_wheels, self.img_wheels_apk, self.img_ha_base, self.img_ha]

    @property
    def img_official(self) -> str:
        return f"ghcr.io/home-assistant/home-assistant:{self.ha}"

    @property
    def freeze(self) -> Path:
        return ROOT / "freeze" / f"official-{self.ha}.txt"

    @property
    def tmp(self) -> Path:
        return ROOT / "tmp" / self.ha

    @property
    def logs(self) -> Path:
        return ROOT / "logs" / self.ha


@beartype
def run_timed(stage: str, v: Versions, fn: Callable[[Versions], None]) -> None:
    """Log stage start and monotonic elapsed time; duration logs even when fn fails."""
    start = time.monotonic()
    logger.info("=== stage %s", stage)
    try:
        fn(v)
    except BaseException:
        logger.info("=== stage %s failed after %.1f s", stage, time.monotonic() - start)
        raise
    else:
        logger.info("=== stage %s done in %.1f s", stage, time.monotonic() - start)


@beartype
def report_failure(cmd: list[str], returncode: int, stdout_text: str, stderr_text: str) -> None:
    """Log a failed command's command, exit code, and full streams; the caller re-raises."""
    logger.info("command failed: %s (exit %d)", shlex.join(cmd), returncode)
    logger.info("--- stdout ---\n%s", stdout_text if stdout_text else "(empty)")
    logger.info("--- stderr ---\n%s", stderr_text if stderr_text else "(empty)")


@beartype
def run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, stdin: str | None = None) -> None:
    """Run a command, logging it and its output; fails on a non-zero exit.

    Stdout/stderr drain concurrently with live logging; failures report full
    streams on the raised error."""
    logger.info("+ %s", shlex.join(cmd))
    proc = subprocess.Popen(cmd, cwd=cwd, env=None if env is None else {**os.environ, **env}, text=True, bufsize=1,
                            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None
    assert proc.stderr is not None
    out_lines: list[str] = []
    err_lines: list[str] = []

    def drain(stream: io.TextIOWrapper, lines: list[str]) -> None:
        for line in stream:
            lines.append(line)
            logger.info("%s", line.rstrip("\n"))

    out_thread = threading.Thread(target=drain, args=(proc.stdout, out_lines), daemon=True)
    err_thread = threading.Thread(target=drain, args=(proc.stderr, err_lines), daemon=True)
    out_thread.start()
    err_thread.start()
    if stdin is not None:
        assert proc.stdin is not None
        proc.stdin.write(stdin)
        proc.stdin.close()
    out_thread.join()
    err_thread.join()
    returncode = proc.wait()
    if returncode != 0:
        out_text, err_text = "".join(out_lines), "".join(err_lines)
        report_failure(cmd, returncode, out_text, err_text)
        raise subprocess.CalledProcessError(returncode, cmd, output=out_text, stderr=err_text)


def run_parallel(argv: list[str], joblog: Path | None) -> None:
    """Run GNU parallel with its joblog lines streamed into our log.

    With a joblog path (only where the file is actually parsed, and job stdout is
    redirected to files so the stream stays pure): the joblog goes to /dev/stdout
    through tee, so its lines stream live into the logger via run()'s stdout drain,
    while bash waits for tee and pipefail keeps failures failing.
    With joblog None (job stdout flows to our log, so tee would mix job output into
    the file): the joblog goes to /dev/stderr, which run() logs like stdout. No file,
    no pollution, no races.

    argv is the full parallel invocation (starting with "parallel"); --joblog is inserted
    right after it, which is always before any :::: / --pipe-part input source."""
    prog, rest = argv[0], argv[1:]
    assert prog == "parallel", prog
    if joblog is None:
        run([prog, "--joblog", "/dev/stderr", *rest])
        return
    # bash, not sh: the host sh may be dash (no pipefail), e.g. Ubuntu.
    run(["bash", "-c", f"set -o pipefail; {shlex.join([prog, '--joblog', '/dev/stdout', *rest])} | tee {shlex.quote(str(joblog))}"])


@beartype
def output(cmd: list[str], *, log_output: bool = True) -> str:
    """Run a command and return its stdout; fails on a non-zero exit.

    Success stdout logs unless disabled; failures always report full streams."""
    logger.info("+ %s", shlex.join(cmd))
    try:
        proc = subprocess.run(cmd, check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as exc:
        report_failure(cmd, exc.returncode, exc.stdout or "", exc.stderr or "")
        raise
    if log_output and proc.stdout:
        logger.info("%s", proc.stdout.rstrip("\n"))
    if proc.stderr:
        logger.info("%s", proc.stderr.rstrip("\n"))
    return proc.stdout


@beartype
def succeeds(cmd: list[str]) -> bool:
    """Exit status of a command used as a test (its output is discarded)."""
    logger.info("+ %s", shlex.join(cmd))
    return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


@beartype
def fresh_dir(path: Path) -> Path:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    path.mkdir(parents=True)
    return path


@beartype
def tool(script: str, *args: str, env: dict[str, str] | None = None) -> None:
    run([sys.executable, f"tools/{script}", *args], cwd=ROOT, env=env)


@beartype
def tool_output(script: str, *args: str) -> str:
    return output([sys.executable, f"tools/{script}", *args], log_output=False)


@beartype
def clone(repo: str, tag: str, name: str) -> Path:
    """src/<name>-<tag> checkouts are only modified by patches/<name>.patch (and core_src's
    EXCLUDE edit, redone after clone), so a checkout without the current patch is reset to
    upstream before applying it. A patches/<name>-<tag>.patch, when present, overrides the
    unversioned patch: some bases (e.g. wheels 2026.06.0 vs 2026.07.0) differ enough that one
    hunk cannot apply to both (git apply is position-strict)."""
    path = ROOT / "src" / f"{name}-{tag}"
    if not path.is_dir():
        run(["git", "-c", "advice.detachedHead=false", "clone", "-q", "--depth", "1", "-b", tag, f"https://github.com/{repo}", str(path)])
    tagged = ROOT / "patches" / f"{name}-{tag}.patch"
    patch = tagged if tagged.is_file() else ROOT / "patches" / f"{name}.patch"
    if patch.is_file() and not succeeds(["git", "-C", str(path), "apply", "--reverse", "--check", str(patch)]):
        run(["git", "-C", str(path), "checkout", "-q", "--", "."])
        run(["git", "-C", str(path), "apply", str(patch)])
    return path


@beartype
def single_match(pattern: str, text: str, what: str) -> re.Match[str]:
    match = re.search(pattern, text, re.MULTILINE)
    assert match, f"{what}: no match for {pattern!r}"
    return match


@beartype
def wheels_version(workflow: str) -> str:
    """Version of the home-assistant/wheels action: the `# <version>` comment of a pinned
    commit, else the ref itself."""
    line = single_match(r"^.*uses: home-assistant/wheels@.*$", workflow, "wheels.yml").group(0)
    comment = re.search(r"# (\S+)", line)
    return comment.group(1) if comment else line.rsplit("@", 1)[1].strip()


@beartype
def wheels_job_inputs(workflow: str, job: str) -> tuple[str, str]:
    """(apk, skip-binary) of a job's home-assistant/wheels step in wheels.yml."""
    steps = yaml.safe_load(workflow)["jobs"][job]["steps"]
    (step,) = [s for s in steps if s.get("uses", "").startswith("home-assistant/wheels@")]
    return step["with"]["apk"], step["with"]["skip-binary"]


@beartype
def versions(ha: str) -> Versions:
    core = clone("home-assistant/core", ha, "core")
    builder = (core / ".github/workflows/builder.yml").read_text()
    docker = single_match(r'^ *BASE_IMAGE_VERSION: "?([^"\n]+)"?$', builder, "builder.yml").group(1)
    workflow = (core / ".github/workflows/wheels.yml").read_text()
    apk_core, skip_core = wheels_job_inputs(workflow, "core")
    apk_integrations, skip_integrations = wheels_job_inputs(workflow, "integrations")
    dockerfile = (clone("home-assistant/docker", docker, "docker") / "Dockerfile").read_text()
    base = single_match(r"^ARG BUILD_FROM=.*base-python:([0-9.]+)-alpine([0-9.]+)-([0-9.]+)$", dockerfile, "docker Dockerfile")
    python, alpine, docker_base = base.groups()
    python_dockerfile = (clone("home-assistant/docker-base", docker_base, "docker-base") / "python" / python / "Dockerfile").read_text()
    python_full = single_match(r"^ARG PYTHON_VERSION=(.+)$", python_dockerfile, "python Dockerfile").group(1)
    # Eager like the other three chains: src/wheels-<ver>/ must exist after any run, not only
    # after a wheels stage (pin seeding and the like read its requirements files).
    clone("home-assistant/wheels", wheels_version(workflow), "wheels")
    return Versions(ha=ha, docker=docker, wheels=wheels_version(workflow), python=python, alpine=alpine, docker_base=docker_base,
                    python_full=python_full, apk_core=apk_core, apk_integrations=apk_integrations, skip_core=skip_core,
                    skip_integrations=skip_integrations)


@beartype
def build(v: Versions, ctx: Path, image: str, version: str, build_args: dict[str, str], *, builder: str | None = None) -> None:
    """Default builder (docker driver), so FROM can use the local images built by earlier stages."""
    if os.environ.get("REBUILD_IMAGES", "") != "1" and succeeds(["docker", "image", "inspect", image]):
        logger.info("image exists, skipping build: %s", image)
        return
    opts = ["--builder", builder] if builder else ["--network", "host"]
    args = [f"BUILD_ARCH={ARCH}", f"BUILD_VERSION={version}", *(f"{k}={val}" for k, val in build_args.items())]
    run(["docker", "buildx", "build", *opts, "--platform", PLATFORM, "--load",
         "--label", f"io.hass.arch={ARCH}", "--label", f"io.hass.version={version}",
         *(x for a in args for x in ("--build-arg", a)), "-t", image, str(ctx)])


@beartype
def project_name(wheel: str) -> str:
    """Index directory of a wheel file name, as wheels.home-assistant.io names them."""
    return wheel.split("-", 1)[0].lower().replace("_", "-").replace(".", "-")


@beartype
def index_pages(wheels: list[str]) -> dict[str, str]:
    """PEP 503 project page per index directory."""
    pages: dict[str, str] = {}
    for wheel in sorted(wheels):
        name = project_name(wheel)
        pages[name] = pages.get(name, "") + f'<a href="../../musllinux/{wheel}">{wheel}</a><br>\n'
    return pages


@beartype
def index_update() -> None:
    """Serve wheels/ like wheels.home-assistant.io: flat musllinux/ and PEP 503 musllinux-index/,
    written aside and swapped in, as other runs may be reading it (index server, publish)."""
    wheels, new, old = OPT.wheels, OPT.wheels / "musllinux-index.new", OPT.wheels / "musllinux-index.old"
    fresh_dir(new)
    for name, page in index_pages([p.name for p in (wheels / "musllinux").glob("*.whl")]).items():
        (new / name).mkdir()
        (new / name / "index.html").write_text(page)
    shutil.rmtree(old, ignore_errors=True)
    if (wheels / "musllinux-index").is_dir():
        (wheels / "musllinux-index").rename(old)
    new.rename(wheels / "musllinux-index")
    shutil.rmtree(old, ignore_errors=True)


@beartype
def index_links() -> str:
    """find-links URL for image builds; the query carries a fingerprint of the index contents so
    that cached install layers are reused only while the wheels are unchanged (wheels replaced
    under the same file name would otherwise keep a stale layer)."""
    lines = []
    for path in sorted((OPT.wheels / "musllinux").glob("*.whl")):
        st = path.stat()
        lines.append(f"{OPT.wheels.name}/musllinux/{path.name} {st.st_size} {int(st.st_mtime)}\n")
    return f"{index_base()}/musllinux/?index={hashlib.sha1(''.join(lines).encode()).hexdigest()[:16]}"


@beartype
def index_start() -> None:
    """Local index server for this run's wheels directory; one server per directory."""
    index_update()
    name = index_name()
    if succeeds(["docker", "inspect", name]):
        served = output(["docker", "inspect", "-f", '{{range .Mounts}}{{.Source}}{{end}}', name]).strip()
        assert served == str(OPT.wheels), f"index server {name} serves {served}, not {OPT.wheels}; stop it first"
        return
    run(["docker", "run", "-d", "--rm", "--name", name, "--network", "host", "-v", f"{OPT.wheels}:/srv:ro",
         "python:3.14-alpine", "python", "-m", "http.server", "-b", "127.0.0.1", "-d", "/srv", str(index_port())])
    for _ in range(30):
        try:
            httpx.get(f"{index_base()}/musllinux-index/", timeout=2).raise_for_status()
            return
        except httpx.HTTPError:
            time.sleep(1)
    raise RuntimeError(f"index server {name} not answering on {index_base()}")


@beartype
def patchelf_fetch() -> None:
    if (PATCHELF / "bin/patchelf").is_file():
        return
    url = f"https://github.com/NixOS/patchelf/releases/download/{PATCHELF_VERSION}/patchelf-{PATCHELF_VERSION}-armv7l.tar.gz"
    logger.info("+ fetch %s", url)
    data = robust_response(httpx.get, url, follow_redirects=True, timeout=120).content
    assert hashlib.sha256(data).hexdigest() == PATCHELF_SHA256, f"{url}: sha256 mismatch"
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(PATCHELF, filter="data")


@beartype
def pip_cache(name: str) -> Path:
    """Per wheels directory: a failed builder copies every cached wheel to its output."""
    return ROOT / "cache" / "pip" / OPT.wheels.name / name


@beartype
@cache
def pure_only_names() -> str:
    """Canonical project names (;-separated) whose pure-Python wheels are accepted
    (see pure-only.txt): their upstream Cython fallbacks are deliberate, and auditwheel
    has nothing to repair for them. Empty when the file is missing (e.g. in tests)."""
    path = ROOT / "pure-only.txt"
    if not path.is_file():
        return ""
    names = []
    for line in path.read_text().splitlines():
        token = re.split(r"[=<>!~\s,;]+", line.split("#", 1)[0].strip(), maxsplit=1)[0]
        if token:
            names.append(re.sub(r"[-_.]+", "-", token).lower())
    return ";".join(names)


def wheels_run_cmd(v: Versions, image: str, cache: str, container: str, workdir: Path, docker_env: list[str], args: list[str]) -> list[str]:
    """Same invocation as the home-assistant/wheels GitHub action, uploading to the wheels directory.
    ARCH=armv7l: builder uses it as the musllinux platform suffix (armv7 was in _ARCH_PLAT
    before removal). pip cache is persisted per job, so wheels built before a hard kill are
    reused; per job because on failure the builder copies all cached wheels to output and
    auditwheel needs that job's apks. Patched builder/pip.py (opt-in BUILDER_NO_DEPS /
    BUILDER_JOBS for --single) and builder/infra.py (only a compiled wheel makes a skip-binary
    build unnecessary), and builder/apk.py (-u so a frozen image heals against a fresh
    index instead of dying on split-out subpackages), and builder/wheel.py (accept a pure
    wheel for pure-only.txt projects when auditwheel has nothing to repair) are mounted
    over the installed ones, so the builder image doesn't need a rebuild."""
    pure_env = [f"BUILDER_PURE_OK={pure_only_names()}"] if pure_only_names() else []
    return ["docker", "run", "--rm", "--name", container, "--platform", PLATFORM, "--network", "host",
            "-v", f"{workdir}:/data", "-v", f"{OPT.wheels}:/data/output", "-v", f"{pip_cache(cache)}:/root/.cache/pip",
            *(x for f in ("pip.py", "infra.py", "apk.py", "wheel.py") for x in ("-v", f"{v.src_wheels}/builder/{f}:/usr/local/lib/python{v.python}/site-packages/builder/{f}:ro")),
            "-v", f"{PATCHELF}/bin/patchelf:/usr/local/bin/patchelf:ro",
            "--env-file", f"{ROOT}/env_file", "-e", "ARCH=armv7l", *(x for e in [*docker_env, *pure_env] for x in ("-e", e)),
            image, "--index", index_base(), "--upload", "rsync", "--remote", "/data/output", "--timeout", "2880", *args]


@beartype
def container(v: Versions, name: str) -> str:
    """Container name, with the HA version: builds of several releases run side by side."""
    return f"ha-armv7-{v.ha}-{name}"


@beartype
def wheels(v: Versions, name: str, workdir: Path, args: list[str]) -> None:
    clone("home-assistant/wheels", v.wheels, "wheels")
    index_start()
    patchelf_fetch()
    before = wheels_snapshot()
    try:
        run(wheels_run_cmd(v, v.img_wheels, name, container(v, f"wheels-{name}"), workdir, [], args))
    finally:
        log_new_wheels(before)
        index_update()


@beartype
def builder_uv(v: Versions, name: str, workdir: Path, script: str) -> None:
    """Shell script in the wheels builder (armv7 python and markers) with core's uv, in workdir."""
    uv = single_match(r"^uv==.*$", (v.src_core / "requirements.txt").read_text(), "requirements.txt").group(0)
    index_start()
    apks = " ".join(v.apk_integrations.split(";"))
    run(["docker", "run", "--rm", "--name", container(v, name), "--platform", PLATFORM, "--network", "host",
         "-v", f"{workdir}:/data", "-v", f"{ROOT}/cache/uv-armv7:/root/.cache/uv", "--entrypoint", "sh", v.img_wheels, "-c",
         f"set -ex\napk add --no-progress --no-cache -u {apks}\npip3 install --no-cache-dir {uv}\n{script}"])


@beartype
def base_builder() -> str:
    """This build's standalone BuildKit builder, whose cache only its base image uses."""
    return "ha-armv7-bk-" + re.sub(r"[^A-Za-z0-9_-]", "-", OPT.name)


@beartype
def stage_base(v: Versions) -> None:
    """Standalone BuildKit like HA's CI: the docker engine's built-in BuildKit ignores
    ADD --unpack=true for remote .tar.xz (s6-overlay), leaving the archives unextracted.
    Only this stage needs it, its FROM is from a registry. One builder per build (base_builder):
    its cache makes a rerun reproduce the same base image, while a new build gets a new one,
    which makes every later image miss Docker's cache."""
    builder = base_builder()
    if not succeeds(["docker", "buildx", "inspect", builder]):
        run(["docker", "buildx", "create", "--name", builder, "--driver", "docker-container"])
    build(v, v.src_docker_base / "alpine", v.img_base, v.docker_base, {"ALPINE_VERSION": v.alpine, "TEMPIO_ARCH": "armv7"}, builder=builder)
    run(["docker", "run", "--rm", "--platform", PLATFORM, "--entrypoint", "test", v.img_base, "-x", "/package/admin/s6-overlay/libexec/preinit"])


@beartype
def stage_python(v: Versions) -> None:
    """--python-optimize: upstream's PGO + LTO CPython build (hours under QEMU); off by default."""
    build(v, v.src_docker_base / "python" / v.python, v.img_python, v.docker_base,
          {"BUILD_FROM": v.img_base, "PYTHON_OPTIMIZE": "1" if OPT.python_optimize else "0"})


@beartype
def stage_wheels_builder(v: Versions) -> None:
    """The builder installs its build tools (numpy, Cython, ...) from the local index where it
    has them (wheels_builder_deps); the find-links URL carries no fingerprint, so new wheels
    don't rebuild the builder."""
    clone("home-assistant/wheels", v.wheels, "wheels")
    index_start()
    build(v, v.src_wheels, v.img_wheels, v.wheels, {"BUILD_FROM": v.img_python, "CPYTHON_ABI": v.cpython_abi, "PIP_FIND_LINKS": f"{index_base()}/musllinux/"})


@beartype
def stage_wheels_builder_deps(v: Versions) -> None:
    """The builder image's own requirements as wheels in the index, so rebuilding the builder
    installs them instead of compiling (numpy alone: an hour or more under QEMU)."""
    d = v.tmp / "wheels-builder-deps"
    d.mkdir(parents=True, exist_ok=True)
    (d / "requirements.txt").write_text((v.src_wheels / "requirements.txt").read_text() + (v.src_wheels / f"requirements_{v.cpython_abi}.txt").read_text())
    wheels(v, "builder-deps", d, ["--apk", "libffi-dev;mariadb-dev;postgresql-dev", "--requirement", "requirements.txt"])


@beartype
def stage_wheels_builder_apk(v: Versions) -> None:
    """The builder with the integrations job's apk list preinstalled, for the
    chunk builders (builder-apk/Dockerfile); the official jobs keep the plain builder.
    Our extras are a separate hardcoded layer in that Dockerfile."""
    build(v, ROOT / "builder-apk", v.img_wheels_apk, v.wheels, {"BUILD_FROM": v.img_wheels, "APK": v.apk_integrations})


@beartype
def stage_wheels_ha_base(v: Versions) -> None:
    d = v.tmp / "wheels-ha-base"
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy(v.src_docker / "requirements.txt", d)
    wheels(v, "ha-base", d, ["--apk", "mariadb-dev;postgresql-dev;libffi-dev", "--requirement", "requirements.txt"])


@beartype
def stage_freeze(v: Versions) -> None:
    """Versions installed in the official arm64 image, used as constraints for exact parity.
    importlib.metadata, not pip freeze: newer official images ship without pip (from
    adyoull/HA-ARMv7). Same pins as pip freeze (which leaves out pip; homeassistant itself is
    an editable install)."""
    if v.freeze.exists():
        return
    script = ('from importlib.metadata import distributions\n'
              'lines = {f"{d.name}=={d.version}" for d in distributions() if d.name.lower() not in ("pip", "homeassistant")}\n'
              'print("\\n".join(sorted(lines, key=str.lower)))')
    freeze = output(["docker", "run", "--rm", "--platform", "linux/arm64", "--entrypoint", "python3", v.img_official, "-c", script], log_output=False)
    assert len(freeze.splitlines()) > 1000, f"suspiciously short freeze of {v.img_official}"
    atomic_write_text(v.freeze, freeze)


@beartype
def freeze_pins(v: Versions) -> str:
    return "".join(line + "\n" for line in v.freeze.read_text().splitlines() if FREEZE_PIN.match(line))


@beartype
def core_src(v: Versions) -> None:
    clone("home-assistant/core", v.ha, "core")
    path = v.src_core / "requirements_all.txt"
    text = path.read_text()
    for p in EXCLUDE:
        text = re.sub(rf"^({re.escape(p)}==)", r"# \1", text, flags=re.MULTILINE)
    atomic_write_text(path, text)


@beartype
def drop_lines(path: Path, word: str) -> None:
    path.write_text("".join(line for line in path.read_text().splitlines(keepends=True) if word not in line))


@beartype
def core_wheels_dir(v: Versions, name: str) -> Path:
    core_src(v)
    d = v.tmp / f"wheels-{name}"
    (d / "homeassistant").mkdir(parents=True, exist_ok=True)
    shutil.copy(v.src_core / "requirements.txt", d)
    shutil.copy(v.src_core / "requirements_all.txt", d)
    constraints = d / "homeassistant/package_constraints.txt"
    shutil.copy(v.src_core / "homeassistant/package_constraints.txt", constraints)
    # "Adjust build env" steps from core wheels.yml
    drop_lines(d / "requirements.txt", "uv")
    if name != "core":
        drop_lines(constraints, "numpy")
    with constraints.open("a") as f:
        f.write(freeze_pins(v))
    return d


@beartype
def curl_cffi_version(v: Versions) -> str:
    """curl-cffi pin from the official freeze (fallback: 0.16.3)."""
    for line in v.freeze.read_text().splitlines():
        if line.startswith("curl_cffi=="):
            return line.split("==", 1)[1]
    logger.warning("no curl_cffi pin in %s, falling back to 0.16.3", v.freeze)
    return "0.16.3"


@beartype
def stage_wheels_curl_cffi(v: Versions) -> None:
    """Build upstream curl-cffi for armv7 musl (see builder-curl-cffi/README.md).

    Patches libs.json with an armv7l/musl static entry, compiles the matching
    curl-impersonate sources natively in the ARMv7 builder, builds the wheel against
    them via IMPERSONATE_BUILD_DIR, auditwheel-repairs it, and imports it into the
    index. Skips when the pinned-version wheel is already present (delete it to force
    a rebuild); the impersonate build itself is incremental in tmp/<HA>/curl-cffi."""
    ver = curl_cffi_version(v)
    if list((OPT.wheels / "musllinux").glob(f"curl_cffi-{ver}-*armv7l.whl")):
        logger.info("curl-cffi %s already in the index, skipping", ver)
        return
    d = v.tmp / "curl-cffi"
    (d / "build").mkdir(parents=True, exist_ok=True)
    (d / "install").mkdir(parents=True, exist_ok=True)
    sdist = ROOT / "cache/sdists" / f"curl_cffi-{ver}.tar.gz"
    if not sdist.is_file():
        listing = robust_response(httpx.get, f"https://pypi.org/pypi/curl-cffi/{ver}/json", timeout=60).json()["urls"]
        (url,) = [f["url"] for f in listing if f["packagetype"] == "sdist"]
        logger.info("+ fetch %s", url)
        (ROOT / "cache/sdists").mkdir(parents=True, exist_ok=True)
        sdist.write_bytes(robust_response(httpx.get, url, follow_redirects=True, timeout=600).content)
    upstream, patched = fresh_dir(d / "upstream"), fresh_dir(d / "patched")
    with tarfile.open(sdist) as tar:
        tar.extractall(upstream, filter="data")
    (src,) = [p for p in upstream.iterdir() if p.is_dir()]
    shutil.copytree(src, patched, dirs_exist_ok=True)
    run([sys.executable, str(ROOT / "builder-curl-cffi/patch_sdist.py"), str(patched)])
    impersonate_ver = single_match(r'^__version__ = "(.*)"$', (patched / "scripts/build.py").read_text(), "curl-cffi scripts/build.py").group(1)
    imp_src = ROOT / "cache/curl-cffi" / f"curl-impersonate-{impersonate_ver}"
    if not (imp_src / "CMakeLists.txt").is_file():
        run(["git", "clone", "-q", "--depth", "1", "--branch", f"v{impersonate_ver}", "https://github.com/lexiforest/curl-impersonate.git", str(imp_src)])
    patchelf_fetch()
    index_start()
    # Freeze the container scripts per run: the container reads them while they
    # run, so the recipe files must not change underneath a live build.
    impersonate_sh = d / "build-impersonate-run.sh"
    shutil.copy(ROOT / "builder-curl-cffi/build-impersonate.sh", impersonate_sh)
    wheel_sh = d / "build-wheel-run.sh"
    shutil.copy(ROOT / "builder-curl-cffi/build-wheel.sh", wheel_sh)
    run(["docker", "run", "--rm", "--name", container(v, "curl-cffi-impersonate"), "--platform", PLATFORM, "--network", "host",
         "-v", f"{imp_src}:/build:ro", "-v", f"{d}:/out", "-v", f"{impersonate_sh}:/build-impersonate.sh:ro",
         "--entrypoint", "sh", v.img_wheels_apk, "/build-impersonate.sh"])
    imp = d / "imp"
    (imp / "include").mkdir(parents=True, exist_ok=True)
    shutil.copy(d / "install/lib/libcurl-impersonate.a", imp / "libcurl-impersonate.a")
    shutil.rmtree(imp / "include/curl", ignore_errors=True)
    shutil.copytree(d / "install/include/curl", imp / "include/curl")
    cffi_pin = next((line for line in v.freeze.read_text().splitlines() if line.startswith("cffi==")), "cffi>=2.0.0")
    try:
        out = fresh_dir(d / "wheel-out")
    except PermissionError:
        # Root-owned leftovers from a containerized step (runs predating the host-owned
        # staging dirs, or a run that died mid-build): remove as root via the builder
        # image, then retry.
        logger.warning("wheel-out has root-owned leftovers, removing via %s", v.img_wheels_apk)
        run(["docker", "run", "--rm", "-v", f"{d}:/out", "--entrypoint", "sh",
             v.img_wheels_apk, "-c", "rm -rf /out/wheel-out"])
        out = fresh_dir(d / "wheel-out")
    # Host-owned, like download()'s staging dirs: the container runs as root, and
    # root-owned dirs would deny the atomic import below for a rootless run.
    (out / "repaired").mkdir(parents=True, exist_ok=True)
    (out / "wheel").mkdir(parents=True, exist_ok=True)
    run(["docker", "run", "--rm", "--name", container(v, "curl-cffi-wheel"), "--platform", PLATFORM, "--network", "host",
         "-v", f"{patched}:/src:ro", "-v", f"{imp}:/imp:ro", "-v", f"{out}:/out", "-v", f"{wheel_sh}:/build-wheel.sh:ro",
         "-v", f"{PATCHELF}/bin/patchelf:/usr/local/bin/patchelf:ro", "-e", f"INDEX={index_base()}", "-e", f"CFFI_PIN={cffi_pin}",
         "--entrypoint", "sh", v.img_wheels_apk, "/build-wheel.sh"])
    if os.stat(out).st_dev != os.stat(OPT.wheels).st_dev:
        raise OSError(f"staging {out} and wheel directory {OPT.wheels} are on different filesystems; stage on the same filesystem for an atomic import")
    for whl in sorted((out / "repaired").glob("*.whl")):
        merge_staged_wheel(whl)
    index_update()


@beartype
def stage_uv_resolve(v: Versions) -> None:
    """Fast consistency check of requirements_all + constraints on armv7, and the dependency
    graph for the chunk plan."""
    d = core_wheels_dir(v, "plan")
    # --upgrade ignores pins in the previous -o output, so a rerun resolves fresh.
    builder_uv(v, "uv-resolve", d,
               f"uv pip compile --upgrade requirements_all.txt -c homeassistant/package_constraints.txt --extra-index-url {index_base()}/musllinux-index/ "
               "--index-strategy unsafe-best-match --no-header --annotation-style line -o resolved.txt")


@beartype
def plan(v: Versions, resolved: Path, out: Path, skip_binary: str) -> None:
    fresh_dir(out)
    tool("plan.py", str(resolved), str(OPT.wheels / "musllinux"), "cache/sdists", str(out), skip_binary, env={"PYTHON_FULL_VERSION": v.python_full})


@beartype
def stage_plan(v: Versions) -> None:
    plan(v, v.tmp / "wheels-plan/resolved.txt", v.tmp / "plan", v.skip_integrations)


@beartype
def chunk_cmd(v: Versions, cache: str, workdir: Path, tag: str, requirements: Path, skip: str, docker_env: list[str]) -> list[str]:
    d = v.tmp / f"wheels-chunks-{tag}"
    shutil.rmtree(d, ignore_errors=True)
    shutil.copytree(workdir, d)
    shutil.copy(requirements, d / "chunk.txt")
    return wheels_run_cmd(v, v.img_wheels_apk, cache, container(v, f"wheels-chunk-{tag}"), d, docker_env,
                          ["--single", "--apk", v.apk_integrations, "--skip-binary", skip,
                           "--constraint", "homeassistant/package_constraints.txt", "--requirement", "chunk.txt"])


@beartype
def chunks_build(v: Versions, plan_dir: Path, workdir: Path, tag: str, cache: str, extra_skip: str = "") -> None:
    """Build the planned packages one pip call each (--single) without dependencies
    (BUILDER_NO_DEPS, patched builder; PIP_NO_DEPS env would leak into isolated build envs and
    break them). Build-dependency layers and heavy packages run first, one builder at a time so
    each uploads before the next; the rest one container per package from a queue, PARALLEL at a
    time, in the builder image with the apks preinstalled.
    workdir holds homeassistant/package_constraints.txt. The pip cache is per cache name
    because a failed builder copies every cached wheel to the output and repairs it again
    (official builder behaviour)."""
    clone("home-assistant/wheels", v.wheels, "wheels")
    index_start()
    patchelf_fetch()
    runs = fresh_dir(v.tmp / f"chunk-runs-{tag}")
    skip = v.skip_integrations + "".join(";" + n for n in (plan_dir / "skip-binary.txt").read_text().split() + extra_skip.split(";") if n)
    runtime = [line for f in sorted(plan_dir.glob("*-runtime.txt")) for line in f.read_text().splitlines()]
    is_heavy = re.compile(rf"^({'|'.join(HEAVY)})==")
    heavy = runs / "heavy.txt"
    heavy.write_text("".join(line + "\n" for line in runtime if is_heavy.match(line)))
    rest = [line for line in runtime if not is_heavy.match(line)]
    failed = []

    env = ["BUILDER_NO_DEPS=1", "PIP_VERBOSE=1", *parallel_env()]
    for f in [*sorted(plan_dir.glob("*-layer*.txt")), heavy]:
        if not f.read_text().strip():
            continue
        before = wheels_snapshot()
        try:
            run(chunk_cmd(v, cache, workdir, f"{tag}-seq", f, skip, env))
        except subprocess.CalledProcessError:
            failed.append(str(f))
        log_new_wheels(before)
        index_update()

    # One container per package from a queue, PARALLEL at a time (GNU parallel): a slow build only
    # holds up its own slot. Failures come from parallel's job log.
    jobs, tags = [], []
    # Single-threaded per package only makes sense with many packages in flight; a lone
    # remaining package (delta builds: typically meteorjson) may use all cores instead.
    job_env = env if len(rest) == 1 else [*env, *(parallel_env() or SINGLE_JOB_ENV)]
    for pin in rest:
        pkg_tag = f"{tag}-{re.sub(r'[^A-Za-z0-9_.-]', '-', pin.replace('==', '-'))}"
        req = runs / f"{pkg_tag}.txt"
        req.write_text(pin + "\n")
        cmd = chunk_cmd(v, cache, workdir, pkg_tag, req, skip, job_env)
        jobs.append(f"{shlex.join(cmd)} > {shlex.quote(str(v.logs / f'{pkg_tag}.log'))} 2>&1")
        tags.append(pkg_tag)
    if jobs:
        queue, joblog = runs / "queue.txt", runs / "joblog.txt"
        queue.write_text("".join(j + "\n" for j in jobs))
        logger.info("building %d packages in parallel [%s] (-j %d): %s", len(rest), tag, PARALLEL, ", ".join(rest))
        before = wheels_snapshot()
        try:
            run_parallel(["parallel", "--will-cite", "-j", str(PARALLEL), "::::", str(queue)], joblog)
        except subprocess.CalledProcessError:
            pass  # exit status is the number of failed jobs, read below
        log_new_wheels(before)
        rows = [line.split("\t") for line in joblog.read_text().splitlines()[1:]]
        assert len(rows) == len(jobs), f"{joblog}: {len(rows)} jobs logged, {len(jobs)} queued"
        failed += [tags[int(r[0]) - 1] for r in rows if r[6] != "0" or r[7] != "0"]
    index_update()
    if failed:
        raise RuntimeError(f"failed chunks: {' '.join(failed)}")


@beartype
def stage_wheels_chunks(v: Versions) -> None:
    d = core_wheels_dir(v, "chunks")
    # Same apk list as the integrations job, so its pip cache is shared
    chunks_build(v, v.tmp / "plan", d, "chunk", "integrations")


@beartype
def stage_wheels_integrations(v: Versions) -> None:
    d = core_wheels_dir(v, "integrations")
    wheels(v, "integrations", d, ["--apk", v.apk_integrations, "--skip-binary", v.skip_integrations,
                                  "--constraint", "homeassistant/package_constraints.txt", "--requirement", "requirements_all.txt"])


@beartype
def stage_wheels_core(v: Versions) -> None:
    d = core_wheels_dir(v, "core")
    wheels(v, "core", d, ["--apk", v.apk_core, "--skip-binary", v.skip_core,
                          "--constraint", "homeassistant/package_constraints.txt", "--requirement", "requirements.txt"])


@beartype
def stage_ha_base(v: Versions) -> None:
    index_start()
    build(v, v.src_docker, v.img_ha_base, v.docker, {"BUILD_FROM": v.img_python, "PIP_FIND_LINKS": index_links()})


@beartype
def stage_core(v: Versions) -> None:
    core_src(v)
    # Translations are downloaded from Lokalise in CI; take them from the PyPI release
    if not list(v.src_core.glob("homeassistant/components/*/translations")):
        files = robust_response(httpx.get, f"https://pypi.org/pypi/homeassistant/{v.ha}/json", timeout=60).json()["urls"]
        (url,) = [f["url"] for f in files if f["packagetype"] == "bdist_wheel"]
        logger.info("+ fetch %s", url)
        wheel = robust_response(httpx.get, url, follow_redirects=True, timeout=600).content
        with zipfile.ZipFile(io.BytesIO(wheel)) as z:
            z.extractall(v.src_core, [n for n in z.namelist() if re.fullmatch(r"homeassistant/components/[^/]+/translations/.+", n)])
    # Same versions as the official image: freeze served next to the wheels as uv constraints
    atomic_write_text(OPT.wheels / f"constraints-{v.ha}.txt", freeze_pins(v))
    index_start()
    links = index_links()
    build(v, v.src_core, v.img_ha, v.ha, {"BUILD_FROM": v.img_ha_base, "PIP_FIND_LINKS": links, "UV_FIND_LINKS": links,
                                          "UV_CONSTRAINT": f"{index_base()}/constraints-{v.ha}.txt", "EXTRA_INDEX_URL": f"{WHEELS_INDEX} {HA_WHEELS_INDEX}"})


@beartype
def stage_ha_index(v: Versions) -> None:
    """Not in STAGES, run before publish: the pure-Python wheels of HA's own index that this
    Python can install, so armv7 devices pick the versions official images do (see
    tools/ha_index.py)."""
    tool("ha_index.py", "pure", str(v.src_core / "homeassistant/package_constraints.txt"), str(OPT.wheels / "musllinux"), "cache/ha-index", v.python_full,
         str(v.tmp / "ha-index-import"))
    index_update()


@beartype
def stage_ha_compiled(v: Versions) -> None:
    """Not in STAGES, run before publish: for each project with compiled wheels in HA's index
    that the official arm64 image can install, its newest allowed version as a compiled armv7
    wheel in our index (see tools/ha_index.py compiled): downloaded from PyPI where it has one,
    else built from source. What is still missing afterwards is listed; ban by hand in
    unbuildable.txt what can't be built, list in pure-only.txt what can't be built compiled."""
    d = fresh_dir(v.tmp / "ha-compiled")
    (d / "homeassistant").mkdir()
    shutil.copy(v.src_core / "homeassistant/package_constraints.txt", d / "homeassistant")
    args = [str(v.src_core / "homeassistant/package_constraints.txt"), str(ROOT / "unbuildable.txt"), str(ROOT / "pure-only.txt"),
            str(OPT.wheels / "musllinux"), v.python_full]
    tool("ha_index.py", "compiled", *args, str(d / "todo"))
    if not (d / "todo/resolved.txt").read_text().strip():
        return
    skip = ";".join((d / "todo/skip.txt").read_text().split())
    plan(v, d / "todo/resolved.txt", d / "plan", ";".join(x for x in (v.skip_integrations, skip) if x))
    download(v, d / "plan")
    try:
        chunks_build(v, d / "plan", d, "ha-compiled", "ha-compiled", skip)
    except RuntimeError as exc:
        logger.warning("%s", exc)
    tool("ha_index.py", "compiled", *args, str(d / "after"))


# Not in STAGES: ./build.py hacs (or its steps hacs_requirements hacs_resolve hacs_plan
# hacs_download hacs_wheels), then ./build.py publish, and hacs_check once the core image and
# the published index are up to date. Prebuilds the requirements of the HACS_TOP most
# downloaded HACS integrations, and of HA's own list of wheels for custom integrations
# (home-assistant/wheels-custom-integrations), for runtime installs. Each integration is resolved on its own
# (they may conflict with each other), as our armv7 image installs it (see
# stage_hacs_resolve), avoiding the versions banned in unbuildable.txt. Integrations that
# don't resolve, and packages that don't build (listed at the end of hacs_wheels), are left
# out; a version that can't be built is banned there by hand, so the next resolution picks
# one that works.


@beartype
def stage_hacs_requirements(v: Versions) -> None:
    top = os.environ.get("HACS_TOP", "100")
    assert top.isdigit() and int(top) > 0, f"HACS_TOP must be a positive integer, got {top!r}"
    d = fresh_dir(v.tmp / "hacs")
    (d / "homeassistant").mkdir()
    shutil.copy(v.src_core / "homeassistant/package_constraints.txt", d / "homeassistant")
    tool("hacs.py", "requirements", v.ha, top, str(d / "reqs"))


@beartype
def dry_run_pins(log: str) -> list[str]:
    """Packages a `uv pip install --dry-run` would add or upgrade (its ` + name==version` lines)."""
    return re.findall(r"^ \+ (\S+==\S+)$", log, re.MULTILINE)


@beartype
def stage_hacs_resolve(v: Versions) -> None:
    """Per-integration requirements resolved as armv7, natively.
    The official uv-only image's static binary is copied out once and run natively
    with --python pointing at our armv7 image's interpreter, so markers, wheel tags
    and the installed set are the real armv7 ones. Uses the runtime index env
    (our index, then HA's)."""
    d = v.tmp / "hacs"
    d.mkdir(parents=True, exist_ok=True)
    machine = os.uname().machine.lower()
    native = "linux/amd64" if machine in ("x86_64", "amd64") else "linux/arm64"
    # Resolver uv comes from the official uv-only image (multiarch): our image's
    # uv version selects the tag; docker create pulls it if absent.
    armv7_uv_version = output(["docker", "run", "--rm", "--platform", PLATFORM,
                               "--entrypoint", "python3", v.img_ha, "-m", "uv", "--version"], log_output=False).strip()
    uv_tag = armv7_uv_version.split()[1]
    uv_native_img = f"ghcr.io/astral-sh/uv:{uv_tag}"
    native_uv = d / "native-uv"
    cid = output(["docker", "create", "--platform", native, "--entrypoint", "/uv",
                    uv_native_img, "--version"], log_output=False).strip()
    try:
        run(["docker", "cp", f"{cid}:/uv", str(d)])
    finally:
        run(["docker", "rm", cid])
    os.replace(d / "uv", native_uv)
    os.chmod(native_uv, 0o755)
    atomic_write_text(d / "resolve-target.txt", "".join([
        f"resolve_image: {v.img_ha} ({PLATFORM})\n",
        f"native_uv: {uv_native_img} -> {native_uv} (run natively, --python /usr/local/bin/python3)\n",
    ]))
    # Extract first so a failure leaves previous outputs intact.
    resolved, logs = fresh_dir(d / "resolved"), fresh_dir(d / "resolve-logs")
    shutil.copy(ROOT / "unbuildable.txt", d)
    # Fixed-target cache for the armv7 native-uv resolve (also holds
    # arch-specific sdist builds). Mode 777 so any container UID can write it.
    uv_cache = ROOT / "cache" / "uv-hacs-armv7-native"
    uv_cache.mkdir(parents=True, exist_ok=True)
    os.chmod(uv_cache, 0o777)
    reqs = sorted((d / "reqs").glob("*.txt"))
    logger.info("resolving %d integrations in up to %d chunks (-j %d)", len(reqs), PARALLEL * 16, PARALLEL * 2)
    if reqs:
        # GNU parallel chunks the input list (--block -8, up to 8 chunks per
        # slot); each chunk arrives on one docker stdin, read line by
        # line. uv gets </dev/null so it cannot steal following paths.
        # The echo marks chunk starts in our log: the chunk itself is silent
        # (every resolve goes to its per-integration file), and joblog lines
        # only come per completed chunk.
        script = ("echo resolve chunk started; cd /usr/src/homeassistant && while IFS= read -r f; do "
                  "log=/hacs/resolve-logs/$(basename \"$f\" .txt).log; "
                  "/native-uv pip install --dry-run --upgrade --python /usr/local/bin/python3 --index-strategy unsafe-first-match "
                  "-c homeassistant/package_constraints.txt -c /hacs/unbuildable.txt "
                  "-r \"$f\" </dev/null > \"$log\" 2>&1 || echo HACS_RESOLVE_FAILED >> \"$log\"; done")
        template = shlex.join(["docker", "run", "-i", "--rm", "--platform", PLATFORM, "-v", f"{d}:/hacs",
                               "-v", f"{uv_cache}:/uv-cache", "-e", "UV_CACHE_DIR=/uv-cache",
                               "-v", f"{native_uv}:/native-uv:ro",
                               # The official image sets UV_NO_CACHE=true, which would void the shared cache.
                               "-e", "UV_NO_CACHE=0",
                               # The image's own runtime index env applies (our index,
                               # then HA's), as in hacs_check.
                               "--entrypoint", "sh", v.img_ha, "-c", script])
        listing = d / "resolve-input.txt"
        listing.write_text("".join(f"/hacs/reqs/{f.name}\n" for f in reqs))
        run_parallel(["parallel", "--will-cite", "-j", str(PARALLEL * 2),
                      "--pipe-part", "-a", str(listing), "--block", "-8", template], None)
    for log in sorted(logs.glob("*.log")):
        text = log.read_text()
        if "HACS_RESOLVE_FAILED" in text:
            logger.info("unresolvable: %s", log.stem)
            continue
        (resolved / f"{log.stem}.txt").write_text("".join(f"{p}  # via -r hacs\n" for p in dry_run_pins(text)))


@beartype
def stage_hacs_plan(v: Versions) -> None:
    d = v.tmp / "hacs"
    tool("hacs.py", "merge", str(d / "resolved.txt"), *map(str, sorted((d / "resolved").glob("*.txt"))))
    plan(v, d / "resolved.txt", d / "plan", v.skip_integrations)


@beartype
def stage_hacs_download(v: Versions) -> None:
    """Wheels that PyPI already has go into the index too, so their versions are tried first
    (see WHEELS_INDEX)."""
    download(v, v.tmp / "hacs/plan")


@beartype
def download(v: Versions, plan_dir: Path) -> None:
    """The plan's download.txt pins from PyPI into the index; pip in the armv7 builder picks the
    most specific compatible file (a compiled one over a pure-Python one). Wheels land in
    v.tmp/download (outside the served wheel directory) first and are moved into the index
    one file at a time with atomic renames."""
    pins = (plan_dir / "download.txt").read_text().split()
    if not pins:
        return
    staging = v.tmp / "download"
    try:
        if staging.is_dir():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        if os.stat(staging).st_dev != os.stat(OPT.wheels).st_dev:
            raise OSError(f"staging {staging} and wheel directory {OPT.wheels} are on different filesystems; stage on the same filesystem for an atomic import")
        # One pin per pip call so several versions of one project never meet in a
        # resolver; shuffled so mirror/order flakiness does not always bite first.
        shuffled = list(pins)
        random.shuffle(shuffled)
        max_chunks = PARALLEL * 4
        logger.info("downloading %d pins in up to %d chunks (-j %d)", len(shuffled), max_chunks, PARALLEL * 2)
        # Precreate every possible per-job dir host-owned, tmp included: GNU
        # parallel numbers jobs 1..max_chunks ({#}), and root-made dirs could
        # break host cleanup. Only the tmp contents are cleared between pins, so
        # tmp stays host-owned throughout.
        for seq in range(1, max_chunks + 1):
            (staging / str(seq) / "tmp").mkdir(parents=True)
        listing = v.tmp / "download-input.txt"
        listing.write_text("".join(f"{pin}\n" for pin in shuffled))
        # Each chunk arrives on one docker stdin, read pin by pin. set -e makes
        # setup/publish steps fatal while the guarded pip call stays a warning:
        # a failed pin's wheel never leaves its per-pin tmp dir, and only
        # pip-confirmed wheels move up to the job dir. The loop exits 0 unless
        # infrastructure (mkdir/mv/marker write/docker) breaks, which aborts
        # the stage with nothing published.
        script = ("set -e; while IFS= read -r pin; do "
                  "tmpd=\"/staging/{#}/tmp\"; rm -f \"$tmpd\"/*; "
                  "if pip3 download --no-deps --only-binary :all: --no-cache-dir -d \"$tmpd\" \"$pin\" </dev/null; then "
                  "for w in \"$tmpd\"/*.whl; do [ -f \"$w\" ] || continue; mv \"$w\" \"/staging/{#}/\"; done; "
                  "else echo \"$pin\" >> \"/staging/{#}/failed.txt\"; echo \"DOWNLOAD FAILED $pin\"; fi; "
                  "rm -f \"$tmpd\"/*; done")
        template = shlex.join(["docker", "run", "-i", "--rm", "--platform", PLATFORM, "--network", "host",
                               "-v", f"{staging}:/staging", "--entrypoint", "sh", v.img_wheels, "-c", script])
        run_parallel(["parallel", "--will-cite", "-j", str(PARALLEL * 2),
                      "--pipe-part", "-a", str(listing), "--block", "-2", template], None)
        failed = []
        for seqdir in sorted(p for p in staging.iterdir() if p.is_dir()):
            marker = seqdir / "failed.txt"
            if marker.is_file():
                failed.extend(marker.read_text().split())
        if failed:
            logger.warning("not downloaded: %s", " ".join(failed))
        for seqdir in sorted(p for p in staging.iterdir() if p.is_dir()):
            for whl in sorted(seqdir.glob("*.whl")):
                merge_staged_wheel(whl)
    finally:
        if staging.is_dir():
            shutil.rmtree(staging)
    index_update()


@beartype
def stage_shims(v: Versions) -> None:
    """Source-built shims for packages with no armv7 build (e.g. mini-racer needs V8)."""
    # Shims replace banned distributions with local source builds under the same name, so they bypass unbuildable.txt by design.
    for shim in sorted(p for p in (ROOT / "shims").iterdir() if p.is_dir() and (p / "pyproject.toml").is_file()):
        deps = [d for d in tomllib.loads((shim / "pyproject.toml").read_text())["project"].get("dependencies", []) if "==" in d]
        workdir = core_wheels_dir(v, f"shims-{shim.name}")
        if deps:
            resolved = workdir / "shims-resolved.txt"
            resolved.write_text("".join(f"{d}  # via -r shims\n" for d in deps))
            plan_dir = workdir / "plan"
            plan(v, resolved, plan_dir, v.skip_integrations)
            download(v, plan_dir)
            try:
                chunks_build(v, plan_dir, workdir, f"shims-{shim.name}", "shims")
            except RuntimeError as exc:
                logger.warning("%s", exc)
        out = fresh_dir(v.tmp / f"shims-{shim.name}-wheel")
        (OPT.wheels / "musllinux").mkdir(parents=True, exist_ok=True)
        if os.stat(out).st_dev != os.stat(OPT.wheels).st_dev:
            raise OSError(f"staging {out} and wheel directory {OPT.wheels} are on different filesystems; stage on the same filesystem for an atomic import")
        run(["uv", "build", "--wheel", "--out-dir", str(out), str(shim)])
        for whl in sorted(out.glob("*.whl")):
            merge_staged_wheel(whl)
    index_update()


@beartype
def stage_hacs_wheels(v: Versions) -> None:
    d = v.tmp / "hacs"
    stage_shims(v)
    try:
        chunks_build(v, d / "plan", d, "hacs", "hacs")
    except RuntimeError as exc:
        logger.warning("%s", exc)
    logger.info("not built (see %s/hacs-*.log; ban in unbuildable.txt if they can't be):\n%s",
                v.logs, tool_output("hacs.py", "failed", str(d / "plan"), str(OPT.wheels / "musllinux")).rstrip())


class Check(Enum):
    OK = "ok"
    PYPI = "PYPI"  # installs, but some wheels come from PyPI instead of our index
    BUILD = "BUILD"  # a package would be built from source: fails on a device (no compiler)
    FAILED = "FAILED"  # doesn't resolve


@dataclass(frozen=True)
class CheckResult:
    status: Check
    detail: str


@beartype
def hacs_check_result(log: str) -> CheckResult:
    """Classify one integration's dry-run log."""
    if "HACS_CHECK_FAILED" in log:
        error = re.search(r"^ *(×|error).*$", log, re.MULTILINE)
        return CheckResult(Check.FAILED, error.group(0) if error else "")
    selected = sorted(set(re.findall(r"Selecting: (\S+) \[[a-z]+\] \((.*)\)$", log, re.MULTILINE)))
    build = [pin for pin, dist in selected if dist != "installed" and not dist.endswith(".whl")]
    if build:
        return CheckResult(Check.BUILD, " ".join(build))
    pypi = [pin for pin, dist in selected if dist.endswith(".whl") and not (OPT.wheels / "musllinux" / dist).exists()]
    if pypi:
        return CheckResult(Check.PYPI, " ".join(pypi))
    return CheckResult(Check.OK, "")


@beartype
def hacs_check_line(name: str, log: str) -> str:
    result = hacs_check_result(log)
    return f"{result.status.value:<7} {name}" + (f": {result.detail}" if result.status is not Check.OK else "")


@beartype
def hacs_reports(v: Versions, results: dict[str, CheckResult]) -> None:
    """reports/hacs-<HA_VERSION>-{ok,failed}.txt: the HACS_TOP integrations, by downloads, whose
    requirements install from our index, and those that don't or weren't checked, with why.
    results: by requirement file name (owner__repo)."""
    ok, failed = [], []
    for line in (v.tmp / "hacs/integrations.tsv").read_text().splitlines():
        repo, release, downloads, left_out = line.split("\t")
        name = f"{repo} {release} ({downloads} downloads)"
        result = results.get(repo.replace("/", "__"))
        if left_out:
            failed.append(f"{name}: {left_out}")
        elif result is None:
            ok.append(f"{name}: no requirements")
        elif result.status is Check.OK:
            ok.append(name)
        elif result.status is Check.PYPI:
            ok.append(f"{name}: some wheels from PyPI: {result.detail}")
        elif result.status is Check.BUILD:
            failed.append(f"{name}: would build from source (no armv7 wheel): {result.detail}")
        else:
            failed.append(f"{name}: requirements don't resolve: {result.detail}")
    reports = ROOT / "reports"
    reports.mkdir(exist_ok=True)
    header = (f"# HACS top {len(ok) + len(failed) - 1} by downloads and home-assistant/wheels-custom-integrations' list, "
              f"Home Assistant {v.ha} armv7, checked {time.strftime('%Y-%m-%d')}\n")
    atomic_write_text(reports / f"hacs-{v.ha}-ok.txt", header + f"# installable from our wheel index: {len(ok)}\n" + "".join(x + "\n" for x in ok))
    atomic_write_text(reports / f"hacs-{v.ha}-failed.txt", header + f"# not installable or not checked: {len(failed)}\n" + "".join(x + "\n" for x in failed))


@beartype
def stage_hacs_check(v: Versions) -> None:
    """Dry-run install of each integration's requirements in the core image, as HA does it (the
    image's env puts our index first). Per integration: packages that would be built from
    source (fail on a device: no compiler), wheels that would come from PyPI instead of our
    index (not pinned to known-good versions), and resolution failures.
    HACS_CHECK_INDEX=local checks against the local index (the wheels directory) instead of the
    published one, e.g. before publishing a rebuild; the image's own setting (R2) is the default."""
    index = os.environ.get("HACS_CHECK_INDEX", "r2")
    assert index in ("r2", "local"), f"HACS_CHECK_INDEX must be r2 or local, got {index!r}"
    hacs_check(v, local=index == "local")


@beartype
def hacs_check(v: Versions, *, local: bool) -> None:
    override = []
    if local:
        index_start()
        extra = f"{index_base()}/musllinux-index/ {HA_WHEELS_INDEX}"
        override = ["--network", "host", "-e", f"UV_EXTRA_INDEX_URL={extra}", "-e", f"PIP_EXTRA_INDEX_URL={extra}"]
    d = fresh_dir(v.tmp / "hacs/check")
    reqs = sorted((v.tmp / "hacs/reqs").glob("*.txt"))
    logger.info("checking %d integrations in parallel (-j %d)", len(reqs), PARALLEL * 2)
    if reqs:
        queue = d / "check-queue.txt"
        jobs = []
        for f in reqs:
            log = d / f"{f.stem}.log"
            script = ("cd /usr/src/homeassistant && (python3 -m uv pip install --dry-run --upgrade "
                      "--index-strategy unsafe-first-match -c homeassistant/package_constraints.txt "
                      f"-r {shlex.quote('/hacs/reqs/' + f.name)} -v || echo HACS_CHECK_FAILED)")
            cmd = ["docker", "run", "--rm", "--platform", PLATFORM, *override, "-v", f"{v.tmp / 'hacs'}:/hacs",
                   "--entrypoint", "sh", v.img_ha, "-c", script]
            jobs.append(f"{shlex.join(cmd)} > {shlex.quote(str(log))} 2>&1")
        queue.write_text("".join(j + "\n" for j in jobs))
        run_parallel(["parallel", "--will-cite", "-j", str(PARALLEL * 2), "::::", str(queue)], None)
    logs = {log.stem: log.read_text() for log in d.glob("*.log")}
    report = sorted((hacs_check_line(name, log) for name, log in logs.items()), key=str.lower)
    (v.tmp / "hacs/check.txt").write_text("".join(line + "\n" for line in report))
    logger.info("%s", "\n".join(report))
    hacs_reports(v, {name: hacs_check_result(log) for name, log in logs.items()})


@beartype
def stage_hacs(v: Versions) -> None:
    for name, fn in [("hacs_requirements", stage_hacs_requirements),
                     ("hacs_resolve", stage_hacs_resolve),
                     ("hacs_plan", stage_hacs_plan),
                     ("hacs_download", stage_hacs_download),
                     ("hacs_wheels", stage_hacs_wheels)]:
        run_timed(name, v, fn)


@beartype
def registry() -> str:
    """Destination registry for push/pull: $REGISTRY, else ghcr.io/<owner>/homeassistant-armv7-alpine
    (owner from GITHUB_ACTOR in CI, else the gh user)."""
    if reg := os.environ.get("REGISTRY"):
        return reg
    user = os.environ.get("GITHUB_ACTOR") or output(["gh", "api", "user", "--jq", ".login"]).strip()
    return f"ghcr.io/{user}/homeassistant-armv7-alpine"


@beartype
def stage_push(v: Versions) -> None:
    """Not in STAGES (token needs: gh auth refresh -h github.com -s write:packages, or
    GITHUB_TOKEN/GITHUB_ACTOR in GitHub Actions). New ghcr packages are private by default:
    make them public once in the package settings. Images missing locally are skipped, so a
    delta build (pull_base, no base/wheels-builder rebuild) pushes only what it produced;
    the core image must be present."""
    reg = registry()
    if token := os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"):
        user = os.environ.get("GITHUB_ACTOR", "github-actions[bot]")
    else:
        user = output(["gh", "api", "user", "--jq", ".login"]).strip()
        token = output(["gh", "auth", "token"], log_output=False).strip()
    run(["docker", "login", "ghcr.io", "-u", user, "--password-stdin"], stdin=token)
    pushed: list[str] = []
    for img in v.images:
        if not succeeds(["docker", "image", "inspect", img]):
            logger.warning("image not present locally, skipping push: %s", img)
            continue
        remote = f"{reg}/{img.removeprefix(f'local/{OPT.name}/')}"
        run(["docker", "tag", img, remote])
        try:
            run(["docker", "push", remote])
        except subprocess.CalledProcessError:
            logger.warning("retrying: ghcr intermittently answers \"denied\" for a new package")
            run(["docker", "push", remote])
        pushed.append(img)
    assert v.img_ha in pushed, f"core image {v.img_ha} was not pushed (built: {pushed})"
    logger.info("pushed: %s", ", ".join(pushed))


@beartype
def stage_pull(v: Versions) -> None:
    """Not in all: this release's images from the registry (see push) under this build's local
    names, to build more wheels on another machine without rebuilding the images (the registry
    login, e.g. gh auth token | docker login ghcr.io, is up to the machine)."""
    reg = registry()
    for img in v.images:
        remote = f"{reg}/{img.removeprefix(f'local/{OPT.name}/')}"
        run(["docker", "pull", "--platform", PLATFORM, remote])
        run(["docker", "tag", remote, img])


@beartype
def try_pull(img: str, upstream: str) -> bool:
    """Pull upstream's exact image for a local tag and retag it; False if upstream has not
    published that tag (a chain newer than upstream's last armv7 release)."""
    remote = f"{upstream}/{img.removeprefix(f'local/{OPT.name}/')}"
    try:
        run(["docker", "pull", "--platform", PLATFORM, remote])
        run(["docker", "tag", remote, img])
        return True
    except subprocess.CalledProcessError:
        logger.warning("upstream image not available, will build it: %s", remote)
        return False


@beartype
def stage_ensure_base(v: Versions) -> None:
    """Not in all: guarantee this release's base-python and homeassistant-base images under
    this build's local names, deterministically for the chain versions() resolved from the
    HA tag. Pull order for the exact chain tags: our own registry first ($REGISTRY --
    a base chain we built from CPython source and pushed on an earlier run), then
    upstream's published images (UPSTREAM_REGISTRY, default upstream's GHCR namespace),
    else build from the official home-assistant/docker-base sources at the resolved tag
    (CPython downloaded from python.org by its Dockerfile, PGO+LTO) right here. All three
    are the same recipe, so a delta build need not rebuild CPython and the ssocr/libcec/
    telldus/picotts stages under QEMU when a copy already exists; the source build is the
    reliable fallback that makes the pipeline independent of upstream's publish timing.
    Requires --python-optimize: upstream's clean base-python tag is the optimized build,
    the -noopt tag is not published. The homeassistant-base fallback needs the wheels
    builder and a seeded index, so run freeze + seeding before this stage."""
    upstream = os.environ.get("UPSTREAM_REGISTRY", UPSTREAM_REGISTRY)
    registries = list(dict.fromkeys(r for r in (os.environ.get("REGISTRY"), upstream) if r))

    def pulled(img: str) -> bool:
        return any(try_pull(img, reg) for reg in registries)

    if not succeeds(["docker", "image", "inspect", v.img_python]) and not pulled(v.img_python):
        stage_base(v)
        stage_python(v)
    if not succeeds(["docker", "image", "inspect", v.img_ha_base]) and not pulled(v.img_ha_base):
        stage_wheels_builder(v)
        stage_wheels_builder_deps(v)
        stage_wheels_ha_base(v)
        stage_ha_base(v)


# Backward-compatible alias (first fork iteration named this pull_base).
stage_pull_base = stage_ensure_base


@beartype
def stage_core_download(v: Versions) -> None:
    """The plan's download.txt pins (wheels PyPI already has for armv7 musl/cp314) into the
    local index. Companion to stage_plan/stage_wheels_chunks for delta builds, where the
    index was seeded (tools/seed_index.py) and the plan is small; hacs_download does the
    same for the HACS plan."""
    download(v, v.tmp / "plan")


@beartype
def stage_publish(v: Versions) -> None:
    """Not in all: the wheels directory to the --bucket R2 bucket; public is the index devices use
    (see WHEELS_INDEX). R2_REPLACE=1 overwrites published wheels that differ from local ones
    (single publisher only); credentials from ./r2_setup.py."""
    replace = os.environ.get("R2_REPLACE", "")
    assert replace in ("", "1"), f"R2_REPLACE must be 1 or unset, got {replace!r}"
    tool("r2sync.py", "publish", "keys/r2.yml", str(OPT.wheels), OPT.bucket, *(["--replace"] if replace else []))


@beartype
def stage_seed(v: Versions) -> None:
    """Not in all: the --bucket bucket's wheels missing locally into the wheels directory, to
    start or continue a build on another machine."""
    tool("r2sync.py", "seed", "keys/r2.yml", str(OPT.wheels), OPT.bucket)
    index_update()


@beartype
def stage_verify(v: Versions) -> None:
    """The core image against the official one: the same package versions (missing ones are
    only reported: EXCLUDE and what only they need), compiled packages import, and every library
    bundled into a wheel (*.libs) loads; a broken one SIGBUSes (see PATCHELF)."""
    script = ('from importlib.metadata import distributions\n'
              'print("\\n".join(f"{d.name}=={d.version}" for d in distributions()))')
    ours = output(["docker", "run", "--rm", "--init", "--platform", PLATFORM, "--entrypoint", "python3", v.img_ha, "-c", script], log_output=False)

    def pins(text: str) -> dict[str, str]:
        result = {}
        for line in text.splitlines():
            if FREEZE_PIN.match(line):
                name, version = line.split("==", 1)
                result[re.sub(r"[-_.]+", "-", name).lower()] = version
        return result

    official, image = pins(v.freeze.read_text()), pins(ours)
    differ = sorted(f"{n} {official[n]} (official) vs {image[n]}" for n in official.keys() & image.keys() if official[n] != image[n])
    extra = sorted(image.keys() - official.keys() - {"pip", "homeassistant"})
    missing = sorted(official.keys() - image.keys())
    logger.info("versions: %d official, %d ours; missing (expected for EXCLUDE %s): %s", len(official), len(image), EXCLUDE, missing)
    assert not differ and not extra, f"versions differ from the official image: {differ}, extra packages: {extra}"
    site = f"/usr/local/lib/python{v.python}/site-packages"
    libs = sorted(output(["docker", "run", "--rm", "--init", "--platform", PLATFORM, "--entrypoint", "sh",
                          v.img_ha, "-c", f"cd {site} && find . -path '*.libs/*' -name '*.so*' -type f"],
                         log_output=False).splitlines())
    workdir = fresh_dir(v.tmp / "verify")
    concurrency = PARALLEL * 2
    logger.info("verifying %d bundled libraries in %d jobs (-j %d)", len(libs), (len(libs) + 19) // 20, concurrency)
    if libs:
        load = ("cd " + shlex.quote(site) + " || exit 1; bad=0; "
                "for so in \"$@\"; do "
                "if LD_LIBRARY_PATH=$(dirname \"$so\") python3 -c 'import ctypes, sys; ctypes.CDLL(sys.argv[1])' \"$so\"; "
                "then :; else bad=$((bad+1)); echo \"FAILED $so\"; fi; done; "
                "[ \"$bad\" -eq 0 ]")
        queue = workdir / "verify-libs-queue.txt"
        jobs = []
        for chunk in (libs[i:i + 20] for i in range(0, len(libs), 20)):
            cmd = ["docker", "run", "--rm", "--init", "--platform", PLATFORM, "--entrypoint", "sh",
                   v.img_ha, "-c", load, "sh", *chunk]
            jobs.append(shlex.join(cmd))
        queue.write_text("".join(j + "\n" for j in jobs))
        run_parallel(["parallel", "--will-cite", "-j", str(concurrency), "::::", str(queue)],
                     None)
    logger.info("bundled libraries loaded: %d/%d", len(libs), len(libs))
    logger.info("verifying %d imports in parallel (-j %d)", len(VERIFY_IMPORTS), concurrency)
    queue = workdir / "verify-imports-queue.txt"
    jobs = []
    for entry in VERIFY_IMPORTS:
        cmd = ["docker", "run", "--rm", "--init", "--platform", PLATFORM, "--entrypoint", "python3",
               v.img_ha, "-c", f"import {entry}"]
        jobs.append(shlex.join(cmd))
    queue.write_text("".join(j + "\n" for j in jobs))
    run_parallel(["parallel", "--will-cite", "-j", str(concurrency), "::::", str(queue)],
                 None)
    logger.info("imports ok")


@beartype
def stage_boottest(v: Versions) -> None:
    """Boot the core image through s6 with an empty config: HA must answer HTTP within
    BOOT_TIMEOUT and keep running. Errors in its log are listed, those expected under QEMU
    (BOOT_QEMU_ERRORS) apart."""
    config, name = v.tmp / "boottest", container(v, "boottest")
    if succeeds(["docker", "inspect", name]):
        run(["docker", "rm", "-f", name])
    try:
        fresh_dir(config)
    except PermissionError:
        # A previous boot ran as root in the container and left root-owned files
        # the host user cannot remove; re-own them from inside a container.
        boottest_chown_config(v.img_ha, config)
        fresh_dir(config)
    run(["docker", "run", "-d", "--name", name, "--platform", PLATFORM, "-p", "127.0.0.1::8123", "-v", f"{config}:/config", v.img_ha])
    port = output(["docker", "port", name, "8123/tcp"]).split(":")[-1].strip()  # any free one: boottests may overlap
    try:
        started = time.monotonic()
        while True:
            assert output(["docker", "inspect", "-f", "{{.State.Running}}", name], log_output=False).strip() == "true", f"{name} exited"
            try:
                # any answer: HA redirects / to onboarding on an empty config
                if httpx.get(f"http://127.0.0.1:{port}/", timeout=10).status_code < 500:
                    break
            except httpx.HTTPError:
                pass  # not listening yet
            assert time.monotonic() - started < BOOT_TIMEOUT, f"HA not answering after {BOOT_TIMEOUT} s"
            time.sleep(15)
        logger.info("HA answers after %d s", time.monotonic() - started)
        time.sleep(60)
        assert output(["docker", "inspect", "-f", "{{.State.Running}}", name], log_output=False).strip() == "true", f"{name} exited"
    finally:
        try:
            log = subprocess.run(["docker", "logs", name], check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout
        except subprocess.CalledProcessError as exc:
            # stderr is merged into stdout by the capture above; report it as such
            report_failure(["docker", "logs", name], exc.returncode, exc.stdout or "", "(stderr merged into stdout)")
            raise
        (v.logs / "boottest-ha.log").write_text(log)
        run(["docker", "rm", "-f", name])
    summary_log = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", log)
    errors = [line for line in summary_log.splitlines() if " ERROR " in line and not any(e in line for e in BOOT_QEMU_ERRORS)]
    logger.info("errors in the HA log (%s/boottest-ha.log), QEMU-expected ones apart: %d\n%s", v.logs, len(errors), "\n".join(errors))


@beartype
def boottest_chown_config(image: str, config: Path) -> None:
    """Re-own a root-owned boottest config dir to the invoking host user, from inside a
    container of the given image running as root. Binds only the config dir; the host
    cannot chown root-owned files itself, so no host-side chmod fallback is attempted.
    Refuses symlink configs rather than repairing through them."""
    if config.is_symlink():
        raise OSError(f"refusing to repair symlink config dir: {config}")
    uid, gid = os.getuid(), os.getgid()
    run(["docker", "run", "--rm", "--platform", PLATFORM, "-v", f"{config}:/config",
         "--entrypoint", "sh", "--user", "0", image, "-c",
         f"chown -R {uid}:{gid} /config && chmod -R u+rwX /config"])


def release_prep_skips(v: Versions) -> set[str]:
    """Preparation stages all mode can skip: per target image, decided once at entry before
    any image is built, so a tag created mid-run does not retroactively skip its own
    preparation. Image stages, freeze, and checks/extras always run here."""
    if os.environ.get("REBUILD_IMAGES", "") == "1":
        return set()
    targets = {v.img_wheels: {"wheels_builder_deps"}, v.img_ha_base: {"wheels_ha_base"},
               v.img_ha: {"wheels_curl_cffi", "uv_resolve", "plan", "wheels_chunks", "wheels_integrations", "wheels_core"}}
    skip = set()
    for image, stages in targets.items():
        if succeeds(["docker", "image", "inspect", image]):
            skip |= stages
            logger.info("image %s exists, skipping preparation: %s", image, ", ".join(sorted(stages)))
    return skip


@beartype
def stage_all(v: Versions) -> None:
    """Everything for this HA release except push and publish (see the module docstring)."""
    # the image checks right after the images: the index stages take hours and don't change them
    # hacs before ha_compiled: the top integrations' wheels first, the long parity builds after
    skip = release_prep_skips(v)
    for stage in [s for s in [*STAGES, "verify", "boottest", "ha_index", "hacs", "ha_compiled"] if s not in skip]:
        run_timed(stage, v, STAGE_FUNCTIONS[stage])
    start = time.monotonic()
    logger.info("=== stage hacs_check (local index)")
    try:
        hacs_check(v, local=True)
    except BaseException:
        logger.info("=== stage hacs_check (local index) failed after %.1f s", time.monotonic() - start)
        raise
    else:
        logger.info("=== stage hacs_check (local index) done in %.1f s", time.monotonic() - start)


# Chunks build everything from source first; the official integrations and core jobs then only
# resolve against the index. Integrations before core: core's apk list can't build e.g. Pillow,
# it relies on the integrations job having put it in the index.
STAGES = ["base", "python", "wheels_builder", "wheels_builder_deps", "wheels_builder_apk", "wheels_ha_base", "freeze", "wheels_curl_cffi", "uv_resolve", "plan", "wheels_chunks",
          "wheels_integrations", "wheels_core", "ha_base", "core"]
STAGE_FUNCTIONS: dict[str, Callable[[Versions], None]] = {
    name.removeprefix("stage_"): fn for name, fn in list(globals().items()) if name.startswith("stage_") and callable(fn)
}


@beartype
def main() -> None:
    global OPT
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    for h in logging.getLogger().handlers:
        h.setFormatter(make_log_formatter())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wheels", type=Path, default=ROOT / "wheels")
    parser.add_argument("--python-optimize", action="store_true")
    parser.add_argument("--bucket", choices=["public", "staging"], default="public")
    parser.add_argument("stages", nargs="*", metavar="stage", help=f"default: all; one of {', '.join(sorted(STAGE_FUNCTIONS))}")
    try:
        args = parser.parse_args()
        stages = args.stages or ["all"]
        unknown = [st for st in stages if st not in STAGE_FUNCTIONS]
        if unknown:
            parser.error(f"unknown stages {unknown}")
    except SystemExit as exc:
        if exc.code in (None, 0):
            logger.info("clean exit (code %s)", exc.code)
        else:
            logger.exception("invalid command line")
        raise
    build_log = None
    try:
        OPT = Options(wheels=args.wheels.resolve(), python_optimize=args.python_optimize, bucket=args.bucket)
        assert re.fullmatch(r"[a-z0-9][a-z0-9._-]*", OPT.name), f"--wheels directory name {OPT.name!r} must be usable in image names (lowercase)"
        os.chdir(ROOT)
        start = time.monotonic()
        for d in (ROOT / "src", OPT.wheels / "musllinux", ROOT / "cache/sdists"):
            d.mkdir(parents=True, exist_ok=True)
        # Attach before versions(): a failing clone/patch (or anything else in
        # startup) must land in build.log, not just on the console. Attached
        # only after the mkdirs the handler itself needs, so a failing mkdir
        # still can't leak it (see
        # test_main_mkdir_failure_final_traceback_no_handler_leak).
        # Every run also logs to log/build.log (appended; a header line separates runs).
        (ROOT / "log").mkdir(parents=True, exist_ok=True)
        build_log = logging.FileHandler(ROOT / "log" / "build.log", mode="a")
        build_log.setFormatter(make_log_formatter())
        logging.getLogger().addHandler(build_log)
        v = versions(os.environ.get("HA_VERSION", DEFAULT_HA_VERSION))
        v.tmp.mkdir(parents=True, exist_ok=True)
        v.logs.mkdir(parents=True, exist_ok=True)
        logger.info("%s", v)
        logger.info("=== run: %s (HA_VERSION=%s wheels=%s) ===", shlex.join(sys.argv), v.ha, OPT.name)
        for stage in stages:
            handler = logging.FileHandler(v.logs / f"{stage}.log", mode="w")
            handler.setFormatter(make_log_formatter())
            logging.getLogger().addHandler(handler)
            try:
                run_timed(stage, v, STAGE_FUNCTIONS[stage])
            finally:
                logging.getLogger().removeHandler(handler)
                handler.close()
    except SystemExit as exc:
        if exc.code in (None, 0):
            logger.info("clean exit (code %s)", exc.code)
        else:
            logger.exception("build failed (exit %s)", exc.code)
        raise
    except BaseException:
        logger.exception("build failed")
        raise
    else:
        logger.info("build succeeded elapsed %.1f s", time.monotonic() - start)
    finally:
        # Never leak the run handler: setup/startup failures raise with it
        # unattached (None), stage failures with it attached.
        if build_log is not None:
            logging.getLogger().removeHandler(build_log)
            build_log.close()


if __name__ == "__main__":
    main()
