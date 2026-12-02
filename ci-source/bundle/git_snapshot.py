"""Restore the authenticated one-commit bundle, without receiving Git config."""

import hashlib
import hmac
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory

MAX_BUNDLE = 640 * 1024**2


def _git(root, *args, read=False):
    # Ignore runner-wide Git overrides. The repository itself is initialized here.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_LFS_SKIP_SMUDGE="1")
    command = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.longpaths=true", *args]
    try:
        result = subprocess.run(command, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE if read else subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=300, check=True)
    except (subprocess.SubprocessError, OSError):
        raise ValueError("git snapshot validation failed") from None
    return result.stdout if read else None


def restore_checkout(bundle, destination, *, commit, tree, digest):
    """Return a detached checkout only when the sealed manifest and Git both agree.

    The caller must authenticate the manifest for this particular Worker before
    calling this function. No bundle contents are executed or fetched remotely.
    """
    for value, length in ((commit, 40), (tree, 40), (digest, 64)):
        if type(value) is not str or not re.fullmatch(f"[a-f0-9]{{{length}}}", value):
            raise ValueError("invalid snapshot manifest")
    destination = Path(destination).absolute()
    if os.path.lexists(destination):
        raise ValueError("snapshot destination exists")
    with TemporaryDirectory(prefix=".git-snapshot-", dir=destination.parent) as stage:
        stage = Path(stage)
        snapshot = stage / "source.bundle"
        hashed = hashlib.sha256()
        size = 0
        with Path(bundle).open("rb") as source, snapshot.open("xb") as frozen:
            while chunk := source.read(1024**2):
                size += len(chunk)
                if size > MAX_BUNDLE:
                    raise ValueError("snapshot size exceeded")
                hashed.update(chunk)
                frozen.write(chunk)
        if not size or not hmac.compare_digest(hashed.hexdigest(), digest):
            raise ValueError("snapshot digest mismatch")

        work = stage / "checkout"
        work.mkdir()
        # An empty template and fresh configuration omit received hooks, filters
        # and remotes. Do not initialize submodules using repository contents.
        _git(work, "init", "--quiet", "--template=", "--object-format=sha1")
        if _git(work, "bundle", "list-heads", str(snapshot), read=True).splitlines() != [
                f"{commit} HEAD".encode("ascii")]:
            raise ValueError("unexpected snapshot refs")
        _git(work, "bundle", "verify", str(snapshot))
        _git(work, "bundle", "unbundle", str(snapshot))
        (work / ".git/shallow").write_bytes((commit + "\n").encode("ascii"))
        if _git(work, "rev-parse", f"{commit}^{{tree}}", read=True).strip() != tree.encode("ascii"):
            raise ValueError("unexpected snapshot tree")
        if any(row.startswith(b"160000 ") for row in
               _git(work, "ls-tree", "-r", "-z", commit, read=True).split(b"\0")):
            raise ValueError("unverified snapshot submodules")
        _git(work, "fsck", "--strict", "--no-reflogs", commit)
        _git(work, "checkout", "--quiet", "--detach", commit, "--")
        if (_git(work, "rev-parse", "HEAD", read=True).strip() != commit.encode("ascii")
                or _git(work, "status", "--porcelain", read=True)):
            raise ValueError("unexpected materialized checkout")
        work.rename(destination)
    return destination

def cleanup_source_stage(root):
    """Remove a dedicated source stage containing its 'checkout' subdir."""
    root = Path(root).absolute()
    def remove_readonly_pack(remove, path, error):
        file = Path(path)
        # Git for Windows marks generated pack/index files readonly. Never
        # change permissions on links, product paths, or unrelated failures.
        try:
            file.relative_to(root / "checkout" / ".git" / "objects" / "pack")
        except ValueError:
            raise error[1] from None
        mode = file.lstat().st_mode
        if not isinstance(error[1], PermissionError) or not stat.S_ISREG(mode) or mode & stat.S_IWRITE:
            raise error[1]
        file.chmod(mode | stat.S_IWRITE)
        remove(path)

    if root.exists():
        shutil.rmtree(root, onerror=remove_readonly_pack)
    if os.path.lexists(root):
        raise ValueError("source proof working directory remains")


