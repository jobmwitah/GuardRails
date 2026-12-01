#!/usr/bin/env python3
"""Small, dependency-free editor for GuardRails' dotenv file.

The installer uses this instead of ``sed`` so values containing spaces, ``#``,
quotes, or ``$`` survive a round trip.  It intentionally implements only the
subset of dotenv syntax used by ``.env.example``: ``KEY=value``, optional
``export``, single/double quotes, and blank/comment lines.

Usage:
    envfile.py get FILE KEY [DEFAULT]
    envfile.py set FILE KEY          # value is read from stdin
    envfile.py delete FILE KEY
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SAFE_RE = re.compile(r"^[A-Za-z0-9_./:@,+%=?&~-]+$")


def parse_line(line: str) -> tuple[str, str] | None:
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    if text.startswith("export "):
        text = text[7:].lstrip()
    if "=" not in text:
        return None
    key, value = text.split("=", 1)
    key = key.strip()
    if not KEY_RE.match(key):
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        quote = value[0]
        value = value[1:-1]
        if quote == '"':
            value = value.replace('\\"', '"').replace("\\\\", "\\")
    else:
        # dotenv treats a hash preceded by whitespace as a comment.
        if " #" in value:
            value = value.split(" #", 1)[0].rstrip()
    return key, value


def read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []


def values(path: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in read_lines(path):
        parsed = parse_line(line)
        if parsed:
            found[parsed[0]] = parsed[1]
    return found


def quote(value: str) -> str:
    if value == "":
        return '""'
    if SAFE_RE.match(value) and not value.startswith("#"):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def write_lines(path: Path, lines: list[str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        old = path.stat()
    except FileNotFoundError:
        old = None

    fd, tmp_name = tempfile.mkstemp(prefix=".env.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines).rstrip() + "\n")
        os.chmod(tmp_name, 0o600)
        if old is not None and hasattr(os, "chown"):
            try:
                os.chown(tmp_name, old.st_uid, old.st_gid)
            except PermissionError:
                pass
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def set_value(path: Path, key: str, value: str) -> None:
    if not KEY_RE.match(key):
        raise SystemExit(f"invalid key: {key}")
    if any(ch in value for ch in "\r\n\x00"):
        raise SystemExit("value must be a single line")
    lines = read_lines(path)
    replacement = f"{key}={quote(value)}"
    output: list[str] = []
    replaced = False
    for line in lines:
        parsed = parse_line(line)
        if parsed and parsed[0] == key:
            if not replaced:
                output.append(replacement)
                replaced = True
            continue
        output.append(line)
    if not replaced:
        output.append(replacement)
    write_lines(path, output)


def delete_value(path: Path, key: str) -> None:
    lines = read_lines(path)
    output = []
    for line in lines:
        parsed = parse_line(line)
        if parsed and parsed[0] == key:
            continue
        output.append(line)
    write_lines(path, output)


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    action, path_text, key = argv[0], argv[1], argv[2]
    path = Path(path_text)
    if action == "get":
        value = values(path).get(key)
        if value is None:
            if len(argv) >= 4:
                print(argv[3])
                return 0
            return 1
        print(value)
        return 0
    if action == "set":
        value = sys.stdin.read()
        if value.endswith("\n"):
            value = value[:-1]
        if value.endswith("\r"):
            value = value[:-1]
        set_value(path, key, value)
        return 0
    if action == "delete":
        delete_value(path, key)
        return 0
    print(f"unknown action: {action}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
