import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest

from git_snapshot import cleanup_source_stage, restore_checkout


class GitSnapshotTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.git("init", "-q")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--allow-empty", "-qm", "parent")
        (self.source / "data.txt").write_bytes(b"product snapshot fixture\n")
        self.git("add", "data.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "test snapshot")
        self.commit = self.git("rev-parse", "HEAD")
        self.tree = self.git("rev-parse", "HEAD^{tree}")
        (self.source / ".git/shallow").write_bytes((self.commit + "\n").encode("ascii"))
        self.bundle = self.root / "source.bundle"
        self.git("bundle", "create", str(self.bundle), "HEAD")
        self.digest = hashlib.sha256(self.bundle.read_bytes()).hexdigest()

    def git(self, *args, root=None):
        return subprocess.check_output(["git", *args], cwd=root or self.source,
                                       stderr=subprocess.DEVNULL).decode("ascii").strip()

    def restore(self, **changes):
        return restore_checkout(self.bundle, self.root / "received",
                                **({"commit": self.commit, "tree": self.tree, "digest": self.digest} | changes))

    def test_exact_clean_checkout_without_history_or_remote(self):
        out = self.restore()
        self.assertEqual(self.git("rev-parse", "HEAD", root=out), self.commit)
        self.assertEqual(self.git("rev-list", "--count", "HEAD", root=out), "1")
        self.assertEqual(self.git("remote", root=out), "")
        self.assertEqual((out / "data.txt").read_bytes(), b"product snapshot fixture\n")

    def test_reject_and_clean_up_digest_commit_and_tree_mismatch(self):
        for field in ("digest", "commit", "tree"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.restore(**{field: "0" * (64 if field == "digest" else 40)})
            self.assertFalse((self.root / "received").exists())
            self.assertEqual(sorted(x.name for x in self.root.iterdir()), ["source", "source.bundle"])


class CleanupSourceStageTests(unittest.TestCase):
    def test_removes_readonly_git_pack_in_stage(self):
        import stat
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "stage"
            index = root / "checkout" / ".git" / "objects" / "pack" / "pack-test.idx"
            index.parent.mkdir(parents=True)
            index.write_bytes(b"test")
            index.chmod(stat.S_IREAD)
            cleanup_source_stage(root)
            self.assertFalse(root.exists())


if __name__ == "__main__":
    unittest.main()
