#!/usr/bin/env python3
"""Check the Git index, a commit tree, or generated files without printing matches."""

import argparse
import pathlib
import re
import subprocess
import sys
from collections.abc import Iterator

RULES = {
    "personal-path": r"/(?:Users|home)/[a-z][\w.-]+/",
    "contact-email": r"\b[\w.+-]+@(?:[\w-]+\.)+(?!test\b|example\b|invalid\b)[a-z]{2,}\b",
    "worker-host": r"\b[\w.-]+\.workers\.dev\b",
    "private-key": r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----",
    "credential-token": (
        r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|sk-ant-[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16})\b"
    ),
    "provider-account-id": r"(?<![\d.])\d{17,20}(?!\d|\.\d)",
    "yahoo-league-key": r"(?<!\d)\d{3}\.l\.\d{3,}\b",
    "yahoo-league-link": r"fantasysports\.yahoo\.com/f1/\d+\b",
    "deploy-resource": (
        r'"(?:database_id|preview_id|id)"\s*:\s*"[0-9a-f]{8}(?:-[0-9a-f-]{27}|[0-9a-f]{24})"'
    ),
    "credential-assignment": (
        r"(?im)^[ \t]*(?:export[ \t]+)?(?:FFB_)?"
        r"""(?:TRACKER_API_KEY|ANTHROPIC_API_KEY|CLOUDFLARE_API_TOKEN)[ \t]*=[ \t]*["']?"""
        r"""(?!["'$<\s])[^\s"'=]{16,}["']?(?=[ \t\r\n]|$)"""
    ),
}
EXAMPLES = {
    "provider-account-id": re.compile(
        r"(?<!\d)(?:10{16}(?:07|42)|20{18})(?!\d)|(?<=sha256:)[0-9a-f]{64}\b"
    ),
    "yahoo-league-key": re.compile(r"(?<!\d)(?:461\.l\.999999|470\.l\.99999[89])\b"),
    "deploy-resource": re.compile(r"\b0{32}\b|\b00000000-0000-0000-0000-000000000000\b"),
}
PATTERNS = {rule: re.compile(pattern, re.IGNORECASE) for rule, pattern in RULES.items()}


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def private_path(path: pathlib.PurePath) -> bool:
    return (
        any(
            part in {".private", "private", "exports", "snapshots", ".wrangler"}
            for part in path.parts
        )
        or path.name == ".env"
        or (path.name.startswith(".env.") and path.name != ".env.example")
        or path.name.startswith(".dev.vars")
        or path.name.startswith("wrangler.private.")
        or path.suffix in {".duckdb", ".sqlite", ".db"}
        or (
            "drafts" in path.parts[:-1]
            and path.suffix == ".json"
            and path.parts[-2:] != ("drafts", "example-2026.json")
        )
    )


def findings(name: str, data: bytes) -> list[str]:
    found = []
    if private_path(pathlib.PurePath(name)):
        found.append("private-file")
    text = data.decode("utf-8", errors="replace")
    for rule, pattern in PATTERNS.items():
        candidate = EXAMPLES[rule].sub("<example>", text) if rule in EXAMPLES else text
        if pattern.search(candidate):
            found.append(rule)
    return found


def generated_entries(paths: list[pathlib.Path]) -> Iterator[tuple[str, bytes]]:
    cwd = pathlib.Path.cwd().resolve()
    for path in paths:
        root = path.resolve()
        # Keep asset subdirectories without reporting an external checkout path.
        anchor = cwd if root.is_relative_to(cwd) and root != cwd else root.parent
        found = False
        for file in root.rglob("*") if root.is_dir() else [root]:
            if file.is_file() and not file.is_symlink():
                found = True
                yield file.relative_to(anchor).as_posix(), file.read_bytes()
        if not found:
            raise ValueError("A requested scan path is missing or contains no files.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--head", action="store_true", help="Scan the latest commit, not the index."
    )
    parser.add_argument(
        "paths", nargs="*", type=pathlib.Path, help="Scan generated files or directories instead."
    )
    args = parser.parse_args()
    if args.paths:
        entries = generated_entries(args.paths)
    else:
        names = (
            git("ls-tree", "-r", "--name-only", "-z", "HEAD")
            if args.head
            else git("ls-files", "-z", "--cached")
        )
        tree = "HEAD:" if args.head else ":"
        entries = (
            (name, git("cat-file", "blob", tree + name))
            for name in sorted(set(names.decode().split("\0")))
            if name
        )
    count = 0
    failed = False
    try:
        for name, data in entries:
            count += 1
            # Filenames are untrusted too; never emit control characters or a matching value.
            printable = (
                "<redacted path>" if findings("", name.encode()) or not name.isprintable() else name
            )
            for rule in findings(name, data):
                print(f"{printable}: {rule}", file=sys.stderr)
                failed = True
    except (OSError, ValueError):
        print("Privacy scan: a requested path is missing, empty or unreadable.", file=sys.stderr)
        return 1
    if not count:
        print("Privacy scan: no files to inspect.", file=sys.stderr)
        return 1
    print(f"Privacy scan: {count} files, {'blocked' if failed else 'clear'}.")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
