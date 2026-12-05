"""Offline tests for check_dependency_age.py (no registry calls; git runs on a throw-away repo)."""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_dependency_age as cda  # noqa: E402

NOW = dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.timezone.utc)


def lock(**pkgs):
    packages = {"": {"name": "app"}}
    for name, version in pkgs.items():
        name = name.replace("__", "/").replace("_", "-")
        packages[f"node_modules/{name}"] = {"version": version, "resolved": f"https://registry.npmjs.org/{name}/-/x-{version}.tgz"}
    return json.dumps({"lockfileVersion": 3, "packages": packages})


class Parsing(unittest.TestCase):
    def test_npm_lockfile_v3_keeps_registry_packages_only(self):
        data = json.loads(lock(keyv="5.6.0", flat_cache="6.1.23"))
        data["packages"]["node_modules/from-git"] = {"version": "1.0.0", "resolved": "git+ssh://git@github.com/x/y.git#abc"}
        data["packages"]["node_modules/local"] = {"link": True, "resolved": "../local"}
        data["packages"]["node_modules/a/node_modules/@scope/b"] = {"version": "2.0.0", "resolved": "https://registry.npmjs.org/@scope/b/-/b-2.0.0.tgz"}
        got = cda.npm_versions(json.dumps(data))
        self.assertEqual(got, {("npm", "keyv", "5.6.0"), ("npm", "flat-cache", "6.1.23"), ("npm", "@scope/b", "2.0.0")})

    def test_requirements_exact_pins_only_and_names_normalised(self):
        text = "livekit-agents==1.8.10\nPyYAML>=6\nfoo_bar.baz==2.0  # comment\n# x==1\nuvicorn[standard]==0.40.0\n-r other.txt\n"
        self.assertEqual(cda.pip_versions(text), {("pypi", "livekit-agents", "1.8.10"), ("pypi", "foo-bar-baz", "2.0"), ("pypi", "uvicorn", "0.40.0")})

    def test_bad_or_missing_text_is_empty(self):
        self.assertEqual(cda.npm_versions("not json"), set())
        self.assertEqual(cda.npm_versions(None), set())


class Check(unittest.TestCase):
    def lookup(self, ages):
        return lambda pkg: None if ages[pkg[1]] is None else NOW - dt.timedelta(days=ages[pkg[1]])

    def test_young_versions_fail_old_ones_pass(self):
        pkgs = {("npm", "keyv", "9.9.9"), ("npm", "react", "19.0.0")}
        problems, _ = cda.check(pkgs, 7, NOW, {}, self.lookup({"keyv": 0.2, "react": 40}))
        self.assertEqual(len(problems), 1)
        self.assertIn("keyv@9.9.9", problems[0])

    def test_unknown_date_and_registry_errors_fail(self):
        def broken(pkg):
            raise OSError("registry down")
        self.assertEqual(len(cda.check({("npm", "x", "1.0.0")}, 7, NOW, {}, self.lookup({"x": None}))[0]), 1)
        problems, _ = cda.check({("npm", "x", "1.0.0")}, 7, NOW, {}, broken)
        self.assertIn("OSError", problems[0])

    def test_allow_list_lets_an_urgent_fix_through_until_it_expires(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".dependency-age-allow").write_text(
                "keyv@9.9.9  2026-12-12  CVE-2026-1 fix published today\nold@1.0.0 2026-11-01 expired\nbad-line\n")
            allow = cda.allowed(Path(d), NOW.date())
        self.assertEqual(set(allow), {"keyv@9.9.9"})
        problems, notes = cda.check({("npm", "keyv", "9.9.9")}, 7, NOW, allow, self.lookup({"keyv": 0.1}))
        self.assertEqual(problems, [])
        self.assertIn("CVE-2026-1", notes[0])


class GitDiff(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        for cmd in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            subprocess.run(["git", *cmd], cwd=self.root, check=True)

    def tearDown(self):
        self.dir.cleanup()

    def commit(self, files):
        for name, text in files.items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qm", "x"], cwd=self.root, check=True)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()

    def test_only_versions_new_in_the_change_are_checked(self):
        base = self.commit({"package-lock.json": lock(keyv="5.6.0", react="19.0.0"), "agent/requirements.txt": "httpx==0.28.1\n"})
        head = self.commit({"package-lock.json": lock(keyv="5.7.0", react="19.0.0"), "agent/requirements.txt": "httpx==0.28.1\nnew-lib==1.0\n", "README.md": "x"})
        self.assertEqual(cda.added_packages(base, head, self.root), {("npm", "keyv", "5.7.0"), ("pypi", "new-lib", "1.0")})

    def test_no_lockfile_change_means_nothing_to_check(self):
        base = self.commit({"package-lock.json": lock(keyv="5.6.0")})
        head = self.commit({"src.js": "x"})
        self.assertEqual(cda.added_packages(base, head, self.root), set())

    def test_without_a_base_everything_in_the_tree_is_new(self):
        head = self.commit({"package-lock.json": lock(keyv="5.6.0")})
        self.assertEqual(cda.added_packages(None, head, self.root), {("npm", "keyv", "5.6.0")})

    def test_main_without_a_known_base_commit_skips(self):
        self.commit({"package-lock.json": lock(keyv="5.6.0")})
        with unittest.mock.patch.object(cda, "check") as chk:
            rc = cda.main(["--base", "0" * 40, "--head", "HEAD", "--root", str(self.root)])
        self.assertEqual(rc, 0)
        chk.assert_not_called()

    def test_main_fails_on_a_young_version_added_by_the_change(self):
        base = self.commit({"package-lock.json": lock(keyv="5.6.0")})
        self.commit({"package-lock.json": lock(keyv="5.7.0")})
        young = lambda pkg: dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)
        with unittest.mock.patch.object(cda, "published_at", side_effect=young):
            rc = cda.main(["--base", base, "--head", "HEAD", "--root", str(self.root)])
        self.assertEqual(rc, 1)


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
