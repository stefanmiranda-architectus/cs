"""The clean copy of a project that a sandbox is cloned from.

`sbx create --clone` mounts its source folder read-only inside the sandbox *in full*,
including untracked and gitignored files (.env, .git/config ...) and the whole object store.
So the sandbox is created from a copy that holds only git data (no working tree) and only
the objects reachable from the project's branches and tags: it is made with
`git clone --no-local` (which transfers reachable objects only, unlike `--local`, which
copies unreachable ones too: `git stash -u`'d files, add-then-reset blobs, amended-away
commits), kept in cs's cache dir and synced from the project on every launch.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

from . import config
from .gitutil import FETCH_ARGS, FETCH_FLAGS, GIT_DAEMON_FLAGS, current_branch, git

MIN_FREE_BYTES = 1 << 30  # refuse to fetch from a sandbox with less than 1 GiB free


class CopyError(RuntimeError):
    pass


def _inside(child: Path, parent: Path) -> bool:
    c, p = Path(os.path.realpath(child)), Path(os.path.realpath(parent))
    return c == p or p in c.parents


def _rmtree(path: Path) -> None:
    def fix(func, p):  # read-only files (git objects) on Windows
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=lambda func, p, _exc: fix(func, p))
    else:
        shutil.rmtree(path, onerror=lambda func, p, _exc: fix(func, p))


def _strictly_in_repos(copy: Path) -> bool:
    repos = config.repos_dir()
    return _inside(copy, repos) and Path(os.path.realpath(copy)) != Path(os.path.realpath(repos))


def delete(copy: Path, incomplete_ok: bool = False) -> None:
    """Delete a copy: only a directory strictly inside <cache>/repos that holds a .git
    (incomplete_ok: also one without, i.e. the leftover of a failed clone)."""
    if copy.is_symlink() or not copy.is_dir() or not _strictly_in_repos(copy):
        return
    if not (copy / ".git").exists() and not incomplete_ok:
        return
    _rmtree(copy)


def lock(copy: Path):
    """Per-copy lock (sync, fetch and delete must not interleave across cs runs)."""
    return config.file_lock(copy.parent / f".{copy.name}.lock", timeout=120.0, stale=3600.0)


def cgit(copy: Path, *args: str, flags=()):
    """git in the copy, never resolving to a repository above it."""
    return git(copy, *args, flags=flags, ceiling=copy.parent)


def _has_own_git(copy: Path) -> bool:
    return (copy / ".git").is_dir() and not (copy / ".git").is_symlink()


def _prune_unreachable(copy: Path) -> None:
    """Drop objects no ref reaches (e.g. left behind by a pruned/force-updated branch)."""
    r = cgit(copy, "fsck", "--unreachable", "--no-reflogs", "--connectivity-only", "--no-progress")
    if "unreachable" in (r.stdout or ""):
        cgit(copy, "reflog", "expire", "--expire=now", "--all")
        cgit(copy, "gc", "--prune=now", "--quiet")


def sync(project: Path, copy: Path | None = None) -> Path:
    """Create the copy if missing, then bring all branches and tags (and HEAD) up to date."""
    copy = copy or config.copy_path(project)
    if _inside(copy, project) or _inside(project, copy) or _inside(copy, config.CONFIG_DIR):
        raise CopyError(f"the cache directory {config.cache_dir()} must not be inside the project or the cs "
                        "config directory; set CS_CACHE_DIR to somewhere else")
    copy.parent.mkdir(parents=True, exist_ok=True)
    with lock(copy):
        return _sync_locked(project, copy)


def _sync_locked(project: Path, copy: Path) -> Path:
    if copy.exists() and not _has_own_git(copy):
        if copy.is_dir() and not copy.is_symlink() and _strictly_in_repos(copy) and not (copy / ".git").exists():
            delete(copy, incomplete_ok=True)  # clearly not a repo: debris of an interrupted clone
        else:
            raise CopyError(f"{copy} exists but is not a usable clean copy; remove it by hand")
    created = not copy.exists()
    if created:
        r = git(copy.parent, "clone", "--no-local", "--no-checkout", "--quiet", str(project), str(copy),
                flags=["-c", "core.logAllRefUpdates=false"])
        if r.returncode != 0:
            if copy.exists():  # we created it (it didn't exist before)
                delete(copy, incomplete_ok=True)
            raise CopyError(f"could not create the clean copy: {r.stderr.strip()}")
        cgit(copy, "config", "core.logAllRefUpdates", "false")
    elif cgit(copy, "rev-parse", "--git-dir").returncode != 0:
        raise CopyError(f"{copy} looks like a damaged git repository; not touching it. "
                        "Remove it by hand (cs recreates it) if you don't need it.")
    else:
        cgit(copy, "remote", "set-url", "origin", str(project))
        cgit(copy, "config", "core.logAllRefUpdates", "false")
    branch = current_branch(project)
    refspecs = ["+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"]  # never refs/stash
    if branch is None:
        refspecs.append("+HEAD:refs/cs/detached-head")  # make sure the detached commit's objects come along
    r = cgit(copy, "fetch", "--quiet", "--prune", "--update-head-ok", *FETCH_ARGS, "origin", *refspecs)
    if r.returncode != 0:
        raise CopyError(f"could not sync the clean copy from {project}: {r.stderr.strip()}")
    # remote-tracking refs the clone made would keep deleted branches' objects alive
    cgit(copy, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")  # a symref: delete it by itself
    for ref in cgit(copy, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/").stdout.split():
        cgit(copy, "update-ref", "-d", "--no-deref", ref)
    if branch is not None:
        cgit(copy, "update-ref", "-d", "refs/cs/detached-head")
        r = cgit(copy, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    else:
        sha = git(project, "rev-parse", "HEAD").stdout.strip()
        r = cgit(copy, "update-ref", "--no-deref", "HEAD", sha)
    if r.returncode != 0:
        raise CopyError(f"could not point the copy's HEAD at the project's: {r.stderr.strip()}")
    _prune_unreachable(copy)
    return copy


def check_free_space(*paths: Path) -> None:
    """Refuse to pull data from a sandbox when a disk is nearly full (the agent controls how
    much it sends). This is the only resource limit cs applies."""
    for p in paths:
        probe = p
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        free = shutil.disk_usage(probe).free
        if free < MIN_FREE_BYTES:
            raise CopyError(f"less than {MIN_FREE_BYTES >> 30} GiB free on the disk holding {p} "
                            f"({free >> 20} MiB); free some space before fetching from a sandbox")


def fetch_sandbox(project: Path, copy: Path, sandbox: str) -> list[str]:
    """Fetch the sandbox's branches into the copy, then into the project. Returns the
    fetched branch names (as 'sandbox-<name>/<branch>'). Raises CopyError."""
    remote = f"sandbox-{sandbox}"
    check_free_space(config.cache_dir(), project)
    with lock(copy):
        if cgit(copy, "remote", "get-url", remote).returncode != 0:
            raise CopyError(f"the copy has no remote '{remote}' (is the sandbox running?)")
        # hop 1: sandbox git daemon -> copy (the only place the git protocol is allowed)
        r = cgit(copy, "fetch", "--quiet", "--no-tags", *FETCH_ARGS, remote, flags=[*GIT_DAEMON_FLAGS, *FETCH_FLAGS])
        if r.returncode != 0:
            raise CopyError(f"fetch from {remote} failed: {r.stderr.strip()}")
        # hop 2: copy -> project (local files only)
        r = git(project, "fetch", "--quiet", "--no-tags", *FETCH_ARGS, str(copy),
                f"+refs/remotes/{remote}/*:refs/remotes/{remote}/*",
                f"+refs/sandboxes/{sandbox}/*:refs/sandboxes/{sandbox}/*", flags=FETCH_FLAGS)
        if r.returncode != 0:
            raise CopyError(f"could not bring the commits into {project}: {r.stderr.strip()}")
    prefix = "refs/remotes/"
    head = f"{prefix}{remote}/HEAD"  # only the symbolic ref; a branch may legitimately be named x/HEAD
    out = git(project, "for-each-ref", "--format=%(refname)", f"{prefix}{remote}/").stdout.splitlines()
    return [r[len(prefix):] for r in out if r != head]


def fetched_branches(project: Path) -> dict[str, dict[str, list[str]]]:
    """What `cs fetch` left in a project: {sandbox: {branch: [refs]}}. Each branch has up to two refs,
    refs/remotes/sandbox-<name>/<branch> and refs/sandboxes/<name>/<branch>. The symbolic
    refs/remotes/sandbox-<name>/HEAD is listed under the branch name "HEAD"."""
    out = git(project, "for-each-ref", "--format=%(refname)", "refs/remotes/", "refs/sandboxes/").stdout
    found: dict[str, dict[str, list[str]]] = {}
    for ref in out.splitlines():
        if ref.startswith("refs/remotes/sandbox-"):
            rest = ref[len("refs/remotes/sandbox-"):]
        elif ref.startswith("refs/sandboxes/"):
            rest = ref[len("refs/sandboxes/"):]
        else:
            continue
        name, sep, branch = rest.partition("/")
        # cs names every sandbox claude-<folder>[-hash]; leave any other `sandbox-*` remote alone
        if name.startswith("claude-") and sep and branch:
            found.setdefault(name, {}).setdefault(branch, []).append(ref)
    return found


def is_kept_elsewhere(project: Path, ref: str) -> bool:
    """Is every commit of ref also on one of your branches, tags or other remotes (origin ...)?
    Fetched sandbox refs themselves don't count. A squash or rebase merge on GitHub creates new
    commits, so such a branch counts as not merged."""
    r = git(project, "rev-list", "-n", "1", ref, "--not", "--exclude=sandbox-*", "--remotes",
            "--branches", "--tags")
    return r.returncode == 0 and not r.stdout.strip()


def delete_refs(project: Path, refs: list[str]) -> None:
    """Delete refs (symbolic ones themselves, not their targets). Raises CopyError."""
    for ref in refs:
        r = git(project, "update-ref", "--no-deref", "-d", ref)
        if r.returncode != 0:
            raise CopyError(f"could not delete {ref}: {r.stderr.strip()}")


def sandbox_heads(project: Path, sandbox: str) -> dict[str, str]:
    """The fetched branches of a sandbox in the project: {branch: commit} (without the symbolic HEAD)."""
    prefix = f"refs/remotes/sandbox-{sandbox}/"
    out = git(project, "for-each-ref", "--format=%(objectname) %(refname)", prefix).stdout
    heads = {}
    for line in out.splitlines():
        sha, _, ref = line.partition(" ")
        if ref.startswith(prefix) and ref != prefix + "HEAD":
            heads[ref[len(prefix):]] = sha
    return heads


def count_new(project: Path, rev: str, since: str | None = None) -> int | None:
    """Commits on rev that you don't have (not on your branches, tags or non-sandbox remotes such as
    origin), and that weren't already on `since` (the branch's previous commit). None if git can't
    tell (e.g. `since` was garbage-collected): retried without `since` first."""
    r = git(project, "rev-list", "--count", rev, "--not", *([since] if since else []),
            "--exclude=sandbox-*", "--remotes", "--branches", "--tags")
    if r.returncode == 0 and r.stdout.strip().isdigit():
        return int(r.stdout.strip())
    return count_new(project, rev) if since else None


def is_ancestor(project: Path, old: str, new: str) -> bool:
    return git(project, "merge-base", "--is-ancestor", old, new).returncode == 0


def count_between(project: Path, old: str, new: str) -> int | None:
    r = git(project, "rev-list", "--count", f"{old}..{new}")
    return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else None
