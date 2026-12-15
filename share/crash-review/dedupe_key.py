#!/usr/bin/env python3
"""Shared crash dedupe key for crash-review (schema 1).

    dedupe_key.py SERVICE EXIT_OR_EXCEPTION [TOP_FRAME]
    from dedupe_key import dedupe_key, top_frame

TOP_FRAME is "file:function" of the innermost traceback frame inside the repo;
top_frame() pulls it from a Python traceback text.
"""
import hashlib
import re
import sys

_FRAME = re.compile(r'File "([^"]+)", line \d+, in (\S+)')


def _clean(s: str) -> str:
    s = re.sub(r"0x[0-9a-fA-F]+|\b\d{4,}\b|:\d+\b", "", s or "")  # addresses, PIDs, :line numbers
    s = re.sub(r"/tmp/\S+|/proc/\S+", "", s)               # temp paths
    return s.strip()


def top_frame(traceback_text: str, repo_root: str) -> str:
    """Innermost frame whose file is under repo_root, as repo-relative file:function."""
    root = repo_root.rstrip("/") + "/"
    vendored = ("/.venv/", "/venv/", "/site-packages/", "/node_modules/", "/dist-packages/")
    hits = [(f[len(root):], fn) for f, fn in _FRAME.findall(traceback_text or "")
            if f.startswith(root) and not any(v in f for v in vendored)]  # the repo's own code, not its deps
    return f"{hits[-1][0]}:{hits[-1][1]}" if hits else ""


def dedupe_key(service: str, exit_or_exc: str, frame: str = "") -> str:
    raw = "|".join(_clean(x) for x in (service, exit_or_exc, frame))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    print(dedupe_key(*sys.argv[1:]))
