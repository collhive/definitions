"""No issue or PR numbers in the repository.

A `#123` in a README, a schema description or a comment points at a tracker the reader may
not be able to see. Say the reason instead. Scans every tracked text file.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# `#` plus 2-4 digits as a word; not an HTML entity (`&#8217;`).
TICKET = re.compile(r"(?<![&\w])#\d{2,4}\b")

# A hex colour such as `#555` or `#0008` is not a reference.
COLOUR = re.compile(r"#(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{3,8}\b|(?:[Cc]olou?r\s*[:=]\s*[\"']?)#\d{3,4}\b")

SELF = "tests/test_no_ticket_refs.py"
BINARY_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".woff", ".woff2", ".pdf", ".zip")


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout
    return [f for f in out.split("\n") if f and not f.endswith(BINARY_SUFFIXES)]


def test_no_ticket_references_in_tracked_files():
    found = []
    for rel in _tracked_files():
        if rel == SELF:
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for number, line in enumerate(text.split("\n"), 1):
            if TICKET.search(COLOUR.sub("", line)):
                found.append(f"{rel}:{number}: {line.strip()[:120]}")
    assert not found, (
        "Issue/PR numbers in the repository: write the reason instead of the number.\n"
        + "\n".join(found)
    )


def test_the_pattern_catches_the_shapes_it_is_for():
    for sample in ("see #123", "(issue #4567)", "PR #89 review"):
        assert TICKET.search(COLOUR.sub("", sample)), sample
    for sample in ("&#8217;", "#1", "x#123", "color: #555", "#abc123"):
        assert not TICKET.search(COLOUR.sub("", sample)), sample
