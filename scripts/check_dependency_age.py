#!/usr/bin/env python3
"""Dependency cool-down: fail when a change adds a package version that was published less than N days ago.

Why: the npm worms of 2026 (Mini Shai-Hulud in May, node-gyp in June, ChainDrop on 4 August) published poisoned versions of popular packages and were
pulled within hours to days. A version that has been public for a week has been looked at; one published this morning has not. This check works with any
npm or pip version (npm's own `min-release-age` needs npm 11.10+, and CI runs npm 10).

What it compares: the lockfiles that changed between BASE and HEAD (package-lock.json, requirements*.txt). Only versions that are NEW in this change are
checked, so an old lockfile never fails. Registry: npm (`time` of each version) and PyPI (upload time of the release's files).

An urgent fix (a security patch published today) is allowed with one line in `.dependency-age-allow` at the repo root:
    <name>@<version>  <expiry YYYY-MM-DD>  <reason>
An expired line no longer allows anything.

    check_dependency_age.py --base <sha> --head <sha> [--min-days 7] [--root .]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

Pkg = Tuple[str, str, str]   # (ecosystem, name, version)
ZERO = re.compile(r"^0+$")


# ---------------------------------------------------------------------------------------------------- reading lockfiles
def npm_versions(text: Optional[str]) -> Set[Pkg]:
    """Registry packages in a package-lock.json (v2/v3 `packages` map; v1 `dependencies`). Git, file and link entries are skipped."""
    if not text:
        return set()
    try:
        data = json.loads(text)
    except ValueError:
        return set()
    out: Set[Pkg] = set()
    for key, meta in (data.get("packages") or {}).items():
        if not key or not isinstance(meta, dict) or meta.get("link"):
            continue
        version, resolved = meta.get("version"), str(meta.get("resolved") or "")
        if not version or (resolved and "registry.npmjs.org" not in resolved and not resolved.startswith("https://registry.")):
            continue
        name = meta.get("name") or key.split("node_modules/")[-1]
        out.add(("npm", name, version))

    def walk(deps: dict) -> None:
        for name, meta in (deps or {}).items():
            if isinstance(meta, dict) and meta.get("version") and "registry" in str(meta.get("resolved", "registry")):
                out.add(("npm", name, meta["version"]))
                walk(meta.get("dependencies") or {})

    if not data.get("packages"):
        walk(data.get("dependencies") or {})
    return out


_PIN = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*([A-Za-z0-9._+!-]+)")


def pip_versions(text: Optional[str]) -> Set[Pkg]:
    """Exact pins (name==version) in a requirements file. Ranges are not pinned to a release, so there is nothing to date."""
    out: Set[Pkg] = set()
    for line in (text or "").splitlines():
        m = _PIN.match(line.split("#", 1)[0])
        if m:
            out.add(("pypi", re.sub(r"[-_.]+", "-", m.group(1)).lower(), m.group(2)))
    return out


def parse(path: str, text: Optional[str]) -> Set[Pkg]:
    return npm_versions(text) if path.endswith("package-lock.json") else pip_versions(text)


# ---------------------------------------------------------------------------------------------------- registries
def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "zepruv-ci-dependency-age"})
    with urllib.request.urlopen(req, timeout=20) as r:   # noqa: S310 - fixed https registry hosts
        return json.loads(r.read().decode("utf-8"))


def published_at(pkg: Pkg, get: Callable[[str], dict] = _get_json) -> Optional[dt.datetime]:
    eco, name, version = pkg
    if eco == "npm":
        data = get("https://registry.npmjs.org/" + urllib.parse.quote(name, safe="@"))
        stamp = (data.get("time") or {}).get(version)
    else:
        data = get(f"https://pypi.org/pypi/{urllib.parse.quote(name)}/{urllib.parse.quote(version)}/json")
        stamps = [u.get("upload_time_iso_8601") for u in data.get("urls") or [] if u.get("upload_time_iso_8601")]
        stamp = min(stamps) if stamps else None
    if not stamp:
        return None
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))


# ---------------------------------------------------------------------------------------------------- allow list
def allowed(root: Path, today: dt.date) -> Dict[str, str]:
    """name@version -> reason, for lines that have not expired."""
    path = root / ".dependency-age-allow"
    out: Dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        parts = line.split("#", 1)[0].split(None, 2)
        if len(parts) < 2:
            continue
        try:
            expiry = dt.date.fromisoformat(parts[1])
        except ValueError:
            continue
        if expiry >= today:
            out[parts[0]] = parts[2] if len(parts) > 2 else ""
    return out


# ---------------------------------------------------------------------------------------------------- git
def _git(*args: str, root: Path) -> Optional[str]:
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def changed_lockfiles(base: Optional[str], head: str, root: Path) -> List[str]:
    pattern = re.compile(r"(^|/)(package-lock\.json|requirements[^/]*\.txt)$")
    if base:
        names = _git("diff", "--name-only", base, head, root=root)
    else:   # first push of a branch or no base known: every lockfile in the tree counts as new
        names = _git("ls-tree", "-r", "--name-only", head, root=root)
    return [n for n in (names or "").splitlines() if pattern.search(n) and "node_modules/" not in n]


def added_packages(base: Optional[str], head: str, root: Path) -> Set[Pkg]:
    added: Set[Pkg] = set()
    for path in changed_lockfiles(base, head, root):
        new = parse(path, _git("show", f"{head}:{path}", root=root))
        old = parse(path, _git("show", f"{base}:{path}", root=root)) if base else set()
        added |= new - old
    return added


# ---------------------------------------------------------------------------------------------------- the check
def check(pkgs: Iterable[Pkg], min_days: int, now: dt.datetime, allow: Dict[str, str],
          lookup: Callable[[Pkg], Optional[dt.datetime]] = published_at) -> Tuple[List[str], List[str]]:
    """(problems, notes). A version younger than min_days, or one whose date cannot be read, is a problem unless allowed."""
    problems, notes = [], []
    for eco, name, version in sorted(pkgs):
        key = f"{name}@{version}"
        try:
            when = lookup((eco, name, version))
        except Exception as exc:   # noqa: BLE001 - a registry error is reported, never ignored
            when, err = None, f" ({type(exc).__name__})"
        else:
            err = ""
        if when is None:
            msg = f"{eco} {key}: publish date unknown{err}"
        else:
            age = (now - when).total_seconds() / 86400
            if age >= min_days:
                continue
            msg = f"{eco} {key}: published {when:%Y-%m-%d %H:%M} UTC, {age:.1f} days ago (minimum {min_days})"
        if key in allow:
            notes.append(f"allowed by .dependency-age-allow: {msg} -- {allow[key]}")
        else:
            problems.append(msg)
    return problems, notes


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", default="")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--min-days", type=int, default=7)
    ap.add_argument("--root", default=".")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    base = a.base if a.base and not ZERO.match(a.base) and _git("cat-file", "-e", f"{a.base}^{{commit}}", root=root) is not None else None

    if base is None:
        # first push of a branch, or a rewritten history: there is no "before" to compare with. Checking the whole lockfile would call the registry
        # for every package and fail on anything recent that was already reviewed elsewhere; the change itself is checked on its pull request.
        print("dependency-age: no base commit to compare with (first push or rewritten history), skipped")
        return 0
    pkgs = added_packages(base, a.head, root)
    if not pkgs:
        print("dependency-age: no new package versions in this change")
        return 0
    now = dt.datetime.now(dt.timezone.utc)
    problems, notes = check(pkgs, a.min_days, now, allowed(root, now.date()), lookup=published_at)
    for n in notes:
        print("NOTE  " + n)
    print(f"dependency-age: {len(pkgs)} new package version(s) checked, minimum age {a.min_days} days")
    if problems:
        for p in problems:
            print("FAIL  " + p)
        print("\nWait until the version is older, pin an older version, or (urgent security fix) add a line to .dependency-age-allow:\n"
              "    <name>@<version>  <expiry YYYY-MM-DD>  <reason>")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
