#!/usr/bin/env python3
"""Prepare an extracted curl-cffi sdist for an armv7 musl build (idempotent).

Usage: patch_sdist.py <sdist root>

1. Insert the armv7l/musl static entry into libs.json, which upstream lacks
   (without it, scripts/build.py:detect_arch raises "Unsupported arch" on
   armv7 Alpine before IMPERSONATE_BUILD_DIR is even consulted).
2. Link libstdc++ statically in the Linux static extra_link_args in
   scripts/build.py (`-Wl,-Bstatic -lstdc++ -Wl,-Bdynamic`). The merged
   libcurl-impersonate.a carries BoringSSL C++ objects whose libstdc++ symbols
   would otherwise stay undefined in the extension (import-time "symbol not
   found"); static linking keeps the wheel self-contained, like upstream's
   musl wheels (their zig path merges libc++). Note: bare
   `-static-libstdc++` alone is inert with gcc (it only switches the implicit
   libstdc++ that g++ adds; gcc never adds one), the explicit `-lstdc++`
   scoped by `-Bstatic`/`-Bdynamic` is what pulls in libstdc++.a.
"""

import json
import sys
from pathlib import Path

ENTRY = {
    "system": "Linux",
    "machine": "armv7l",
    "pointer_size": 32,
    "sysname": "linux",
    "link_type": "static",
    "libc": "musl",
    "obj_name": "libcurl-impersonate.a",
    "arch": "arm",
}

LINUX_STATIC_LINK = '''    elif system == "Linux":
        extra_link_args = [
            "-Wl,--whole-archive",
            static_libs[0],
            "-Wl,--no-whole-archive",
        ]'''

LINUX_STATIC_LINK_PATCHED = '''    elif system == "Linux":
        extra_link_args = [
            "-Wl,--whole-archive",
            static_libs[0],
            "-Wl,--no-whole-archive",
            # armv7 musl: the merged static archive carries BoringSSL C++.
            # -Bstatic scopes only libstdc++ (shared is the default); the
            # wheel stays self-contained instead of needing libstdc++.so.6.
            "-Wl,-Bstatic",
            "-lstdc++",
            "-Wl,-Bdynamic",
        ]'''


def patch_libs(path: Path) -> None:
    data = json.loads(path.read_text())
    if any(e.get("machine") == "armv7l" and e.get("libc") == "musl" for e in data):
        print(f"{path}: armv7l/musl entry already present")
        return
    data.append(ENTRY)
    path.write_text(json.dumps(data, indent=4) + "\n")
    print(f"{path}: added armv7l/musl static entry")


def patch_link(path: Path) -> None:
    text = path.read_text()
    if '"-lstdc++"' in text:
        print(f"{path}: static libstdc++ link already present")
        return
    assert text.count(LINUX_STATIC_LINK) == 1, f"{path}: Linux static link block not found exactly once"
    path.write_text(text.replace(LINUX_STATIC_LINK, LINUX_STATIC_LINK_PATCHED))
    print(f"{path}: added static libstdc++ to the Linux static link")


def main() -> None:
    root = Path(sys.argv[1])
    patch_libs(root / "libs.json")
    patch_link(root / "scripts/build.py")


if __name__ == "__main__":
    main()
