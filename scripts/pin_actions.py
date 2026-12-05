#!/usr/bin/env python3
"""Pin every third-party GitHub Action in a repo's .github folder to a full commit SHA, keeping the tag as a comment.

A tag such as `actions/checkout@v4` can be moved by whoever controls that repository; a 40-character commit cannot. Our own actions and reusable
workflows (zepruv/...) stay on @main on purpose: they are reviewed here and must update everywhere at once. Needs the `gh` CLI (for the lookups).

    pin_actions.py [repo-dir ...]          rewrite in place, print what changed
    pin_actions.py --check [repo-dir ...]  exit 1 if anything is unpinned (no changes)
"""
from __future__ import annotations

import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

USES = re.compile(r"(?P<pre>uses:\s*)(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)@(?P<ref>[^\s#]+)(?P<comment>[ \t]*#[^\n]*)?")
SHA = re.compile(r"^[0-9a-f]{40}$")


def third_party(repo: str, ref: str) -> bool:
    return not repo.lower().startswith("zepruv/") and not SHA.match(ref)


@lru_cache(maxsize=None)
def resolve(repo: str, ref: str) -> str:
    owner_repo = "/".join(repo.split("/")[:2])   # actions/cache/save@v4 -> actions/cache
    out = subprocess.run(["gh", "api", f"repos/{owner_repo}/commits/{ref}", "-q", ".sha"], capture_output=True, text=True)
    sha = out.stdout.strip()
    if out.returncode != 0 or not SHA.match(sha):
        raise SystemExit(f"cannot resolve {repo}@{ref}: {out.stderr.strip() or sha}")
    return sha


def files(root: Path):
    gh = root / ".github"
    return sorted(p for p in gh.rglob("*") if p.suffix in (".yml", ".yaml") and p.is_file()) if gh.is_dir() else []


def main(argv: list[str]) -> int:
    check = "--check" in argv
    roots = [Path(a) for a in argv if a != "--check"] or [Path(".")]
    unpinned = 0
    for root in roots:
        for path in files(root):
            text = path.read_text()

            def repl(m: re.Match) -> str:
                nonlocal unpinned
                repo, ref = m.group("repo"), m.group("ref")
                if not third_party(repo, ref):
                    return m.group(0)
                unpinned += 1
                if check:
                    print(f"unpinned: {path}: {repo}@{ref}")
                    return m.group(0)
                return f"{m.group('pre')}{repo}@{resolve(repo, ref)} # {ref}"

            new = USES.sub(repl, text)
            if new != text and not check:
                path.write_text(new)
                print(f"pinned: {path}")
    if check and unpinned:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
