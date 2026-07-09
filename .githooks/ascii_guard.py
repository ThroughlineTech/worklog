#!/usr/bin/env python3
"""Pre-commit ASCII / control-char guard for the worklog repo.

Enforces docs/WORKFLOW.md's hard rule: every file this project tracks is plain
ASCII text (bytes 0x20-0x7E, plus tab / LF / CR). This exists specifically
because a NUL byte (codepoint 0) once slipped into
worklog/static/js/pages/timeline.js and passed review - git rendered the file
as binary and hid it from the diff, and the ASCII check in use at the time only
rejected codepoints >= 128, so a NUL (0) went straight through. NUL and every
other C0 control char, DEL (0x7F), and any byte >= 0x80 are rejected here so
that class of corruption can never land silently again.

Scans the STAGED (index) content of the files about to be committed - not the
working tree - so a partially-staged file is judged by exactly what will land
in history. Files declared binary via .gitattributes, or matching a known
binary extension, are skipped so real binaries (images, fonts) can still be
committed once declared.

Bypass, for a genuine one-off: `git commit --no-verify`. Prefer declaring a
real binary file in .gitattributes over bypassing the guard.
"""
from __future__ import annotations

import subprocess
import sys

ALLOWED_CONTROL = {0x09, 0x0A, 0x0D}  # tab, newline, carriage return
BINARY_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".bmp", ".pdf",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".zip", ".gz", ".tar", ".tgz", ".db", ".sqlite", ".sqlite3",
)
MAX_REPORTED = 40  # cap so an undeclared real-binary file cannot flood the terminal


def staged_paths():
    """Repo-relative paths added/copied/modified in the index (renames split into
    delete+add via --no-renames so the added side is content-checked)."""
    out = subprocess.run(
        ["git", "diff", "--cached", "--no-renames", "--diff-filter=ACM",
         "--name-only", "-z"],
        capture_output=True, check=True,
    ).stdout
    return [p.decode("utf-8", "surrogateescape") for p in out.split(b"\x00") if p]


def is_declared_binary(path):
    """True if .gitattributes marks this path `binary` (i.e. -text)."""
    r = subprocess.run(
        ["git", "check-attr", "binary", "--", path],
        capture_output=True, text=True,
    )
    return r.stdout.strip().endswith(": set")


def staged_blob(path):
    """Raw bytes of the index (staged) version of path."""
    return subprocess.run(
        ["git", "show", ":" + path], capture_output=True, check=True,
    ).stdout


def scan(path, blob):
    problems = []
    line = 1
    col = 0
    for b in blob:
        col += 1
        if b == 0x0A:  # newline is allowed and advances the line counter
            line += 1
            col = 0
            continue
        if (0x20 <= b <= 0x7E) or b in ALLOWED_CONTROL:
            continue
        if b == 0x00:
            what = "NUL byte (0x00)"
        elif b < 0x20 or b == 0x7F:
            what = "control char (0x%02x)" % b
        else:
            what = "non-ASCII byte (0x%02x)" % b
        problems.append("%s:%d:%d: %s" % (path, line, col, what))
        if len(problems) >= MAX_REPORTED:
            problems.append("%s: ... further violations suppressed" % path)
            break
    return problems


def main():
    all_problems = []
    for path in staged_paths():
        if path.lower().endswith(BINARY_EXTENSIONS) or is_declared_binary(path):
            continue
        try:
            blob = staged_blob(path)
        except subprocess.CalledProcessError:
            continue  # path left the index between listing and read
        all_problems.extend(scan(path, blob))

    if not all_problems:
        return 0

    sys.stderr.write(
        "pre-commit: ASCII guard rejected this commit "
        "(docs/WORKFLOW.md hard rule: tracked files are plain ASCII).\n"
    )
    for p in all_problems:
        sys.stderr.write("  " + p + "\n")
    sys.stderr.write(
        "\nFix the bytes listed above. For a genuine binary file, declare it "
        "binary in .gitattributes instead.\n"
        "Last-resort one-off bypass: git commit --no-verify\n"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
