"""Offline integration tests: all repositories are owned temporary fixtures."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("sync_upstream", Path(__file__).parents[1] / "sync_upstream.py")
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sync-upstream-tests-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.upstream = self.init("upstream")
        self.lines = ["original line %02d\n" % i for i in range(36)]
        self.package = {"name": "upstream-plugin", "version": "1.0.0", "dependencies": {"example": "1.0.0"}}
        self.baseline = self.commit(self.upstream, {
            "index.js": "".join(self.lines), "client.js": "original client\n",
            "package.json": json.dumps(self.package) + "\n"})
        # The private fork intentionally has no shared history with upstream.
        self.source = self.init("fork")
        local_lines = list(self.lines)
        local_lines[2] = "local Leader inheritance\n"
        self.state = {"repository": sync.UPSTREAM, "branch": "main", "commit": self.baseline}
        self.base = self.commit(self.source, {
            "index.js": "".join(local_lines), "client.js": "original client\n",
            "package.json": '{"name":"@local/leader-handoff","private":true}\n',
            sync.STATE: json.dumps(self.state) + "\n"})
        self.remote = self.root / "origin.git"
        sync.git(self.source, "init", "--bare", str(self.remote))
        sync.git(self.source, "remote", "add", "origin", str(self.remote))
        sync.git(self.source, "push", "origin", "main")
        self.output = self.root / "output"

    def init(self, name):
        repo = self.root / name
        repo.mkdir()
        sync.git(repo, "init", "-b", "main")
        sync.git(repo, "config", "user.name", "Sync Test")
        sync.git(repo, "config", "user.email", "sync-test@example.invalid")
        sync.git(repo, "config", "core.autocrlf", "false")
        sync.git(repo, "config", "commit.gpgsign", "false")
        return repo

    def commit(self, repo, files):
        for name, content in files.items():
            target = repo / name
            self.assertTrue(target.resolve().is_relative_to(self.root))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        sync.git(repo, "add", "--all")
        sync.git(repo, "commit", "-m", "fixture change")
        return sync.text(repo, "rev-parse", "HEAD")

    def prepare(self, upstream=None):
        before = (sync.text(self.source, "rev-parse", "HEAD"), (self.source / "index.js").read_bytes())
        report = sync.prepare(self.source, self.output, str(upstream or self.upstream))
        self.assertEqual(before, (sync.text(self.source, "rev-parse", "HEAD"), (self.source / "index.js").read_bytes()))
        self.assertEqual(sync.text(self.source, "status", "--porcelain"), "")
        return report

    def remote_head(self):
        return sync.text(self.remote, "rev-parse", "refs/heads/main")

    def test_no_changes_is_noop(self):
        report = self.prepare()
        self.assertEqual(report["status"], "unchanged")
        self.assertFalse((self.output / "candidate.bundle").exists())
        sync.publish(self.source, self.output)
        self.assertEqual(self.remote_head(), self.base)

    def test_nonconflicting_changes_preserve_local_patch_publish_and_repeat(self):
        lines = list(self.lines)
        lines[29] = "upstream fix\n"
        self.commit(self.upstream, {"index.js": "".join(lines)})
        tip = self.commit(self.upstream, {"client.js": "upstream client\n"})
        report = self.prepare()
        self.assertEqual(len(report["applied"]), 2)
        candidate = self.output / "candidate"
        self.assertIn("local Leader inheritance", (candidate / "index.js").read_text())
        self.assertIn("upstream fix", (candidate / "index.js").read_text())
        self.assertEqual(sync.read_state(candidate)["commit"], tip)
        sync.publish(self.source, self.output)
        self.assertEqual(self.remote_head(), report["head"])
        next_source = self.root / "next-run"
        sync.git(self.source, "clone", "--branch", "main", str(self.remote), str(next_source))
        repeated = sync.prepare(next_source, self.root / "repeat", str(self.upstream))
        self.assertEqual(repeated["status"], "unchanged")

    def test_safe_prefix_is_published_but_conflict_and_later_commit_are_not(self):
        safe = self.commit(self.upstream, {"client.js": "safe client\n"})
        lines = list(self.lines)
        lines[2] = "upstream overrides local contract\n"
        conflict = self.commit(self.upstream, {"index.js": "".join(lines)})
        self.commit(self.upstream, {"client.js": "depends on conflict\n"})
        report = self.prepare()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["cursor"], safe)
        self.assertEqual(report["blocked"]["commit"], conflict)
        self.assertEqual((self.output / "candidate/client.js").read_text(), "safe client\n")
        self.assertEqual(sync.text(self.output / "candidate", "status", "--porcelain"), "")
        sync.publish(self.source, self.output)
        self.assertEqual(self.remote_head(), report["head"])

    def test_first_conflict_publishes_nothing(self):
        lines = list(self.lines)
        lines[2] = "conflicting edit\n"
        self.commit(self.upstream, {"index.js": "".join(lines)})
        report = self.prepare()
        self.assertEqual(report["applied"], [])
        sync.publish(self.source, self.output)
        self.assertEqual(self.remote_head(), self.base)

    def test_dependency_change_blocks_entire_commit(self):
        package = dict(self.package, dependencies={"example": "2.0.0"})
        self.commit(self.upstream, {"package.json": json.dumps(package), "client.js": "must not apply\n"})
        report = self.prepare()
        self.assertEqual(report["blocked"]["paths"], ["package.json"])
        self.assertEqual((self.output / "candidate/client.js").read_text(), "original client\n")

    def test_workflow_change_requires_manual_review(self):
        self.commit(self.upstream, {".github/workflows/untrusted.yml": "untrusted workflow\n"})
        self.assertEqual(self.prepare()["status"], "blocked")

    def test_version_and_release_notes_advance_cursor_without_overwriting_local_package(self):
        package = dict(self.package, version="1.0.1")
        tip = self.commit(self.upstream, {"package.json": json.dumps(package), "docs/release.md": "note\n"})
        report = self.prepare()
        self.assertEqual(report["cursor"], tip)
        self.assertEqual(len(report["applied"][0]["ignored"]), 2)
        self.assertEqual(json.loads((self.output / "candidate/package.json").read_text())["name"], "@local/leader-handoff")
        self.assertFalse((self.output / "candidate/docs/release.md").exists())

    def test_binary_asset_is_preserved(self):
        asset = b"\x89PNG\r\n\x1a\n\x00\xfffixture"
        self.commit(self.upstream, {"assets/screenshots/new.png": asset})
        self.assertEqual(self.prepare()["status"], "updated")
        self.assertEqual((self.output / "candidate/assets/screenshots/new.png").read_bytes(), asset)

    def test_executable_or_symlink_modes_are_blocked(self):
        sync.git(self.upstream, "update-index", "--chmod=+x", "index.js")
        sync.git(self.upstream, "commit", "-m", "unsafe executable mode")
        self.assertIn("Unsafe file mode", self.prepare()["blocked"]["reason"])

    def test_rewritten_upstream_history_is_blocked(self):
        other = self.init("rewritten")
        self.commit(other, {"client.js": "unrelated new history\n"})
        self.assertIn("history diverged", self.prepare(other)["blocked"]["reason"])

    def test_dirty_source_and_existing_output_are_rejected(self):
        (self.source / "client.js").write_text("local uncommitted work\n")
        with self.assertRaisesRegex(ValueError, "Commit tracked"):
            sync.prepare(self.source, self.output, str(self.upstream))
        self.assertFalse(self.output.exists())
        self.output.mkdir()
        with self.assertRaisesRegex(ValueError, "must not already exist"):
            sync.prepare(self.source, self.output, str(self.upstream))

    def test_remote_advancing_after_tests_is_not_overwritten(self):
        self.commit(self.upstream, {"client.js": "update\n"})
        self.prepare()
        concurrent = self.init("concurrent")
        concurrent_head = self.commit(concurrent, {"client.js": "somebody else's work\n"})
        sync.git(concurrent, "push", "--force", str(self.remote), "main")
        with self.assertRaisesRegex(ValueError, "main advanced"):
            sync.publish(self.source, self.output)
        self.assertEqual(self.remote_head(), concurrent_head)

    def test_permission_failure_is_propagated_without_changing_main(self):
        self.commit(self.upstream, {"client.js": "update\n"})
        self.prepare()
        real_git = sync.git

        def deny_push(repo, *args, **kwargs):
            if args[0] == "push":
                raise RuntimeError("permission denied")
            return real_git(repo, *args, **kwargs)

        with patch.object(sync, "git", side_effect=deny_push):
            with self.assertRaisesRegex(RuntimeError, "permission denied"):
                sync.publish(self.source, self.output)
        self.assertEqual(self.remote_head(), self.base)

    def test_tampered_tree_is_rejected(self):
        self.commit(self.upstream, {"client.js": "update\n"})
        report = self.prepare()
        report["tree"] = "0" * 40
        (self.output / "report.json").write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "tested tree"):
            sync.publish(self.source, self.output)
        self.assertEqual(self.remote_head(), self.base)

    def test_protected_paths_in_forged_bundle_are_rejected(self):
        self.commit(self.upstream, {"client.js": "update\n"})
        report = self.prepare()
        candidate = self.output / "candidate"
        report["head"] = self.commit(candidate, {"tools/attack.py": "must not publish\n"})
        report["tree"] = sync.text(candidate, "rev-parse", "HEAD^{tree}")
        # Replace only the test-owned bundle.
        bundle = self.output / "candidate.bundle"
        self.assertTrue(bundle.resolve().is_relative_to(self.root))
        bundle.unlink()
        sync.git(candidate, "bundle", "create", str(bundle), "refs/heads/sync-candidate", "^" + self.base)
        (self.output / "report.json").write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "protected paths"):
            sync.publish(self.source, self.output)
        self.assertEqual(self.remote_head(), self.base)


if __name__ == "__main__":
    unittest.main()
