"""cs — run a coding agent (Claude Code or GitHub Copilot CLI) in a Docker Sandbox, one sandbox per project."""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

import typer
from typer.core import TyperGroup

from . import __version__, agents, config, exe, mounts, repocopy, sbx, scan as scanner, tools, envsecrets as secrets
from .gitutil import current_branch, git, has_commits, repo_root


class CsGroup(TyperGroup):
    """`cs .` / `cs <dir>` work like `cs open <dir>`: an unknown first token that is an
    existing directory is routed to the open command."""

    def resolve_command(self, ctx, args):
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            try:
                is_dir = Path(args[0]).expanduser().is_dir()
            except OSError:
                is_dir = False
            if is_dir:
                args = ["open", *args]
        return super().resolve_command(ctx, args)

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (config.ConfigError, sbx.SbxError, repocopy.CopyError) as e:
            typer.secho(f"error: {e}", fg="red", err=True)
            raise typer.Exit(1)


app = typer.Typer(
    cls=CsGroup,
    help="Run a coding agent (Claude Code or GitHub Copilot CLI) in Docker Sandboxes (sbx), one sandbox per project.\n\n"
         "Run `cs` (or `cs .`, `cs <dir>`) to start or re-attach the sandbox for a project.",
    no_args_is_help=False,
    add_completion=True,
    rich_markup_mode=None,
    pretty_exceptions_show_locals=False,
)
domain_app = typer.Typer(help="Manage network domains allowed for a project's sandbox.",
                         pretty_exceptions_show_locals=False)
app.add_typer(domain_app, name="domain")
secrets_app = typer.Typer(help="Manage secrets and environment variables for a project's sandbox.",
                          pretty_exceptions_show_locals=False)
app.add_typer(secrets_app, name="secrets")
mount_app = typer.Typer(help="Show gitignored project folders (e.g. test output) to the sandbox, read-only.",
                        pretty_exceptions_show_locals=False)
app.add_typer(mount_app, name="mount")
tools_app = typer.Typer(help="Add extra tools (a stack like dotnet, Debian packages, a team kit) to a project's sandbox.",
                        pretty_exceptions_show_locals=False)
app.add_typer(tools_app, name="tools")

AGENT_OPTION = typer.Option(None, "--agent", help="Coding agent for a NEW sandbox: claude or copilot "
                                                   "(default: `agent` in config.toml, else claude).")
PASSTHROUGH = {"allow_extra_args": True, "ignore_unknown_options": True}
HOST_SOURCE = "/run/sandbox/source"  # where sbx mounts the clone source (read-only) in clone mode
DOWNLOAD_ONLY_REGISTRIES = ("registry-1.docker.io", "registry.npmjs.org")


def die(msg: str, code: int = 1) -> None:
    typer.secho(f"error: {msg}", fg="red", err=True)
    raise typer.Exit(code)


def info(msg: str) -> None:
    typer.secho(msg, fg="cyan", err=True)


def warn(msg: str) -> None:
    typer.secho(f"warning: {msg}", fg="yellow", err=True)


def remote_name(sandbox: str) -> str:
    return f"sandbox-{sandbox}"


_PLAIN = re.compile(r"[A-Za-z0-9._/-]+")


def safe_text_lines(value: str) -> str:
    """safe_text per line, keeping line breaks and spaces readable (for error text that may carry
    git output from the sandbox)."""
    return "\n".join(" ".join(safe_text(w) for w in line.split(" ")) for line in value.splitlines())


def safe_text(value: str) -> str:
    """Printable form of agent-controlled text (branch names): anything outside
    [A-Za-z0-9._/-] (control characters, unicode look-alikes, bidi marks) is escaped."""
    out = []
    for ch in value:
        if _PLAIN.fullmatch(ch):
            out.append(ch)
        elif ord(ch) < 0x100:
            out.append(f"\\x{ord(ch):02x}")
        elif ord(ch) < 0x10000:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(f"\\U{ord(ch):08x}")
    return "".join(out)


def shell_quote(value: str, windows: bool | None = None) -> str:
    """Quote for pasting into a shell when needed: shlex.quote on POSIX, single quotes on
    Windows (PowerShell). Plain values like `topic/x` or `--name` are left as they are."""
    if (os.name == "nt") if windows is None else windows:
        # No @ (splatting) or , (array) — both mean something to PowerShell unquoted.
        if re.fullmatch(r"[A-Za-z0-9_./:=%+-]+", value):
            return value
        return "'" + value.replace("'", "''") + "'"
    return shlex.quote(value)


# ---- path safety and project resolution -----------------------------------------------

def check_project_path(path: Path) -> Path:
    path = path.expanduser().resolve()
    if "\n" in str(path) or "\r" in str(path):
        die("refusing a path that contains a newline")
    if not path.is_dir():
        die(f"{path} is not a directory")
    home = Path.home().resolve()
    cfg = config.CONFIG_DIR.resolve()
    if (path == Path(path.anchor) or path == home or path in home.parents
            or path == cfg or path in cfg.parents or cfg in path.parents):
        die(f"refusing to sandbox {path}: it is (or contains) a filesystem root, your home or the cs config directory")
    if ":" in str(path)[len(path.drive):]:
        die(f"{path} contains ':', which sbx treats as a mount separator; rename the folder")
    return path


def resolve_project(path: Path | str, require_repo: bool = False, offer_init: bool = False) -> Path:
    """Resolve a path to its repo root if it is inside a repo, otherwise to the path itself
    (which only --mount projects may be; pass require_repo=True for clone mode).
    offer_init: for a plain folder, offer `git init` (only where a new clone sandbox is created)."""
    p = Path(path).expanduser()
    if "\n" in str(p) or "\r" in str(p):
        die("refusing a path that contains a newline")
    if not p.is_dir():
        die(f"{p.resolve()} is not a directory")
    p = p.resolve()
    root = repo_root(p)
    if root is not None:
        p = root
    elif require_repo:
        check_project_path(p)
        if not offer_init or not _interactive() or not typer.confirm(
                f"{p} is not a git repository. The sandbox only gets committed work.\n"
                f"Initialise a git repository here?", default=True, err=True):
            die(f"{p} is not a git repository. Clone mode needs one:\n"
                f"  git -C {shell_quote(str(p))} init\n"
                f"or use `cs open --mount` to bind-mount it writable (less safe).")
        r = git(p, "init", "-q")
        if r.returncode != 0:
            die(f"git init failed: {r.stderr.strip()}")
        info(f"Initialised a git repository in {p}")
    return check_project_path(p)


def _interactive() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


# Files that usually hold secrets; templates like .env.example are fine to commit.
_SENSITIVE = (".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "id_rsa*",
              "id_ecdsa*", "id_ed25519*", "*.tfstate", "*.tfstate.*", "*.tfvars", "credentials*",
              "*credentials.json", "service-account*.json", ".npmrc", ".pypirc", ".netrc",
              "*secret*", "*.kubeconfig", "kubeconfig",
              ".git-credentials", ".htpasswd", "*.keystore", "*.tfvars.json", "serviceaccountkey*.json",
              "*token*", "*password*", "*.asc", "*.gpg", ".dockercfg", "*.ppk", "*.p8", ".boto",
              ".vault_pass*", "*.kdbx", "wp-config.php")
_SENSITIVE_DIRS = {"secret", "secrets", ".ssh", ".aws", ".gnupg", "private", ".docker"}
_TEMPLATE_MARKERS = re.compile(r"\.(example|sample|template|dist|tmpl)(\.|$)")
_BULKY_DIRS = {"node_modules", ".venv", "venv", "target", "dist", "build", "__pycache__"}
_BULKY_FILES = 1000


def _looks_sensitive(rel: str) -> bool:
    parts = rel.lower().replace("\\", "/").split("/")
    base = parts[-1]
    if _TEMPLATE_MARKERS.search(base):
        return False
    if any(d in _SENSITIVE_DIRS for d in parts[:-1]):
        return True
    return any(fnmatch.fnmatchcase(base, pat) for pat in _SENSITIVE)


def _to_commit(project: Path) -> list[str]:
    """Paths `git add -A` would stage (untracked and modified, minus .gitignore'd)."""
    r = git(project, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    out = []
    for entry in r.stdout.split("\0"):
        if len(entry) > 3:
            out.append(entry[3:])
    return out


def _gitignore_entry(rel: str) -> str:
    """An anchored .gitignore line matching exactly the file `rel`."""
    esc = "".join("\\" + c if c in "\\*?[]" else c for c in rel)
    if esc[:1] in ("#", "!"):
        esc = "\\" + esc
    stripped = esc.rstrip(" ")
    esc = stripped + "\\ " * (len(esc) - len(stripped))
    return "/" + esc


def _add_to_gitignore(project: Path, paths: list[str]) -> list[str]:
    """Append entries for `paths` to .gitignore; returns the paths that are now covered."""
    gi = project / ".gitignore"
    if gi.is_symlink():
        warn(".gitignore is a symlink; not writing through it. Add these to your ignore rules yourself.")
        return []
    ok, lines = [], []
    for f in paths:
        if "\n" in f or "\r" in f:
            warn(f"can't write a .gitignore entry for a name with a newline: {safe_text(f)}")
            continue
        lines.append(_gitignore_entry(f))
        ok.append(f)
    if not ok:
        return []
    needs_nl = False
    try:
        if gi.exists():
            with open(gi, "rb") as fh:
                data = fh.read()
            needs_nl = bool(data) and not data.endswith(b"\n")
        with open(gi, "ab") as fh:
            fh.write((b"\n" if needs_nl else b"") + "".join(l + "\n" for l in lines).encode("utf-8"))
    except (OSError, UnicodeEncodeError) as e:
        warn(f"could not update .gitignore: {e}")
        return []
    return ok


def offer_initial_commit(project: Path) -> None:
    """The repo has no commits: show what would be committed, catch likely secrets, and
    offer to make the first commit (clone mode needs one)."""
    manual = (f"{project} has no commits yet; clone mode needs at least one "
              f"(git -C {shell_quote(str(project))} commit --allow-empty -m 'Initial commit')")
    if not _interactive():
        die(manual)
    files = _to_commit(project)
    sensitive = [f for f in files if _looks_sensitive(f)]
    if sensitive:
        warn("these look like they hold secrets and aren't in .gitignore:")
        for f in sensitive:
            typer.echo(f"  {safe_text(f)}", err=True)
        if typer.confirm("Add them to .gitignore (recommended)?", default=True, err=True):
            done = _add_to_gitignore(project, sensitive)
            if done:
                # .gitignore doesn't affect files that are already staged
                git(project, "--literal-pathspecs", "rm", "-r", "--cached", "-q", "--ignore-unmatch",
                    "--", *done)
                info(f"Added {len(done)} entr{'y' if len(done) == 1 else 'ies'} to .gitignore")
            files = _to_commit(project)
    typer.echo(f"\n{project} has no commits yet, and the sandbox only gets committed work.", err=True)
    if files:
        typer.echo(f"An initial commit would include {len(files)} file(s):", err=True)
        for f in files[:30]:
            typer.echo(f"  {safe_text(f)}" + ("   <- looks sensitive" if _looks_sensitive(f) else ""), err=True)
        if len(files) > 30:
            typer.echo(f"  ... and {len(files) - 30} more", err=True)
        bulky = sorted({p for f in files for p in f.split("/")[:-1] if p in _BULKY_DIRS})
        if bulky or len(files) > _BULKY_FILES:
            what = (", ".join(f"{b}/" for b in bulky) if bulky else f"{len(files)} files")
            warn(f"the commit would include a lot of generated content ({what}); "
                 "consider adding it to .gitignore first")
    else:
        typer.echo("There are no files yet; an empty initial commit would be made.", err=True)
    typer.echo("The secret check is a heuristic by file name; it can miss secrets and can't see file "
               "contents. Git hooks (e.g. pre-commit secret scanners) don't run for this commit. cs scans "
               "the history with gitleaks before creating the sandbox.", err=True)
    if not typer.confirm("Create the initial commit now?", default=True, err=True):
        die(manual)
    risky = [f for f in _to_commit(project) if _looks_sensitive(f)]  # final guard
    if risky:
        warn("these still look sensitive and would be committed:")
        for f in risky:
            typer.echo(f"  {safe_text(f)}", err=True)
        if not typer.confirm("Commit these anyway?", default=False, err=True):
            die("not committing; add them to .gitignore (or `git rm --cached` them) and try again")
    for args in (("add", "-A"), ("commit", "-q", "--allow-empty", "-m", "Initial commit")):
        r = git(project, *args)
        if r.returncode != 0:
            msg = (r.stderr or r.stdout).strip()
            git(project, "reset", "-q")
            hint = ("\nSet your identity first: git config --global user.name 'Your Name' && "
                    "git config --global user.email you@example.com") if "identity" in msg.lower() or \
                "user.email" in msg or "user.name" in msg else ""
            die(f"git {args[0]} failed: {msg}{hint}\n(the index was restored; nothing is staged)")
    info("Created the initial commit.")


def _project(project: Path) -> tuple[Path, str]:
    path = resolve_project(project)
    return path, sbx.name_for(path)


def target(name_or_path: Optional[str]) -> tuple[str, Optional[Path]]:
    """Resolve an argument (sandbox name, path, or nothing = cwd) to (sandbox, project path)."""
    # An argument without a path separator (and not "." / "..") that names an existing
    # sandbox is that sandbox, even if a same-named directory is in the current folder;
    # write ./name for the directory.
    plain = (name_or_path and name_or_path not in {".", ".."} and not name_or_path.startswith("~")
             and not any(sep in name_or_path for sep in ("/", "\\", os.sep, os.altsep or "/")))
    if plain:
        box = sbx.get(name_or_path)
        if box:
            rec = config.sandbox_record(box.name)
            if rec:
                return box.name, Path(rec["project"])
            return box.name, (Path(box.workspaces[0]) if box.workspaces else None)
    if Path(name_or_path or ".").expanduser().is_dir():
        path = resolve_project(name_or_path or ".")
        return sbx.name_for(path), path
    die(f"'{name_or_path}' is neither a directory nor a sandbox")


def mode_of(name: str) -> str:
    """'clone' | 'mount' for sandboxes cs created, 'legacy' for ones it has no record of."""
    rec = config.sandbox_record(name)
    return rec.get("mode", "legacy") if rec else "legacy"


def agent_of(name: str) -> str:
    rec = config.sandbox_record(name)
    return rec["agent"] if rec else "claude"


def warn_legacy(name: str) -> None:
    warn(f"{name} was created by an older version of cs and is bound directly to your project folder, "
         "so the sandbox may see untracked files such as .env. cs won't sync or fetch it. "
         "Run `cs rebuild` to recreate it with a clean copy (fetch its commits first: "
         f"git fetch {remote_name(name)}).")


# ---- network domains --------------------------------------------------------------

def reconcile(scope: str, desired: list[str]) -> list[str]:
    """Make live rules in `scope` match `desired`, only touching rules cs itself added.
    Returns hosts in `desired` that are now live. Raises SbxError on failure; state is saved
    after each change so a partial failure doesn't lose track of what was added."""
    sandbox = scope.split(":", 1)[1] if scope.startswith("sandbox:") else None
    where = "all sandboxes" if not sandbox else sandbox
    recorded = list(config.load_state()["rules"].get(scope, []))
    live = sbx.allowed_in_scope(scope)

    def save() -> None:
        config.set_rules(scope, rec)

    rec = list(recorded)  # hosts cs added; updated and saved after every change
    for host in desired:
        if host not in live:
            sbx.allow(host, sandbox=sandbox)
            info(f"Allowed {host} ({where})")
            if host not in rec:
                rec.append(host)
            save()
    for host in sorted(set(recorded) - set(desired)):
        if host in live:
            sbx.disallow(host, sandbox=sandbox)
            info(f"Revoked {host} ({where})")
        rec.remove(host)
        save()
    return desired


def sync_domains(name: str, project: Path) -> None:
    try:
        reconcile("global", config.read_domains(config.BASELINE_FILE))
        reconcile(f"sandbox:{name}", config.read_domains(config.project_file(project)))
    except sbx.SbxError as e:
        warn(f"could not apply domain lists: {e}")


def ensure_registry_denies(name: str, project: Path) -> None:
    """Registries are download-only: no uploads (POST/PUT/PATCH/DELETE) to Docker Hub or npm.
    Fails closed: if a deny can't be applied and verified, cs stops before the agent runs."""
    for host in DOWNLOAD_ONLY_REGISTRIES:
        try:
            if sbx.deny_methods(host, name):
                info(f"Registry {host} is download-only for {name}")
        except sbx.SbxError as e:
            die(f"could not make {host} download-only for {name}: {e}\n"
                "Not starting the agent: without that rule it could publish to the registry. "
                f"Retry with `cs open {shell_quote(str(project))}`; "
                f"inspect the rules with `sbx policy ls {name}`.")


# ---- GitHub / sandbox git ---------------------------------------------------------------

_GITHUB_URL = re.compile(
    r"^(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
_URL_USERINFO = re.compile(r"^[a-z][a-z0-9+.-]*://[^/@\s]+@", re.IGNORECASE)


def remote_urls(path: Path) -> list[tuple[str, str]]:
    remotes = [r for r in git(path, "remote").stdout.split() if not r.startswith("sandbox-")]
    return [(r, git(path, "remote", "get-url", r).stdout.strip()) for r in sorted(remotes, key=lambda r: r != "origin")]


def github_repo(path: Path) -> Optional[str]:
    """owner/repo of the project's GitHub remote (origin preferred), if any."""
    for _, url in remote_urls(path):
        m = _GITHUB_URL.match(url)
        if m:
            return m.group("repo")
    return None


def warn_remote_credentials(path: Path) -> None:
    for remote, url in remote_urls(path):
        m = _URL_USERINFO.match(url)
        if m and not url.lower().startswith("ssh://git@"):
            warn(f"remote '{remote}' of {path} has credentials in its URL. cs strips them for the sandbox, "
                 "but they sit in your .git/config in plain text; use a credential helper or SSH instead.")


def has_github_token(name: str) -> bool:
    try:
        return (name, "github") in sbx.secret_names(name)
    except sbx.SbxError:
        return False


def setup_sandbox_git(name: str, path: Path) -> None:
    """In a clone-mode sandbox: commit as the developer, reach GitHub over HTTPS with the
    proxy-injected token (SSH URLs are rewritten), `host` = the clone source (the developer's
    committed work), `origin` = GitHub (credentials stripped) or the source. Idempotent.
    `sbx exec` starts in the sandbox's workspace, so no host paths are passed: they don't
    exist inside the Linux sandbox."""
    def sx(*args: str) -> bool:
        return sbx.run("exec", name, *args, capture=True, check=False).returncode == 0

    def set_remote(remote: str, url: str) -> bool:
        return sx("git", "remote", "set-url", remote, url) or sx("git", "remote", "add", remote, url)

    ok = True
    for key in ("user.name", "user.email"):
        value = git(path, "config", key).stdout.strip()
        if value:
            ok &= sx("git", "config", "--global", key, value)
    helper_key = "credential.https://github.com.helper"
    sx("git", "config", "--global", "--unset-all", helper_key)
    ok &= sx("git", "config", "--global", "--add", helper_key, "")
    ok &= sx("git", "config", "--global", "--add", helper_key, "!gh auth git-credential")
    rewrite = "url.https://github.com/.insteadOf"
    sx("git", "config", "--global", "--unset-all", rewrite)
    ok &= sx("git", "config", "--global", "--add", rewrite, "git@github.com:")
    ok &= sx("git", "config", "--global", "--add", rewrite, "ssh://git@github.com/")
    ok &= set_remote("host", HOST_SOURCE)
    repo = github_repo(path)
    ok &= set_remote("origin", f"https://github.com/{repo}.git" if repo else HOST_SOURCE)
    if not ok:
        warn(f"could not fully configure git inside {name}; pushing from the sandbox may not work")
    if repo and not has_github_token(name):
        info(f"To let the agent push branches and open PRs on {repo}, run `cs token` "
             "(a fine-grained token scoped to that repo).")


# Constant script run inside the sandbox (no host values interpolated): fast-forward the
# checked-out branch to host/<branch> when that is safe. First output word = what happened.
_FF_SCRIPT = (
    'git fetch -q host >/dev/null 2>&1 || { echo fetch-failed; exit 0; }; '
    'b=$(git symbolic-ref -q --short HEAD) || { echo detached; exit 0; }; '
    'git rev-parse -q --verify "refs/remotes/host/$b" >/dev/null || { echo nobranch "$b"; exit 0; }; '
    'if [ -n "$(git status --porcelain)" ]; then echo dirty "$b"; exit 0; fi; '
    'if git merge-base --is-ancestor "refs/remotes/host/$b" HEAD; then echo uptodate "$b"; '
    'elif git merge-base --is-ancestor HEAD "refs/remotes/host/$b"; then '
    'git merge -q --ff-only "refs/remotes/host/$b" >/dev/null 2>&1 && echo ff "$b" || echo failed "$b"; '
    'else echo diverged "$b"; fi'
)


PUSHED = "Pushed: "
FETCHED = "Fetched:"
MERGED = "Merged: "


def _section(label: str, text: str, ok: bool = True) -> None:
    typer.secho(f"{label} {text}", fg="cyan" if ok else "yellow", err=True)


def report_fast_forward(result: str) -> None:
    word, _, branch = result.strip().partition(" ")
    branch = safe_text(branch)  # printed by a script inside the sandbox: agent-controlled
    messages = {
        "ff": (True, f"{branch} fast-forwarded to your latest commits"),
        "uptodate": (True, f"{branch} is up to date"),
        "diverged": (False, f"not updated: your {branch} and the agent's {branch} have diverged. "
                            f"Ask the agent to merge or rebase onto host/{branch}."),
        "dirty": (False, f"not updated: the agent has uncommitted changes on {branch}"),
        "detached": (False, "not updated: the agent's clone is on a detached HEAD"),
        "nobranch": (False, f"not updated: the agent is on {branch}, which your project doesn't have"),
        "fetch-failed": (False, "not updated: could not read your work inside the sandbox"),
        "failed": (False, f"not updated: could not fast-forward {branch}"),
    }
    ok, text = messages.get(word, (False, "could not tell whether the agent's clone is up to date"))
    _section(PUSHED, text, ok)


def sync_clone(name: str, project: Path, copy: Path) -> None:
    """Bring the copy up to date with the project and fast-forward the agent's clone if safe."""
    try:
        repocopy.sync(project, copy)
    except repocopy.CopyError as e:
        die(str(e))
    proc = sbx.run("exec", name, "sh", "-c", _FF_SCRIPT, capture=True, check=False)
    lines = (proc.stdout or "").strip().splitlines()
    report_fast_forward(lines[-1] if proc.returncode == 0 and lines else "")


def warn_uncommitted(project: Path) -> None:
    if git(project, "status", "--porcelain").stdout.strip():
        warn("you have uncommitted changes; the agent only sees committed work. Once you commit them, "
             "cs syncs them on launch (or run `cs sync`).")


# ---- fetching the agent's commits --------------------------------------------------------

class FetchError(RuntimeError):
    pass


def fetch_from_sandbox(name: str, restart: bool = False) -> list[str]:
    """Fetch a clone-mode sandbox's branches into its copy and then into the project.
    Starts the sandbox if needed (sbx removes the sandbox-<name> remote while it is stopped).
    With restart, a running sandbox is stopped first (ending any agent session) and then
    started again without a session, so nothing is writing while we fetch.
    Returns the fetched 'sandbox-<name>/<branch>' names; raises FetchError."""
    rec = config.sandbox_record(name)
    if not rec:
        raise FetchError(f"{name} was created by an older version of cs; cs doesn't fetch from it")
    if rec.get("mode") != "clone" or not rec.get("copy"):
        raise FetchError(f"{name} is a --mount sandbox: its work is already in your folder")
    project, copy = Path(rec["project"]), Path(rec["copy"])
    if not project.is_dir() or not copy.is_dir():
        raise FetchError(f"{project} or its clean copy {copy} is missing")
    try:
        if restart:
            sbx.run("stop", name, capture=True, check=False)
        sbx.run("exec", name, "true", capture=True)  # starts it without an agent session
    except sbx.SbxError as e:
        raise FetchError(f"could not start {name}: {e}") from e
    try:
        return repocopy.fetch_sandbox(project, copy, name)
    except repocopy.CopyError as e:
        raise FetchError(str(e)) from e


# ---- creating / launching -------------------------------------------------------------

def print_findings(findings: list) -> None:
    w = max(len(f"{f.file}:{f.line}") for f in findings)
    typer.echo(f"{'LOCATION':<{w}}  {'COMMIT':<8}  RULE", err=True)
    for f in findings:
        typer.echo(f"{f.file + ':' + str(f.line):<{w}}  {f.commit or '(files)':<8}  {f.rule}", err=True)


def precreate_scan(path: Path, mount: bool) -> None:
    """Before creating a sandbox, look for secrets in what it will receive."""
    try:
        if not config.setting("scan_on_create", True):
            return
    except config.ConfigError as e:
        warn(str(e))
    info("Scanning for secrets before creating the sandbox (`--no-scan` to skip) ...")
    try:
        findings = scanner.scan(path, history=(not mount) or repo_root(path) is not None, worktree=mount)
    except scanner.ScannerUnavailable as e:
        warn(f"the secret scan could not run: {e}")
        if not typer.confirm("Create the sandbox without scanning?", default=False, err=True):
            raise typer.Exit(1)
        return
    if not findings:
        info("No secrets found.")
        return
    warn(f"{len(findings)} possible secret(s) in what the sandbox would receive"
         + (" (all git history, including deleted files and every branch)" if not mount else "") + ":")
    print_findings(findings)
    typer.echo("Rotate real credentials that were ever committed; deleting them later doesn't remove them "
               "from history.", err=True)
    if not typer.confirm("Create the sandbox anyway?", default=False, err=True):
        raise typer.Exit(1)


def create(name: str, project: Path, mount: bool, agent: str) -> None:
    copy: Optional[Path] = None
    if mount:
        warn("--mount: the project folder is writable from the sandbox. The agent can plant git hooks, "
             ".envrc, editor tasks etc. that run on your host. Prefer the default clone mode.")
        target_args = [str(project)]
    else:
        warn_remote_credentials(project)
        try:
            copy = repocopy.sync(project)
        except repocopy.CopyError as e:
            die(str(e))
        target_args = ["--clone", str(copy), *mount_specs(project)]
    if mount and read_mounts(project):
        warn("--mount: the whole folder is already visible to the sandbox; `cs mount` folders don't apply")
    args = agents.create_args(agent, name, config.KIT_DIR, target_args,
                              [d for _, d in tool_kits(project)])
    info(f"Creating {agents.label(agent)} sandbox {name} for {project} (first run installs tools; a few minutes)")
    try:
        sbx.run(*args)
    except sbx.SbxError as e:
        die(str(e))
    config.record_sandbox(name, project, "mount" if mount else "clone", copy, agent)
    for cmd in agents.post_create_commands(agent):
        if sbx.run("exec", name, *cmd, capture=True, check=False).returncode != 0:
            warn(f"could not run `{' '.join(cmd)}` in {name}; the agent may add attribution to commits")
    if not mount:
        info("Clone mode: the agent works on its own clone of your committed work. Bring its commits over "
             f"with `cs fetch` (git remote '{remote_name(name)}').")
        setup_sandbox_git(name, project)


def read_mounts(project: Path) -> list[str]:
    try:
        return mounts.read(project)
    except mounts.MountError as e:
        warn(f"{e}; no folders are mounted")
        return []


def mount_specs(project: Path) -> list[str]:
    """`sbx create` arguments for the project's read-only folders, each checked again now."""
    specs = []
    for rel in read_mounts(project):
        try:
            specs.append(mounts.spec(project, rel))
        except mounts.MountError as e:
            warn(f"not mounting {rel}/: {e}")
    return specs


def load_tools(project: Path) -> tools.Listing:
    """The project's tool list; says so when it skips lines (a rewrite would drop them)."""
    try:
        listing = tools.load(project)
    except tools.ToolsError as e:
        warn(f"{_show(str(e))}; no extra tools are added")
        return tools.Listing()
    for line in listing.skipped:
        warn(f"ignoring malformed line in {tools.tools_file(project)}: {_show(line)}")
    return listing


def read_tools(project: Path) -> list[str]:
    return load_tools(project).entries


def tool_kits(project: Path) -> list[tuple[str, Path]]:
    """(entry, kit directory) for the project's extra tools; ones that can't be used now (missing,
    changed since they were added, ...) are skipped with a warning."""
    listing = load_tools(project)
    out = []
    for entry in listing.entries:
        try:
            out.append((entry, tools.resolve(project, entry, listing.pins)))
        except tools.ToolsError as e:
            warn(f"not adding {_show(entry)}: {_show(str(e))}")
    return out


def warn_pending_tools(name: str, project: Path, legacy: bool) -> None:
    """Say which of the project's extra tools its existing sandbox doesn't have yet."""
    entries = read_tools(project)
    if not entries:
        return
    if legacy:
        warn(f"{name} is from an older cs; extra tools ({', '.join(map(_show, entries))}) are installed "
             "after `cs rebuild`")
        return
    try:
        present = sbx.kits(name)
    except sbx.SbxError as e:
        warn(f"could not check {name}'s tools: {_show(str(e))}")
        return
    pending = [e for e in entries if not tools.applied(present, e)]
    if pending:
        names = ", ".join(_show(e) for e in pending)
        warn(f"{names} not in {name} yet: run `cs tools add {_show(pending[0])}` to add now, or `cs rebuild`")


def link_mounts(name: str, project: Path) -> None:
    """Make the project's `cs mount` folders reachable at their usual path in the agent's checkout,
    and say which ones need `cs rebuild` (sbx only attaches folders when it creates a sandbox)."""
    rels = read_mounts(project)
    if not rels:
        return
    box = sbx.get(name)
    workspaces = box.workspaces if box else []
    present = [r for r in rels if mounts.applied(workspaces, r)]
    missing = [r for r in rels if r not in present]
    if missing:
        warn(f"{', '.join(r + '/' for r in missing)} not mounted in {name} yet: sbx can only add folders when it "
             "creates a sandbox. Run `cs rebuild` to apply (it fetches the agent's commits first).")
    if not present:
        return
    r = sbx.run("exec", name, "sh", "-c", mounts.LINK_SCRIPT, "sh", *present, capture=True, check=False)
    for line in (r.stdout or "").splitlines():
        what, _, rel = line.partition(" ")
        if what == "exists":
            warn(f"the agent's checkout already has a {rel} of its own, so the read-only mount is only at "
                 f"{mounts.target(rel)}; remove {rel} inside the sandbox and run `cs` again to link it")
        elif what == "failed":
            warn(f"could not link {rel} in the agent's checkout; it is still readable at {mounts.target(rel)}")
    if r.returncode != 0:
        warn(f"could not link the mounted folders into {name}'s checkout; they are under {mounts.BASE}/")


def write_agent_note(name: str, project: Path) -> None:
    """Tell the agent which credential variables it has (names and hosts only), in a root-owned file it
    can read but not change. Best effort: a failure only costs the agent the hint."""
    try:
        text = secrets.agent_note(name, project)
    except config.ConfigError:
        return
    r = sbx.run("exec", "-i", "-u", "root", name, "sh", "-c",
                f'umask 022; mkdir -p "$(dirname {secrets.AGENT_NOTE})" && cat > {secrets.AGENT_NOTE}',
                capture=True, check=False, input_=text)
    if r.returncode != 0:
        warn(f"could not write the credentials note for the agent ({secrets.AGENT_NOTE})")


def run_argv(name: str, project: Path, agent: str, user_args: list[str],
             claude_mode: Optional[str] = None) -> list[str]:
    """The `sbx run` arguments (without the sbx executable) that attach to the sandbox."""
    mode = config.claude_permission_mode(claude_mode) if agent == "claude" else "bypassPermissions"
    extra = agents.agent_args(agent, user_args, claude_mode=mode)
    return ["run", "--name", name, *agents.run_flags(agent), *secrets.run_args(name, project),
            *(["--", *extra] if extra else [])]


def launch(path: Path, agent_args: list[str], attach: bool = True, mount: bool = False,
           scan: bool = True, agent: Optional[str] = None, dry_run: bool = False,
           permission_mode: Optional[str] = None, shell: bool = False) -> None:
    config.ensure()
    wanted = config.agent(agent) if agent is not None else config.agent()
    config.claude_permission_mode(permission_mode)  # fail before touching anything
    project = resolve_project(path)
    name = sbx.name_for(project)
    box = sbx.get(name)
    if not mount and repo_root(project) is None:
        # Only a launch that is about to create a clone sandbox offers `git init`.
        project = resolve_project(project, require_repo=True, offer_init=not box)
    rec = config.sandbox_record(name)
    if box and rec is None and box.workspaces and sbx._same_path(box.workspaces[0], config.copy_path(project)):
        config.record_sandbox(name, project, "clone", config.copy_path(project))  # state was lost; adopt it
        rec = config.sandbox_record(name)
    if box and rec is None:
        warn_legacy(name)
        mode = "legacy"
    elif box and rec:
        mode = rec["mode"]
        if mount and mode == "clone":
            warn(f"{name} already exists in clone mode; --mount ignored (use `cs rebuild --mount` to switch)")
    else:
        mode = "mount" if mount else "clone"
    if box:
        use_agent = rec["agent"] if rec else "claude"  # an existing sandbox keeps its agent
        if agent is not None and agent != use_agent:
            warn(f"{name} runs {agents.label(use_agent)}; --agent {agent} ignored. "
                 f"To switch: cs rebuild --agent {agent}")
    else:
        use_agent = wanted
    if permission_mode is not None and use_agent != "claude":
        warn(f"--permission-mode only applies to Claude; this sandbox runs {use_agent}")
    if mode == "clone":
        if not has_commits(project):
            offer_initial_commit(project)
        warn_uncommitted(project)
    if not box:
        if scan:
            precreate_scan(project, mode == "mount")
        create(name, project, mode == "mount", use_agent)
    elif mode == "clone" and rec:
        sync_clone(name, project, Path(rec["copy"]))
    if mode == "clone":
        link_mounts(name, project)
    write_agent_note(name, project)
    if box:
        warn_pending_tools(name, project, legacy=rec is None)
    sync_domains(name, project)
    ensure_registry_denies(name, project)
    if not attach:
        if agent_args:
            warn("agent arguments are ignored with --detach")
        info(f"Sandbox {name} is ready; attach with `cs open {shell_quote(str(project))}`")
        return
    if shell:
        # sbx exec starts in the sandbox's workspace (the agent's checkout) and starts a stopped sandbox
        argv = ["exec", "-it", *secrets.run_args(name, project), name, "bash"]
    else:
        argv = run_argv(name, project, use_agent, agent_args, claude_mode=permission_mode)
    if dry_run:
        typer.echo(" ".join(["sbx", *(shell_quote(a) for a in argv)]))
        return
    sbx.exec_(*argv)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", help="Show version and exit."),
) -> None:
    exe.init()
    if version:
        typer.echo(f"cs {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        launch(Path.cwd(), [])


@app.command("open", context_settings=PASSTHROUGH)
def open_cmd(
    tokens: Optional[List[str]] = typer.Argument(None, metavar="[PATH] [CLAUDE_ARGS]...",
                                                 help="Project directory (default: current), then args for the agent."),
    detach: bool = typer.Option(False, "--detach", "-d", help="Create/prepare the sandbox but don't attach."),
    mount: bool = typer.Option(False, "--mount", help="Bind-mount the folder writable instead of clone mode (less safe)."),
    no_scan: bool = typer.Option(False, "--no-scan", help="Skip the secret scan when creating a sandbox."),
    agent: Optional[str] = AGENT_OPTION,
    dry_run: bool = typer.Option(False, "--dry-run", hidden=True,
                                 help="Prepare the sandbox, then print the `sbx run` command instead of running it."),
    permission_mode: Optional[str] = typer.Option(
        None, "--permission-mode",
        help="Claude Code permission mode for this session (default: claude_permission_mode in "
             "config.toml, auto): auto, acceptEdits, default, manual, plan, dontAsk, bypassPermissions."),
) -> None:
    """Start or re-attach the sandbox for PATH. e.g. `cs open . -- --continue`"""
    tokens = list(tokens or [])
    path = Path(".")
    if tokens and not tokens[0].startswith("-") and Path(tokens[0]).expanduser().is_dir():
        path = Path(tokens.pop(0))
    if tokens and tokens[0] == "--":
        tokens.pop(0)
    launch(path, tokens, attach=not detach, mount=mount, scan=not no_scan, agent=agent, dry_run=dry_run,
           permission_mode=permission_mode)


@app.command()
def shell(
    path: Path = typer.Argument(Path("."), help="Project directory (default: current)."),
    no_scan: bool = typer.Option(False, "--no-scan", help="Skip the secret scan when creating a sandbox."),
    dry_run: bool = typer.Option(False, "--dry-run", hidden=True,
                                 help="Prepare the sandbox, then print the `sbx exec` command instead of running it."),
) -> None:
    """Open a bash shell in the project's sandbox (no agent), creating it if needed. `exit` leaves the
    shell; the sandbox keeps running."""
    launch(path, [], scan=not no_scan, dry_run=dry_run, shell=True)


@app.command()
def new(
    name: str = typer.Argument(..., help="Project folder name, created under the workspace root."),
    clone: Optional[str] = typer.Option(None, "--clone", help="Git URL to clone instead of git init."),
    no_start: bool = typer.Option(False, "--no-start", help="Create the project but don't start a sandbox."),
    agent: Optional[str] = AGENT_OPTION,
) -> None:
    """Create a new project folder + git repo and start its sandbox."""
    if agent is not None:
        try:
            config.agent(agent)
        except config.ConfigError as e:
            die(str(e))
    if "/" in name or "\\" in name or name in {".", ".."} or name.startswith("-"):
        die("NAME must be a plain folder name; use `cs open PATH` for existing projects")
    try:
        path = config.workspace_root() / name
    except config.ConfigError as e:
        die(str(e))
    if path.exists():
        die(f"{path} already exists. To sandbox it, run:  cs open {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if clone:
        # the developer's own clone of a URL they chose: not hardened
        if subprocess.run([exe.require("git"), "clone", "--", clone, str(path)]).returncode != 0:
            die("git clone failed")
    else:
        path.mkdir()
        git(path, "init", "-q", check=True)
        r = git(path, "commit", "--allow-empty", "-q", "-m", "Initial commit")
        if r.returncode != 0:
            die(f"created {path} but the initial commit failed (is git user.name/email set?):\n{r.stderr.strip()}")
        info(f"Created {path} (git init + initial commit)")
    if not no_start:
        launch(path, [], agent=agent)


# ---- read-only folders ---------------------------------------------------------------

def _mount_status(project: Path) -> tuple[Optional[str], list[str]]:
    """(the project's sandbox mode or None if it has none, that sandbox's workspaces)."""
    name = sbx.name_for(project)
    box = sbx.get(name)
    return (mode_of(name), box.workspaces) if box else (None, [])


def _not_clone_note(mode: Optional[str]) -> None:
    if mode == "mount":
        info("Note: this project's sandbox is a --mount sandbox: it sees (and can change) the whole folder "
             "already, so read-only folders only apply after `cs rebuild` in clone mode.")
    elif mode == "legacy":
        info("Note: this project's sandbox is from an older cs; folders apply after `cs rebuild`.")


@mount_app.command("add")
def mount_add(folder: Path = typer.Argument(..., help="A gitignored folder inside the project, e.g. data")) -> None:
    """Show a gitignored project folder to the sandbox, read-only and live (e.g. test output)."""
    project = resolve_project(Path("."), require_repo=True)
    try:
        rel = mounts.resolve(project, folder)
        rels = mounts.read(project)
    except mounts.MountError as e:
        die(str(e))
    clash = next((r for r in rels if r != rel and mounts.overlaps(r, rel)), None)
    if clash:
        die(f"{rel}/ overlaps {clash}/, which is already mounted; remove that first (cs mount rm {clash})")
    if rel in rels:
        info(f"{rel}/ is already set up for {project}.")
    else:
        mounts.write(project, [*rels, rel])
        info(f"Added {rel}/ for {project}: the agent sees it read-only at {rel}/ in its checkout (and at "
             f"{mounts.target(rel)}). It isn't scanned for secrets, so keep credentials out of it.")
    mode, workspaces = _mount_status(project)
    _not_clone_note(mode)
    if mode == "clone" and not mounts.applied(workspaces, rel):
        info("This project's sandbox already exists, and sbx can only add folders when it creates one. "
             "Run `cs rebuild` to apply: it fetches the agent's commits first, but ends the current session "
             "and drops uncommitted work, tools installed by hand and docker compose data inside the sandbox.")


@mount_app.command("ls")
def mount_ls(path: Path = typer.Argument(Path("."), help="Project directory (default: current).")) -> None:
    """List the project's read-only folders and whether its sandbox has them."""
    project = resolve_project(path, require_repo=True)
    try:
        rels = mounts.read(project)
    except mounts.MountError as e:
        die(str(e))
    if not rels:
        info("No folders mounted. Add one with `cs mount add <folder>`.")
        return
    mode, workspaces = _mount_status(project)
    for rel in rels:
        state = ("" if mode != "clone" else
                 "  mounted" if mounts.applied(workspaces, rel) else "  not in the sandbox yet (cs rebuild)")
        typer.echo(f"{rel}/{state}")
    _not_clone_note(mode)


@mount_app.command("rm")
def mount_rm(folder: str = typer.Argument(..., help="The folder, as `cs mount ls` shows it (e.g. data)")) -> None:
    """Stop showing a folder to the sandbox (from its next `cs rebuild`)."""
    project = resolve_project(Path("."), require_repo=True)
    rel = folder.strip().replace("\\", "/").removeprefix("./").rstrip("/")
    try:
        rels = mounts.read(project)
    except mounts.MountError as e:
        die(str(e))
    if rel not in rels:
        die(f"{rel}/ isn't mounted for {project} (see `cs mount ls`)")
    mounts.write(project, [r for r in rels if r != rel])
    info(f"Removed {rel}/ for {project}.")
    mode, workspaces = _mount_status(project)
    if mode == "clone" and mounts.applied(workspaces, rel):
        info("The running sandbox still has it (read-only) until `cs rebuild`.")


# ---- extra tools ---------------------------------------------------------------------

def _show(value: str) -> str:
    """Printable form of text from outside (list file, sbx output): control and invisible characters
    are escaped; ordinary punctuation, paths and non-ASCII letters stay readable."""
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" if ord(c) < 0x100 else f"\\u{ord(c):04x}"
                   for c in value)


def _tools_status(project: Path) -> tuple[Optional[str], Optional[list[str]]]:
    """(the project's sandbox mode or None if it has none, that sandbox's kits or None if unknown)."""
    name = sbx.name_for(project)
    if not sbx.get(name):
        return None, None
    try:
        return mode_of(name), sbx.kits(name)
    except sbx.SbxError as e:
        warn(f"could not read {name}'s kits: {_show(str(e))}")
        return mode_of(name), None


def _validate_kit(entry: str) -> None:
    """Refuse a custom kit directory that `sbx kit validate` rejects."""
    r = sbx.run("kit", "validate", entry, capture=True, check=False)
    if r.returncode != 0:
        msg = _show((r.stderr or r.stdout or "").strip())
        die(f"{_show(entry)} is not a valid kit:\n{msg}")


def _print_network(entry: str, d: Path) -> None:
    hosts = tools.network_hosts(d)
    if not hosts:
        info(f"{_show(entry)} asks for no network access.")
        return
    for phase in ("install", "runtime"):
        names = [h for ph, h in hosts if ph == phase]
        if names:
            info(f"{_show(entry)} allows network access ({phase}): {', '.join(_show(h) for h in names)}")


def _check_apt(entries: list[str], listed: list[str]) -> None:
    """Refuse apt: entries Debian has no package for (the install would only fail inside the sandbox)."""
    missing: list[str] = []
    for e in entries:
        pkg = e[len(tools.APT_PREFIX):]
        found = tools.debian_has(pkg)
        if found is None:
            warn(f"couldn't check that Debian {tools.DEBIAN_SUITE} has a package named {pkg}; adding it anyway")
        elif not found:
            missing.append(pkg)
    if not missing:
        return
    lines = [f"Debian {tools.DEBIAN_SUITE} has no package named {', '.join(missing)}."]
    for pkg in missing:
        if pkg in tools.stacks():
            lines.append(f"{pkg} is a ready-made stack: `cs tools add {pkg}`.")
        if tools.APT_PREFIX + pkg in listed:
            lines.append(f"Take it off this project's list: `cs tools rm {tools.APT_PREFIX}{pkg}`.")
    lines.append("Other tools need a kit directory (see `cs tools` in the README).")
    die("\n".join(lines))


@tools_app.command("add")
def tools_add(
    entries: list[str] = typer.Argument(..., metavar="TOOL...", help="A stack name (e.g. dotnet), apt:<package>, "
                                                                      "or the path of a kit directory."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask before restarting the sandbox."),
) -> None:
    """Add tools to this project's sandbox: a ready-made stack, Debian packages (apt:name), or a kit directory."""
    project, name = _project(Path("."))
    try:
        parsed = list(dict.fromkeys(tools.parse(a) for a in entries))
        listing = tools.load(project)
        for line in listing.skipped:
            warn(f"ignoring malformed line in {tools.tools_file(project)}: {_show(line)}")
        current, pins = list(listing.entries), dict(listing.pins)
        dirs: dict[str, Path] = {}
        new_pins: dict[str, str] = {}
        for e in parsed:
            dirs[e] = tools.kit_dir(e)
            if tools.kind(e) == "custom":
                tools.check_custom(project, e)
                new_pins[e] = tools.kit_hash(dirs[e])
    except tools.ToolsError as e:
        die(_show(str(e)))
    _check_apt([e for e in parsed if tools.kind(e) == "apt"], current)
    for e, h in new_pins.items():
        if pins.get(e) != h:
            _validate_kit(e)
    new = [e for e in parsed if e not in current]
    changed = [e for e in new_pins if e in current and pins.get(e) != new_pins[e]]
    pins.update(new_pins)
    if new or changed:
        tools.write(project, [*current, *new], pins)
    for e in new:
        info(f"Added {_show(e)} for {project}.")
    for e in changed:
        info(f"Updated the recorded checksum of {_show(e)}.")
    for e in parsed:
        if e not in new and e not in changed:
            info(f"{_show(e)} is already in the list for {project}.")
        _print_network(e, dirs[e])
        if tools.kind(e) == "custom":
            info("A custom kit can run commands in the sandbox and open network access; review it like code.")
    mode, present = _tools_status(project)
    if mode is None:
        info("The tools are installed when the sandbox is created (`cs`).")
        return
    if present is None:
        info(f"Couldn't tell what {name} already has, so not touching it. Run `cs rebuild` to apply.")
        return
    pending = [e for e in parsed if not tools.applied(present, e)]
    if not pending:
        info(f"{', '.join(_show(e) for e in parsed)} already in {name}; nothing to do.")
        return
    if mode != "clone":
        if mode == "legacy":
            info(f"{name} is from an older cs: fetch its commits yourself first (git fetch {remote_name(name)}), "
                 "then run `cs rebuild` to install the tools.")
        else:
            info("Run `cs rebuild` to install the tools in the --mount sandbox.")
        return
    if not _interactive():
        info(f"Not in a terminal, so not touching {name}. Run `cs tools add` again in one, or `cs rebuild`.")
        return
    if not yes and not typer.confirm(
            f"Add {', '.join(_show(e) for e in pending)} to {name} now? This recreates its container: the "
            "agent's checkout, commits and login are kept, but a running agent session ends", default=False):
        info("Not applied; run `cs tools add` again later, or `cs rebuild`.")
        return
    done: list[str] = []
    failed: list[str] = []
    attempted = False
    for e in pending:
        try:
            d = tools.resolve(project, e, pins)
        except tools.ToolsError as ex:
            warn(f"not adding {_show(e)}: {_show(str(ex))}")
            failed.append(e)
            continue
        attempted = True
        r = sbx.run("kit", "add", name, str(d), check=False)  # attached to the terminal: sbx may ask to approve
        if r.returncode != 0:
            warn(f"`sbx kit add` failed for {_show(e)}")
            failed.append(e)
            break
        done.append(e)
    failed += [e for e in pending if e not in done and e not in failed]
    if attempted:
        # the sandbox's git daemon (cs fetch) is dead after a kit add until the sandbox was stopped once
        if sbx.run("stop", name, capture=True, check=False).returncode != 0:
            warn(f"could not stop {name}; `cs fetch` may not work until you run `cs stop`")
    if done:
        info(f"Added {', '.join(_show(e) for e in done)} to {name}; `cs` starts it again.")
    if failed:
        warn(f"not added to {name}: {', '.join(_show(e) for e in failed)}. Run `cs rebuild` to apply them.")


@tools_app.command("ls")
def tools_ls(path: Path = typer.Argument(Path("."), help="Project directory (default: current).")) -> None:
    """List the base tools, this project's added tools and the ready-made stacks."""
    project = resolve_project(path)
    try:
        entries = tools.read(project)
    except tools.ToolsError as e:
        die(_show(str(e)))
    mode, present = _tools_status(project)
    typer.echo("Base tools (every sandbox)")
    typer.echo("  Python 3 (uv, pipx), Node.js/npm (TypeScript), git, gh, AWS CLI, Azure CLI, jq, ripgrep, fd, Docker")
    typer.echo("\nAdded to this project")
    for e in entries:
        if mode is None:
            state = "sandbox not created yet"
        elif present is None:
            state = "unknown (could not read the sandbox's kits)"
        elif tools.applied(present, e):
            state = "in sandbox"
        else:
            state = f"not yet: `cs tools add {_show(e)}` or `cs rebuild`"
        typer.echo(f"  {_show(e)}  {state}")
    for k in present or []:
        e = tools.entry_of(k)
        if e and e not in entries:
            typer.echo(f"  {_show(e)}  removed from list but still in sandbox until `cs rebuild`")
    if not entries and not any(tools.entry_of(k) for k in present or []):
        typer.echo("  (none)")
    typer.echo("\nReady-made stacks")
    for key, display in tools.stacks().items():
        typer.echo(f"  {_show(key)}  {_show(display)}: `cs tools add {_show(key)}`")
    typer.echo("  apt:<package>  any Debian package: `cs tools add apt:graphviz`")


@tools_app.command("rm")
def tools_rm(entry: str = typer.Argument(..., help="The entry, as `cs tools ls` shows it.")) -> None:
    """Take a tool off this project's list (an installed one goes with the next `cs rebuild`)."""
    project, name = _project(Path("."))
    try:
        listing = tools.load(project)
    except tools.ToolsError as e:
        die(_show(str(e)))
    for line in listing.skipped:
        warn(f"dropping malformed line from {tools.tools_file(project)}: {_show(line)}")
    found = tools.find_entry(listing.entries, entry)
    if found is None:
        die(f"{_show(entry.strip())} isn't in the list for {project} (see `cs tools ls`)")
    tools.write(project, [e for e in listing.entries if e != found],
                {e: h for e, h in listing.pins.items() if e != found})
    info(f"Removed {_show(found)} for {project}.")
    _, present = _tools_status(project)
    if present is not None and tools.applied(present, found):
        info(f"It is still installed in {name}, and its network rules stay too: sbx can't remove a kit from a "
             "sandbox. `cs rebuild` takes it out (for clone sandboxes it fetches the agent's commits first).")


# ---- lifecycle ----------------------------------------------------------------

@app.command("ls")
def ls() -> None:
    """List sandboxes."""
    sbx.exec_("ls")


@app.command("sync")
def sync_cmd(path: Path = typer.Argument(Path("."), help="Project directory (default: current).")) -> None:
    """Both directions, without attaching: hand your commits to the agent, then fetch the agent's commits."""
    project = resolve_project(path, require_repo=True)
    name = sbx.name_for(project)
    if not sbx.get(name):
        die(f"no sandbox for {project} yet; run `cs open -d {project}` first")
    rec = config.sandbox_record(name)
    if rec is None:
        warn_legacy(name)
        raise typer.Exit(1)
    if rec.get("mode") != "clone":
        die(f"{name} is a --mount sandbox: it uses your folder directly, there is nothing to sync")
    warn_uncommitted(project)
    sync_clone(name, project, Path(rec["copy"]))
    before = repocopy.sandbox_heads(project, name)
    try:
        fetch_from_sandbox(name)  # no restart: an open agent session keeps running
    except FetchError as e:
        _section(FETCHED, f"failed: {safe_text_lines(str(e))}", ok=False)
        raise typer.Exit(1)
    plan = plan_merge(name, project)
    # the branch cs sync handles itself gets its own line, not the generic review/merge hint
    report_fetched(name, project, before, merged=plan[0] if plan and plan[1] != "uptodate" else None)
    if plan:
        merge_current(name, project, plan)


@app.command()
def fetch(sandbox: Optional[str] = typer.Argument(None, help="Sandbox name or project path (default: current dir).")) -> None:
    """Fetch the agent's commits from a clone-mode sandbox into your repo."""
    name, _ = target(sandbox)
    if not sbx.get(name):
        die(f"no sandbox named {name}")
    rec = config.sandbox_record(name)
    project = Path(rec["project"]) if rec and rec.get("project") else None
    before = repocopy.sandbox_heads(project, name) if project and project.is_dir() else {}
    try:
        fetch_from_sandbox(name)  # raises FetchError when there's no record or project folder
    except FetchError as e:
        die(safe_text_lines(str(e)))
    assert project is not None
    report_fetched(name, project, before)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "es" if word.endswith(("ch", "sh", "s", "x")) else "s")


def report_fetched(name: str, project: Path, before: dict[str, str], merged: Optional[str] = None) -> None:
    """After a fetch: which of the agent's branches are new or changed, counting only commits you
    don't have yet, plus commands to review and merge the first one (not `merged`, the branch
    `cs sync` already fast-forwarded)."""
    after = repocopy.sandbox_heads(project, name)
    rows = []  # (kind, branch, text)
    for branch, sha in sorted(after.items()):
        old = before.get(branch)
        if old == sha:
            continue
        n = repocopy.count_new(project, sha, old)
        if n == 0:
            continue  # nothing you don't already have (e.g. its main is your main)
        if n is None:  # git couldn't count: still show it
            rows.append(("new" if old is None else "updated", branch, "(commits could not be counted)"))
        elif old is None:
            rows.append(("new", branch, _plural(n, "commit")))
        elif repocopy.is_ancestor(project, old, sha):
            rows.append(("updated", branch, f"+{_plural(n, 'commit')}"))
        else:
            rows.append(("rewritten", branch, f"{_plural(n, 'new commit')} (history was rewritten)"))
    if not rows:
        _section(FETCHED, f"nothing new since the last fetch (all of its branches: git branch -r --list "
                          f"{shell_quote(remote_name(name) + '/*')})")
        return
    counts = [_plural(sum(1 for r in rows if r[0] == "new"), "new branch")] if any(r[0] == "new" for r in rows) else []
    changed = sum(1 for r in rows if r[0] != "new")
    if changed:
        counts.append(f"{changed} updated")
    _section(FETCHED, ", ".join(counts))
    width = max(len(safe_text(r[1])) for r in rows)
    for kind, branch, text in rows:  # same stream as the heading, so they stay together when piped
        typer.echo(f"  {kind:<9} {safe_text(branch):<{width}}  {text}", err=True)
    # ready-to-paste commands for the first plainly named branch (others could hold shell characters)
    unmerged = [r for r in rows if r[1] != merged]
    if not unmerged:
        return
    plain = next((r[1] for r in unmerged if _PLAIN.fullmatch(r[1])), None)
    ref = shell_quote(f"{remote_name(name)}/{plain}") if plain else f"{remote_name(name)}/<branch>"
    base = current_branch(project) or "HEAD"
    typer.echo(f"To review a branch and then merge it, e.g. {plain}:" if plain
               else "To review a branch and then merge it:", err=True)
    typer.echo(f"  git log -p {shell_quote(base)}..{ref}", err=True)
    typer.echo(f"  git merge {ref}", err=True)


# Files that can make your machine run something when you open, build, test or enter the project
# (direnv, editor/devcontainer config, hooks, package scripts, build files). A heuristic, matched
# case-insensitively on the path and on the file name. Agent instruction files (CLAUDE.md, AGENTS.md,
# .claude/, .mcp.json) aren't listed: they only matter to an agent run outside a sandbox, and with cs
# every agent runs inside one.
_RUNS_CODE = (
    ".envrc", ".vscode/*", ".idea/*", ".devcontainer/*", ".husky/*", ".githooks/*", ".github/*",
    ".pre-commit-config.yaml", "lefthook.yml", ".npmrc", ".yarnrc*", "package.json",
    "makefile", "gnumakefile", "*.mk", "justfile", "taskfile.y*ml", "*.sh", "*.ps1", "*.bat", "*.cmd",
    ".cursor/*",
    "pyproject.toml", "setup.py", "setup.cfg", "conftest.py", "tox.ini", "noxfile.py",
    "*.csproj", "*.fsproj", "*.sln", "*.props", "*.targets", "nuget.config", ".config/dotnet-tools.json",
    "build.rs", ".cargo/*", "build.gradle*", "pom.xml", ".mise.toml", "mise.toml", ".tool-versions",
    "flake.nix", "docker-compose*.y*ml", "compose*.y*ml", "dockerfile*",
)
# Files that change what git itself does on checkout (filters, LFS, submodules): never fast-forwarded
# without you; you merge those by hand after reading them.
_GIT_CONTROL = (".gitattributes", ".lfsconfig", ".gitmodules")


def _runs_code(path: str) -> bool:
    low = path.lower()
    name = low.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(low, p) or fnmatch.fnmatchcase(name, p) for p in _RUNS_CODE)


def _changed_paths(project: Path, ours: str, theirs: str) -> Optional[list[str]]:
    r = git(project, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-relative",
            "--no-textconv", ours, theirs)
    return [p for p in r.stdout.split("\0") if p] if r.returncode == 0 else None


def _would_clobber(project: Path, ours: str, paths: list[str]) -> list[str]:
    """Paths (or parent folders of them) that exist in your folder but aren't tracked on your branch,
    e.g. a gitignored .env: git treats ignored files as expendable and would overwrite them."""
    tracked = set(git(project, "ls-tree", "-r", "-z", "--name-only", "--full-tree", ours).stdout.split("\0"))
    bad = []
    for p in paths:
        parts = p.split("/")
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            if sub in tracked:
                continue
            if os.path.lexists(project / sub):
                # a folder of yours is fine as a parent if git tracks files in it, otherwise it's yours alone
                if i < len(parts) and (project / sub).is_dir() and not (project / sub).is_symlink():
                    continue
                bad.append(sub)
                break
    return bad


def plan_merge(name: str, project: Path) -> Optional[tuple[str, str, str, str]]:
    """What `cs sync` can do with your checked-out branch after fetching: (branch, what, yours, the
    agent's), what = "ff" | "uptodate" | "diverged"; None when you're on a detached HEAD or the
    agent has no branch of that name."""
    branch = current_branch(project)
    if branch is None:
        return None
    theirs = repocopy.sandbox_heads(project, name).get(branch)
    ours = git(project, "rev-parse", "-q", "--verify", f"refs/heads/{branch}^{{commit}}").stdout.strip()
    if theirs is None or not ours:
        return None
    if ours == theirs or repocopy.is_ancestor(project, theirs, ours):
        return branch, "uptodate", ours, theirs
    if repocopy.is_ancestor(project, ours, theirs):
        return branch, "ff", ours, theirs
    return branch, "diverged", ours, theirs


def _list(paths: list[str], limit: int = 8) -> str:
    return ", ".join(safe_text(p) for p in paths[:limit]) + (f", ... ({len(paths)} in all)" if len(paths) > limit else "")


def merge_current(name: str, project: Path, plan: tuple[str, str, str, str]) -> None:
    """Fast-forward your checked-out branch to the agent's branch of the same name, when that only
    adds the agent's commits on top of yours (never a merge commit, never a rewrite), and only when
    it can't overwrite anything of yours or change what git runs on checkout."""
    branch, what, ours, theirs = plan
    shown = safe_text(branch)  # same name as the agent's branch: escape it
    plain = _PLAIN.fullmatch(branch) is not None
    hint = shell_quote(f"{remote_name(name)}/{branch}") if plain else f"{remote_name(name)}/<branch>"
    review = f"git log -p {shell_quote(branch) if plain else 'HEAD'}..{hint}"
    if what == "uptodate":
        _section(MERGED, f"{shown} already has the agent's commits")
        return

    def refuse(why: str, merge: bool = True) -> None:
        _section(MERGED, f"not merged: {why}", ok=False)
        typer.echo(f"  review: {review}", err=True)
        if merge:
            typer.echo(f"  merge:  git merge {hint}", err=True)

    paths = _changed_paths(project, ours, theirs)
    risky = [p for p in paths or [] if _runs_code(p)]
    if what == "diverged":
        refuse(f"your {shown} and the agent's {shown} have diverged; merge it yourself")
    elif paths is None:
        refuse("git couldn't list what the agent changed")
    elif ctl := [p for p in paths if p.rsplit("/", 1)[-1].lower() in _GIT_CONTROL]:
        refuse(f"the agent changed {_list(ctl)}, which control what git runs when it checks files out; "
               "read them before merging")
    elif clobber := _would_clobber(project, ours, paths):
        refuse(f"that would overwrite files of yours that git doesn't track (e.g. gitignored): {_list(clobber)}. "
               "A plain `git merge` would overwrite them too; move them aside first if you want the agent's "
               "version, or ask the agent to remove them from its branch", merge=False)
    elif current_branch(project) != branch or git(project, "rev-parse", "HEAD").stdout.strip() != ours:
        refuse("you switched branches or committed while `cs sync` ran; run it again")
    elif git(project, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        refuse("a merge is in progress in your repo; finish or abort it first")
    else:
        # The agent's commits are untrusted: no hooks run (git() disables them), no autostash, and git
        # refuses to overwrite uncommitted changes of yours. The checked tip is passed, not the ref.
        r = git(project, "merge", "--ff-only", "--no-autostash", "--no-edit", "-q", theirs)
        if r.returncode != 0:
            err = safe_text_lines(r.stderr.strip())[:600] or "unknown error"
            refuse(f"git couldn't fast-forward {shown} (often: uncommitted changes in files the agent changed; "
                   f"commit or stash, then `cs sync` again): {err}")
        else:
            n = repocopy.count_between(project, ours, theirs)
            _section(MERGED, f"{shown} fast-forwarded to the agent's commits"
                             + (f" (+{_plural(n, 'commit')})" if n else ""))
            typer.echo(f"  review: git log -p {ours}..HEAD", err=True)
            typer.echo(f"  undo:   git reset --keep {ours}   (before you commit on top)", err=True)
    if risky:
        warn(f"the agent changed files that can run code on your machine when you open, build or test the "
             f"project; check them first: {_list(risky)}")


@app.command()
def prune(
    path: Path = typer.Argument(Path("."), help="Project directory (default: current)."),
    sandbox: Optional[str] = typer.Option(None, "--sandbox", help="Only this sandbox's branches (its name, e.g. "
                                                                  "claude-my-repo, as `cs ls` shows it); it may still exist."),
    force: bool = typer.Option(False, "--force", help="Also delete branches that aren't merged anywhere."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only show what would be deleted."),
) -> None:
    """Delete branches `cs fetch` brought in from sandboxes that are gone, once they're merged."""
    project = resolve_project(path, require_repo=True)
    found = repocopy.fetched_branches(project)
    if sandbox is not None:
        sandbox = sandbox.removeprefix("sandbox-") if sandbox.startswith("sandbox-claude-") else sandbox
        found = {sandbox: found[sandbox]} if sandbox in found else {}
    else:
        live = {s.name for s in sbx.list_sandboxes()}
        for name in sorted(n for n in found if n in live):
            info(f"Skipping {name}: the sandbox still exists (use --sandbox {name} to prune it anyway)")
            del found[name]
    if not found:
        info("Nothing to prune.")
        return
    deleted, kept = 0, []
    for name, branches in sorted(found.items()):
        refs: list[str] = []
        labels: list[str] = []
        for branch, branch_refs in sorted(branches.items()):
            if branch == "HEAD":
                continue
            label = safe_text(f"{remote_name(name)}/{branch}")
            if force or all(repocopy.is_kept_elsewhere(project, r) for r in branch_refs):
                refs += branch_refs
                labels.append(label)
            else:
                kept.append(label)
        if refs:  # its symbolic HEAD may point at a deleted branch; `cs fetch` recreates it
            refs.append(f"refs/remotes/{remote_name(name)}/HEAD")
        if refs and not dry_run:
            try:
                repocopy.delete_refs(project, refs)
            except repocopy.CopyError as e:
                die(f"{e}\n(branches of {name} may be partly deleted; re-run `cs prune` to finish)")
        for label in labels:  # only reported once actually deleted
            typer.echo(f"{'would delete' if dry_run else 'deleted'}  {label}")
        deleted += len(labels)
    verb = "Would delete" if dry_run else "Deleted"
    info(f"{verb} {deleted} {'' if force else 'merged '}branch(es)")
    if kept:
        warn(f"kept {len(kept)} branch(es) with commits that aren't on any of your branches, tags or origin "
             "(a squash- or rebase-merged PR counts as not merged):")
        typer.echo("\n".join(f"  {k}" for k in kept), err=True)
        info("Merge what you need; `cs prune --force` deletes the rest.")


@app.command()
def stop(sandbox: Optional[str] = typer.Argument(None, help="Sandbox name or project path (default: current dir).")) -> None:
    """Stop a sandbox (it can be resumed with `cs`)."""
    sbx.exec_("stop", target(sandbox)[0])


def _remove(name: str, force: bool) -> None:
    rec = config.sandbox_record(name)
    copy = Path(rec["copy"]) if rec and rec.get("copy") else None
    with (repocopy.lock(copy) if copy else contextlib.nullcontext()):  # no concurrent sync/fetch meanwhile
        _remove_locked(name, force, rec)


def _remove_locked(name: str, force: bool, rec: Optional[dict]) -> None:
    if rec and rec.get("mode") == "clone":
        try:
            project = Path(rec["project"])
            before = repocopy.sandbox_heads(project, name) if project.is_dir() else {}
            # stop first (ends any agent session), then start without one, so nothing writes while we fetch
            fetch_from_sandbox(name, restart=True)
            report_fetched(name, project, before)
            info(f"The agent's branches stay in your repo as {remote_name(name)}/* (clean up later with `cs prune`).")
        except FetchError as e:
            if not force:
                die(f"could not fetch the agent's commits: {safe_text_lines(str(e))}\nNothing was removed. Fix that, or use --force "
                    "to delete anyway (unfetched commits are lost).")
            warn(f"could not fetch the agent's commits ({e}); removing anyway because of --force")
    elif rec is None:
        if force:
            warn(f"{name} is from an older version of cs: its commits are not fetched. Removing anyway (--force).")
        else:
            warn(f"{name} is from an older version of cs: cs won't fetch its commits "
                 f"(do `git fetch {remote_name(name)}` in the project yourself if you need them).")
            typer.confirm("Delete it without fetching?", default=False, abort=True)
    try:
        sbx.run("rm", "-f", name)
    except sbx.SbxError as e:
        die(str(e))
    if rec and rec.get("copy"):
        repocopy.delete(Path(rec["copy"]))
    # sbx dropped the sandbox's secrets, so the token files (with client secrets) and the records that
    # point at them go too. After `cs rebuild` the next import asks about those variables afresh.
    try:
        secrets.forget_tokens(name, Path(rec["project"]) if rec and rec.get("project") else None)
    except (OSError, config.ConfigError) as e:
        warn(f"could not clean up token files: {e}")
    config.forget_sandbox(name)
    info(f"Removed {name}")


@app.command()
def rm(
    sandbox: Optional[str] = typer.Argument(None, help="Sandbox name or project path (default: current dir)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
    force: bool = typer.Option(False, "--force", help="Delete even if fetching the agent's commits fails."),
) -> None:
    """Delete a sandbox (after fetching its commits). The project folder and its domain list are kept."""
    name, _ = target(sandbox)
    if not sbx.get(name):
        die(f"no sandbox named {name}")
    if not yes:
        typer.confirm(f"Delete sandbox {name}? (its commits are fetched first; project files are not touched)",
                      abort=True)
    _remove(name, force)


@app.command()
def rebuild(
    path: Path = typer.Argument(Path("."), help="Project directory (default: current)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
    force: bool = typer.Option(False, "--force", help="Recreate even if fetching the agent's commits fails."),
    mount: bool = typer.Option(False, "--mount", help="Recreate in bind-mount mode instead of clone mode."),
    agent: Optional[str] = typer.Option(None, "--agent", help="Agent for the recreated sandbox: claude or copilot "
                                                              "(default: keep the sandbox's current agent)."),
) -> None:
    """Delete and recreate a project's sandbox with the current kit (fetching its commits first)."""
    if agent is not None:
        try:
            config.agent(agent)
        except config.ConfigError as e:
            die(str(e))
    project = resolve_project(path, require_repo=not mount)
    name = sbx.name_for(project)
    previous = agent_of(name) if config.sandbox_record(name) else None
    if sbx.get(name):
        if not yes:
            typer.confirm(f"Delete and recreate sandbox {name}? (its commits are fetched first)", abort=True)
        _remove(name, force)
    launch(project, [], mount=mount, agent=agent or previous)


@app.command()
def token(
    project: Path = typer.Argument(Path("."), help="Project directory (default: current)."),
    remove: bool = typer.Option(False, "--rm", help="Remove the project's GitHub token instead."),
) -> None:
    """Store a repo-scoped GitHub token for this project's sandbox, so the agent can push and open PRs.

    Create a fine-grained token at https://github.com/settings/personal-access-tokens/new with
    access to ONLY this repository and permissions: Contents (read/write), Pull requests
    (read/write). The token stays on your host; the sbx proxy injects it into requests to
    GitHub, and the sandbox only ever sees a placeholder.
    """
    path, name = _project(project)
    if not sbx.get(name):
        die(f"no sandbox for {path} yet; run `cs open -d {path}` first")
    if remove:
        if sbx.run("secret", "rm", "github", "--sandbox", name, "-f", check=False, capture=True).returncode != 0:
            die(f"could not remove the GitHub token for {name} (was one set? see `sbx secret ls --sandbox {name}`)")
        info(f"Removed the GitHub token for {name}")
        return
    mode = mode_of(name)
    if mode == "mount":
        die("cs token works for clone-mode sandboxes only: in --mount mode the sandbox shares your folder, "
            "so configuring git there would change your own .git/config")
    if mode == "legacy":
        warn_legacy(name)
        raise typer.Exit(1)
    repo = github_repo(path)
    if not repo:
        die(f"{path} has no GitHub remote; add one (git remote add origin https://github.com/OWNER/REPO.git)")
    try:
        if ("global", "github") in sbx.secret_names():
            warn("a GLOBAL github secret exists (`sbx secret ls -g`); it applies to every sandbox. "
                 "Consider removing it: sbx secret rm github -g")
    except sbx.SbxError:
        pass
    typer.echo(f"Paste a fine-grained token with access to ONLY {repo}\n"
               f"(Contents: read/write, Pull requests: read/write). Create one at:\n"
               f"  https://github.com/settings/personal-access-tokens/new\n", err=True)
    # Let sbx prompt for the token itself, so cs never sees or passes the value.
    if sbx.run("secret", "set", "github", "--sandbox", name, "--force", check=False).returncode != 0:
        die("sbx secret set failed")
    setup_sandbox_git(name, path)
    info(f"Stored. The {agents.label(agent_of(name))} agent in {name} can now push branches to origin ({repo}) and open PRs with `gh`.")
    info("Protect your default branch on GitHub (require PR review, block force pushes).")


@app.command("scan")
def scan_cmd(
    project: Path = typer.Argument(Path("."), help="Project directory (default: current)."),
    files: bool = typer.Option(False, "--files", help="Also scan the working tree, including untracked/ignored files."),
) -> None:
    """Scan a repo for secrets with gitleaks: all git history (what a sandbox receives)."""
    path = resolve_project(project)
    root = repo_root(path)
    if root is None and not files:
        die(f"{path} is not a git repository; use --files to scan its files")
    try:
        findings = scanner.scan(root or path, history=root is not None, worktree=files)
    except scanner.ScannerUnavailable as e:
        die(str(e))
    if not findings:
        info("No secrets found.")
        return
    print_findings(findings)
    if not files:
        typer.echo("\nOnly committed content is scanned (that's what a clone-mode sandbox gets, from a clean "
                   "copy: gitignored files like .env never enter it). The scan also runs when a sandbox is "
                   "first created; run `cs scan` again any time.", err=True)
    raise typer.Exit(1)


# ---- docker compose ------------------------------------------------------------------

SERVICE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def validate_services(services: list[str]) -> list[str]:
    for s in services:
        if not SERVICE_NAME.match(s):
            raise ValueError(f"invalid service name {s!r}")
    return services


def _compose_target(project: Path) -> str:
    path, name = _project(project)
    if not sbx.get(name):
        die("no sandbox for this project yet; run `cs open -d` first")
    return name


def compose(name: str, *args: str) -> int:
    # No host paths or file detection: compose finds the project's file inside the sandbox.
    return sbx.run("exec", name, "docker", "compose", *args, check=False).returncode


@app.command()
def up(
    services: Optional[List[str]] = typer.Argument(None, help="Services to start (default: all)."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
) -> None:
    """Start the project's docker compose services inside its sandbox."""
    try:
        svc = validate_services(services or [])
    except ValueError as e:
        die(str(e))
    name = _compose_target(project)
    rc = compose(name, "up", "-d", "--wait", *svc)
    if rc != 0:
        die(f"`docker compose up` failed (exit {rc}); if an image pull was blocked, see `cs blocked`. "
            "Compose files must be committed (and synced: `cs sync`) for the sandbox to see them.", rc)
    info("Services are up. Publish a port to your host with e.g. `cs ports 8000`.")


@app.command()
def down(
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
    volumes: bool = typer.Option(False, "--volumes", "-v", help="Also delete the services' data volumes."),
) -> None:
    """Stop the project's docker compose services (data is kept unless --volumes)."""
    raise typer.Exit(compose(_compose_target(project), "down", *(["--volumes"] if volumes else [])))


_PORT_SPEC = re.compile(r"^(?:(\d{1,5}):)?(\d{1,5})(?:/(tcp|udp))?$")


def parse_port_spec(spec: str) -> str:
    """'8000' -> '8000:8000'; 'H:S[/proto]' validated (ports 1-65535). Raises ValueError."""
    m = _PORT_SPEC.match(spec)
    if not m:
        raise ValueError(f"invalid port spec {spec!r}; use PORT or HOST_PORT:SANDBOX_PORT")
    host, sandbox, proto = m.groups()
    for p in (host, sandbox):
        if p is not None and not 1 <= int(p) <= 65535:
            raise ValueError(f"invalid port {p} in {spec!r}; ports are 1-65535")
    return f"{host or sandbox}:{sandbox}" + (f"/{proto}" if proto else "")


@app.command()
def ports(
    specs: Optional[List[str]] = typer.Argument(None, metavar="[PORT|HOST:SANDBOX]...",
                                                help="Ports to publish; a bare PORT uses the same port on the host."),
    remove: bool = typer.Option(False, "--rm", help="Unpublish the given ports instead."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
) -> None:
    """List or publish sandbox ports on the host (localhost only), e.g. `cs ports 8000 5433:5432`."""
    _, name = _project(project)
    if not sbx.get(name):
        die("no sandbox for this project yet; run `cs open -d` first")
    args = ["ports", name]
    for spec in specs or []:
        try:
            spec = parse_port_spec(spec)
        except ValueError as e:
            die(str(e))
        args += ["--unpublish" if remove else "--publish", spec]
    try:
        out = sbx.run(*args, capture=True).stdout.strip()
    except sbx.SbxError as e:
        die(str(e))
    if out:
        typer.echo(out)


# ---- domains ------------------------------------------------------------------

@domain_app.command("add")
def domain_add(
    host: str = typer.Argument(..., help="Host, e.g. api.stripe.com, *.example.com, host:443"),
    all_: bool = typer.Option(False, "--all", help="Add to the baseline for every sandbox."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
    private: bool = typer.Option(False, "--private", help="Allow loopback/link-local/private (LAN) addresses "
                                                           "and local names, which reach your host or network."),
) -> None:
    """Allow HOST for this project (or all sandboxes with --all) and apply it now."""
    try:
        host = config.validate_host(host, allow_private=private)
    except config.ConfigError as e:
        die(str(e))
    if host.startswith("*"):
        warn(f"{host} allows every subdomain; prefer exact hosts where you can")
    try:
        if all_:
            config.add_domain(config.BASELINE_FILE, host)
            reconcile("global", config.read_domains(config.BASELINE_FILE))
            info(f"{host} is allowed for all sandboxes")
            return
        path, name = _project(project)
        config.add_domain(config.project_file(path), host, project=path)
        if sbx.get(name):
            reconcile(f"sandbox:{name}", config.read_domains(config.project_file(path)))
            info(f"{host} is allowed for {name}")
        else:
            info(f"Saved {host} for {path}; applied when its sandbox is created")
    except sbx.SbxError as e:
        die(f"saved to the domain list, but applying it failed: {e}")


@domain_app.command("rm")
def domain_rm(
    host: str = typer.Argument(...),
    all_: bool = typer.Option(False, "--all", help="Remove from the baseline."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
) -> None:
    """Stop allowing HOST for this project (or the baseline with --all)."""
    host = host.strip().lower().rstrip(".")
    if all_:
        file, scope, label = config.BASELINE_FILE, "global", "the baseline"
    else:
        path, name = _project(project)
        file, scope, label = config.project_file(path), f"sandbox:{name}", name
    listed = config.remove_domain(file, host)
    applied = host in config.load_state()["rules"].get(scope, [])
    if not listed and not applied:
        die(f"{host} is not in {label}'s domain list")
    try:
        if scope == "global" or sbx.get(scope.split(":", 1)[1]):
            reconcile(scope, config.read_domains(file))
            if host in sbx.allowed_in_scope(scope):
                warn(f"{host} is still allowed by a rule cs didn't create; see `cs domain ls`")
    except sbx.SbxError as e:
        die(f"removed from the list, but revoking the live rule failed: {e}")
    info(f"Removed {host} ({label})")


@domain_app.command("ls")
def domain_ls(project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current).")) -> None:
    """Show the network rules for this project's sandbox and where each comes from."""
    path, name = _project(project)
    baseline = set(config.read_domains(config.BASELINE_FILE))
    proj = set(config.read_domains(config.project_file(path)))
    exists = sbx.get(name) is not None
    rows: list[tuple[str, str, str]] = []
    seen = set()
    for r in sbx.network_rules(name if exists else None):
        if not exists and r.scope != "global":
            continue
        for res in r.resources:
            if res == "**" and r.decision == "deny":
                src = "default"
            elif r.from_kit:
                src = "kit (agent base + dev-tools)"
            elif r.scope == "global":
                src = "baseline" if res in baseline else "global (not managed by cs)"
            elif r.scope.startswith("sandbox:"):
                src = "project" if res in proj else "sandbox (not managed by cs)"
            else:
                src = r.origin or r.scope
            rows.append((r.decision, res, src))
            seen.add(res)
    for res in sorted(proj - seen):
        rows.append(("allow", res, "project (pending)"))
    typer.echo(f"Sandbox: {name}" + ("" if exists else " (not created yet)"))
    w = max((len(r[1]) for r in rows), default=4)
    typer.echo(f"{'DECISION':<9} {'HOST':<{w}}  SOURCE")
    for d, res, src in rows:
        typer.echo(f"{d:<9} {res:<{w}}  {src}")


@app.command()
def blocked(
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
    limit: int = typer.Option(30, "--limit", "-n"),
) -> None:
    """Show recent network policy log entries for this project's sandbox."""
    sbx.exec_("policy", "log", _project(project)[1], "--type", "network", "--limit", str(limit))


# ---- secrets --------------------------------------------------------------------

def _existing_sandbox(project: Path) -> tuple[Path, str]:
    path, name = _project(project)
    if not sbx.get(name):
        die(f"no sandbox for {path} yet; run `cs open -d {path}` first")
    return path, name


def _ask_hosts(key: str, current: Optional[list[str]] = None) -> list[str]:
    while True:
        if current:
            raw = typer.prompt(f"  Exact host(s) {key} is sent to, comma-separated (Enter keeps them)",
                               default=", ".join(current))
        else:
            raw = typer.prompt(f"  Exact host(s) {key} is sent to, comma-separated (e.g. api.stripe.com)")
        try:
            hosts = [config.validate_hostname(h) for h in raw.split(",") if h.strip()]
            if hosts:
                return hosts
        except config.ConfigError as e:
            warn(str(e))


def _token_command(cfg_path: Path, windows: Optional[bool] = None) -> str:
    """The shell command sbx runs on the host to get a token: this Python, isolated mode, the helper module.
    On Windows, plain or double-quoted arguments (untested there)."""
    argv = secrets.helper_argv(cfg_path)
    if (os.name == "nt") if windows is None else windows:
        return " ".join(a if re.fullmatch(r"[A-Za-z0-9_./:\\=%+-]+", a) else '"' + a.replace('"', '\\"') + '"' for a in argv)
    return " ".join(shell_quote(a, windows=False) for a in argv)


def _ask_valid(prompt: str, check, default: Optional[str] = None) -> str:
    """Prompt until check(answer) returns a value; check raises config.ConfigError to refuse."""
    while True:
        raw = typer.prompt(prompt, default=default) if default else typer.prompt(prompt)
        try:
            return check(raw.strip())
        except config.ConfigError as e:
            warn(str(e))


def _ask_token_settings(key: str, file_vars: dict[str, str], old: Optional[dict[str, str]],
                        old_hosts: Optional[list[str]], old_var: Optional[str], old_refresh: Optional[str],
                        taken: Optional[dict[str, str]] = None) -> tuple[dict[str, str], str, list[str], str]:
    """Prompt for everything a token needs. Returns (config sans secret, token var, hosts, refresh).
    Defaults come from the earlier token setup, else from sibling variables in the .env file."""
    old = old or {}
    tenants, default_var = secrets.token_sibling_names(key)
    tenant = next((v for v in (secrets.lookup(file_vars, n) for n in tenants) if v), "")
    default_url = old.get("token_url")
    if not default_url and tenant:
        try:
            default_url = secrets.parse_token_endpoint(tenant)  # GUID or *.onmicrosoft.com
        except config.ConfigError:
            pass

    def url_check(text: str) -> str:
        return secrets.parse_token_endpoint(text)
    if default_url:
        token_url = _ask_valid("  Token endpoint (Enter accepts)", url_check, default_url)
    else:
        token_url = _ask_valid("  Azure tenant ID (GUID or *.onmicrosoft.com), or the full https token URL for another OAuth provider", url_check)

    id_default = old.get("client_id") or secrets.lookup(file_vars, secrets.client_id_name(key))

    def need(text: str) -> str:
        if not text:
            raise config.ConfigError("this is required")
        return text
    client_id = _ask_valid("  Client ID", need, id_default)

    typer.echo("  Common scopes:", err=True)
    for i, (label, scope, _) in enumerate(secrets.COMMON_SCOPES, 1):
        typer.echo(f"    {i}. {label}: {scope}", err=True)

    def scope_check(text: str) -> str:
        if text.isdigit():
            n = int(text)
            if not 1 <= n <= len(secrets.COMMON_SCOPES):
                raise config.ConfigError(f"pick 1-{len(secrets.COMMON_SCOPES)} or type a scope")
            return secrets.COMMON_SCOPES[n - 1][1]
        return need(text)
    scope = _ask_valid("  Scope (number, or type one)", scope_check, old.get("scope") or None)

    typer.echo("  The token is sent only to the hosts you list. List only the API's own hosts: a host that\n"
               "  echoes requests back would reveal the token.", err=True)
    default_hosts = old_hosts or next((h for _, s_, h in secrets.COMMON_SCOPES if s_ == scope), [])
    hosts = _ask_hosts("the token", default_hosts or None)

    def var_check(text: str) -> str:
        if not secrets.valid_env_name(text):
            raise config.ConfigError(f"{text!r} is not a valid variable name")
        if secrets.is_reserved(text):
            raise config.ConfigError(f"{text} is a reserved name")
        if text in file_vars or text in (taken or {}):
            raise config.ConfigError(f"{text} is already used ({(taken or {}).get(text, 'a variable in the file')})")
        return text
    token_var = _ask_valid("  Variable name for the token in the sandbox", var_check, old_var or default_var)

    refresh = _ask_valid("  Refresh the token every (e.g. 45m, 1h)", secrets.parse_refresh, old_refresh or "45m")
    return ({"token_url": token_url, "client_id": client_id, "scope": scope}, token_var, hosts, refresh)


@secrets_app.command("import")
def secrets_import(
    env_path: Path = typer.Argument(Path(".env"), help="dotenv file to import (default: .env)."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
    ask_all: bool = typer.Option(False, "--all", help="Also ask about variables unchanged since the last import."),
) -> None:
    """Go through a .env file and decide, per variable, how the sandbox gets it.

    broker: real value stays on your host; the sandbox sees a placeholder that the proxy
            swaps in HTTP headers sent to the hosts you name (API keys, bearer tokens).
            An OAuth client secret is brokered as a token: cs gets a short-lived access
            token for it on your host and the sandbox gets a placeholder for that.
    dev:    give a dev-only replacement value (e.g. a local database URL).
    pass:   pass the value as-is (fine for non-secret config).
    skip:   leave it out.
    Values are never printed. Gitignored .env files don't enter clone-mode sandboxes,
    so this is how the app inside gets its environment.

    Run it again after editing the .env: only new and changed variables are asked about
    (--all asks about every one), and variables you removed from the file are offered for removal.
    """
    try:
        _secrets_import(env_path, project, ask_all)
    except sbx.SbxError as e:
        die(str(e))


def _secrets_import(env_path: Path, project: Path, ask_all: bool = False) -> None:
    path, name = _existing_sandbox(project)
    env_path = (env_path if env_path.is_absolute() else (Path.cwd() / env_path)).resolve()
    if not env_path.is_file():
        die(f"{env_path} not found")
    unreadable: set[str] = set()
    entries = secrets.parse_dotenv(env_path.read_text(encoding="utf-8", errors="replace"), on_warning=warn,
                                   skipped=unreadable)
    if not entries:
        die(f"no variables found in {env_path}")
    try:
        _secrets_import_entries(env_path, path, name, entries, unreadable, ask_all)
    except config.ConfigError as e:
        die(str(e))
    except OSError as e:
        die(f"could not save: {e}")


def _secrets_import_entries(env_path: Path, path: Path, name: str, entries: list[tuple[str, str]],
                            unreadable: set[str], ask_all: bool) -> None:
    env = secrets.read_env(path)
    current_b = secrets.brokered(name)
    current = {b.env: b.hosts for b in current_b}
    broker_of = {b.env: b for b in current_b}
    already = set(current)
    imports = secrets.read_imports(path)
    file_vars = dict(entries)
    source = str(env_path)
    kept: list[str] = []
    hosts_added: list[str] = []

    def unchanged(key: str, value: str) -> bool:
        """Same value as when it was last imported, and the sandbox still has what was chosen then."""
        rec = imports.get(key)
        if not rec or rec.get("fp") != secrets.fingerprint(key, value):
            return False
        how = rec.get("how")
        if how == "b":
            return key in already and key not in env and rec.get("hosts") == secrets.hosts_id(current[key])
        if how == "t":
            tv = rec.get("token_var", "")
            b = broker_of.get(tv)
            cfg_file = secrets.token_config_path(name, tv) if tv else None
            return (b is not None and b.kind == "command" and key not in already and key not in env
                    and rec.get("hosts") == secrets.hosts_id(b.hosts) and cfg_file.exists()
                    and b.source == _token_command(cfg_file)
                    and secrets.duration_seconds(b.refresh) == secrets.duration_seconds(rec.get("refresh")))
        if how == "p":
            return env.get(key) == value and key not in already
        if how == "d":
            return key in env and key not in already
        return how == "s" and key not in already and key not in env

    def remember(key: str, value: str, how: str, hosts: Optional[list[str]] = None, **extra: str) -> None:
        imports[key] = {"fp": secrets.fingerprint(key, value), "how": how, "src": source, **extra}
        if hosts is not None:
            imports[key]["hosts"] = secrets.hosts_id(hosts)
        secrets.write_imports(path, imports)  # right away: an interrupted import keeps what was decided

    def drop_token(key: str) -> None:
        """Remove the token (and its config file) that an earlier import made from this variable."""
        rec = imports.get(key, {})
        tv = rec.get("token_var")
        if rec.get("how") != "t" or not tv:
            return
        for b in secrets.brokered(name):
            if b.env == tv:
                secrets.unbroker(name, b)
        secrets.token_config_path(name, tv).unlink(missing_ok=True)
        already.discard(tv)
        current.pop(tv, None)
        imports.pop(key, None)

    def import_token(key: str, value: str) -> bool:
        """Set up a token for this client secret. False: it didn't work and nothing was registered."""
        if _is_windows():
            warn("token mode is untested on Windows (the helper command is quoted for cmd/PowerShell on a best-effort basis)")
        rec = imports.get(key, {})
        old_var = rec.get("token_var") if rec.get("how") == "t" else None
        old = secrets.read_token_config(secrets.token_config_path(name, old_var)) if old_var else None
        taken = {k: "a variable in the sandbox's environment" for k in env}
        taken.update({k: "already brokered" for k in already if k != old_var})
        taken.update({r["token_var"]: f"the token for {k}" for k, r in imports.items()
                      if k != key and r.get("how") == "t" and r.get("token_var")})
        cfg, token_var, hosts, refresh = _ask_token_settings(
            key, file_vars, old, current.get(old_var) if old_var else None, old_var,
            rec.get("refresh") if old_var else None, taken)
        cfg["client_secret"] = value
        info("  Checking that the token endpoint accepts it ...")
        problem, note = secrets.check_token(cfg, refresh)
        if problem:
            warn(f"the token endpoint refused it: {problem}")
            if old_var:
                info("  The existing token is unchanged and keeps working.")
            return False
        if note:
            warn(note)
        cfg_path = secrets.token_config_path(name, token_var)
        previous = cfg_path.read_bytes() if cfg_path.exists() else None
        secrets.write_token_config(cfg_path, cfg)
        try:
            registered = secrets.broker_token(name, token_var, key, hosts, _token_command(cfg_path), refresh)
        except sbx.SbxError as e:
            warn(str(e))
            if previous is None:
                cfg_path.unlink(missing_ok=True)
            else:
                config.atomic_write(cfg_path, previous.decode("utf-8"), private=True)
            if old_var:
                info("  Registering failed; cs put the previous token back (restart the session to be sure).")
            return True  # not a wrong answer: don't loop; the next import asks again
        if not registered:
            info(f"  Updated the client secret for ${token_var}; sbx uses it from its next refresh "
                 f"(every {refresh}).")
        if old_var and old_var != token_var:
            drop_token(key)  # the new one is registered: now the old one can go
        env.pop(key, None)
        already.discard(key)
        current.pop(key, None)
        already.add(token_var)
        current[token_var] = hosts
        for h in hosts:
            if config.add_domain(config.project_file(path), h, project=path):
                hosts_added.append(h)
        remember(key, value, "t", hosts, token_var=token_var, cfg=cfg_path.name, refresh=refresh)
        info(f"  Your app gets ${token_var} (a placeholder the proxy swaps for a fresh token); {key} is not set "
             f"in the sandbox.\n  Send it as `Authorization: Bearer ${token_var}` to {', '.join(hosts)} "
             "instead of logging in with the client secret.")
        return True

    labels = {"secret": "looks secret", "connection": "URL with credentials, can't be brokered",
              "signing": "used to sign requests, can't be brokered",
              "plain": "looks like plain config", "empty": "empty"}
    for key, value in entries:
        if secrets.is_reserved(key):
            info(f"\n{key}: reserved name (it would break the sandbox or hijack its credentials); skipped")
            continue
        kind = secrets.classify(key, value)
        if kind == "empty":
            continue  # an emptied variable that's still set is offered for removal below
        if not ask_all and unchanged(key, value):
            kept.append(key)
            continue
        choices = {"secret": "b/d/p/s", "connection": "d/p/s", "signing": "d/p/s", "plain": "p/d/s"}[kind]
        default = {"secret": "b", "connection": "d", "signing": "d", "plain": "p"}[kind]
        note = " (currently brokered)" if key in already else (" (currently set)" if key in env else "")
        typer.echo(f"\n{key}: {labels[kind]}{note}", err=True)
        choice = ""
        while choice not in choices.split("/"):
            choice = typer.prompt(f"  [b]roker [d]ev value [p]ass as-is [s]kip ({choices})",
                                  default=default).strip().lower()[:1]
        if choice == "s":
            rec = imports.get(key, {})
            if rec.get("how") == "t" and rec.get("token_var") in already:
                if typer.confirm(f"  Remove the token for {key} ({rec['token_var']}) too?", default=False, err=True):
                    drop_token(key)
                    remember(key, value, "s")
                else:
                    rec["fp"] = secrets.fingerprint(key, value)  # keep the token and its link to this variable
                    secrets.write_imports(path, imports)
                continue
            remember(key, value, "s")
            continue
        original = value  # what's in the .env file; a dev value replaces `value` below
        if choice == "p" and kind != "plain":
            if not typer.confirm("  Pass the real value? The agent and anything in the sandbox can read it", default=False):
                continue
        if choice == "b":
            rec_mode, why = secrets.default_mode(key, file_vars)
            while True:
                typer.echo(f"  Recommended: {rec_mode}: {why}", err=True)
                mode = ""
                while mode not in ("s", "t"):
                    mode = typer.prompt("  Broker as [s]ecret (sent unchanged in a header) or [t]oken (cs exchanges it "
                                        "on your host for a short-lived access token)?",
                                        default=rec_mode).strip().lower()[:1]
                if mode == "s" or import_token(key, value):
                    break
                if not typer.confirm("  Choose again?", default=True, err=True):
                    mode = "skip"
                    break
            if mode != "s":
                continue
            drop_token(key)
            hosts = _ask_hosts(key, current.get(key))
            try:
                secrets.broker(name, key, value, hosts)
            except sbx.SbxError as e:
                warn(str(e))
                # broker() removes the old secret first: say so, and see what's really there now
                current = {b.env: b.hosts for b in secrets.brokered(name)}
                already = set(current)
                if key not in already:
                    warn(f"{key} is not brokered now; run `cs secrets import` again to set it")
                continue
            env.pop(key, None)
            already.add(key)
            current[key] = hosts
            for h in hosts:
                if config.add_domain(config.project_file(path), h, project=path):
                    hosts_added.append(h)
            remember(key, value, "b", hosts)
            info(f"  brokered for {', '.join(hosts)}")
        else:
            if choice == "d":
                value = typer.prompt("  Dev value")
            drop_token(key)
            for b in secrets.brokered(name):
                if b.env == key:
                    secrets.unbroker(name, b)
            already.discard(key)
            current.pop(key, None)
            env[key] = value
            remember(key, original, choice)
            info("  saved")
    # Variables set from this file earlier (or with no record of where from, e.g. set by an older cs)
    # that the file no longer has, or has emptied: offer to remove them. Never by default.
    emptied = {k for k, v in entries if secrets.classify(k, v) == "empty"}
    in_file = {k for k, _ in entries} - emptied
    # A token belongs to the variable it was made from: judged (and removed) under that name.
    token_of = {r["token_var"]: k for k, r in imports.items() if r.get("how") == "t" and r.get("token_var")}
    sources = {k for k, r in imports.items() if r.get("how") == "t" and r.get("token_var") in already}
    present = ((already | set(env)) - set(token_of)) | sources
    for key in sorted(unreadable & present):
        warn(f"{key} now has a multi-line value, which cs can't import; the sandbox keeps the previous one "
             f"(`cs secrets rm {key}` to remove it)")
    for key in sorted(present - in_file - unreadable):
        src = imports.get(key, {}).get("src")
        if src not in (None, source):
            continue
        how = "brokered" if key in already or key in sources else "set"
        where = f"empty in {env_path.name}" if key in emptied else f"no longer in {env_path.name}"
        if typer.confirm(f"\n{key} is {how} in the sandbox but {where}. Remove it?",
                         default=False, err=True):
            if key in sources:
                drop_token(key)
            for b in secrets.brokered(name):
                if b.env == key:
                    secrets.unbroker(name, b)
            env.pop(key, None)
            imports.pop(key, None)
            info("  removed")
    for key in [k for k, r in imports.items() if r.get("src") == source and k not in in_file
                and k not in unreadable and k not in env and k not in already
                and r.get("token_var", "") not in already]:
        imports.pop(key)  # gone from the file and from the sandbox: forget it
    try:
        secrets.write_env(path, env)
    except ValueError as e:
        die(str(e))
    secrets.write_imports(path, imports)
    if kept:
        info(f"\nUnchanged since the last import, kept as they were: {', '.join(kept)} (`--all` asks about them too)")
    if hosts_added:
        try:
            reconcile(f"sandbox:{name}", config.read_domains(config.project_file(path)))
        except sbx.SbxError as e:
            warn(f"could not allow {', '.join(hosts_added)}: {e}")
    info("\nDone. Restart the session (`cs`) for the changes to reach the agent's environment.")


@secrets_app.command("ls")
def secrets_ls(project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current).")) -> None:
    """List the project's brokered secrets and env variables (names only)."""
    path, name = _existing_sandbox(project)
    try:
        from_var = {r["token_var"]: k for k, r in secrets.read_imports(path).items()
                    if r.get("how") == "t" and r.get("token_var")}
        rows = []
        for b in secrets.brokered(name):
            if b.kind == "command":
                src = f" (from {from_var[b.env]})" if b.env in from_var else ""
                rows.append((b.env, "token", ", ".join(b.hosts) + src))
            else:
                rows.append((b.env, "brokered", ", ".join(b.hosts)))
    except sbx.SbxError as e:
        die(str(e))
    rows += [(k, "env", "") for k in secrets.read_env(path)]
    if not rows:
        info("Nothing set. Use `cs secrets import .env`.")
        return
    w = max(len(r[0]) for r in rows)
    typer.echo(f"{'VARIABLE':<{w}}  {'HOW':<8}  HOSTS")
    for k, how, hosts in sorted(rows):
        typer.echo(f"{k:<{w}}  {how:<8}  {hosts}")


@secrets_app.command("rm")
def secrets_rm(
    key: str = typer.Argument(..., help="Variable name."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
) -> None:
    """Remove a brokered secret or env variable from the project's sandbox."""
    path, name = _existing_sandbox(project)
    found = False
    imports = secrets.read_imports(path)
    # a token can be removed by its own name or by the variable it was made from
    tokens = {k: r["token_var"] for k, r in imports.items() if r.get("how") == "t" and r.get("token_var")
              and key in (k, r["token_var"])}
    names = {key, *tokens.values()}
    try:
        for b in secrets.brokered(name):
            if b.env in names:
                secrets.unbroker(name, b)
                found = True
    except sbx.SbxError as e:
        die(str(e))
    for n in names:
        cfg_file = secrets.token_config_path(name, n)
        if cfg_file.exists():
            cfg_file.unlink()
            found = True
    for k in tokens:
        imports.pop(k)
        secrets.write_imports(path, imports)
    found = found or bool(tokens)
    env = secrets.read_env(path)
    if env.pop(key, None) is not None:
        try:
            secrets.write_env(path, env)
        except ValueError as e:
            die(str(e))
        found = True
    if imports.pop(key, None) is not None:
        secrets.write_imports(path, imports)  # a later import asks about it again
    if not found:
        die(f"{key} is not set for {name}")
    info(f"Removed {key}. Restart the session (`cs`) for it to take effect.")


# ---- misc -----------------------------------------------------------------------

def _is_windows() -> bool:
    return os.name == "nt"


def _editable_install() -> bool:
    """True when cs runs from a source checkout (uv tool install --editable / dev)."""
    try:
        from importlib import metadata
        raw = metadata.distribution("claude-sandbox").read_text("direct_url.json")
        if raw:
            return bool((json.loads(raw).get("dir_info") or {}).get("editable"))
    except Exception:
        pass  # metadata missing or unreadable: fall back to looking at the path
    here = Path(__file__).resolve()
    return not any(part in ("site-packages", "dist-packages") for part in here.parts)


def _uv_out(uv: str, *args: str) -> str | None:
    try:
        r = subprocess.run([uv, *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError:
        return None
    out = (r.stdout or "").strip()
    return out if r.returncode == 0 and out else None


def _installer_command(ref: str, windows: bool) -> str:
    from . import REPO_URL
    raw = REPO_URL.replace("https://github.com/", "https://raw.githubusercontent.com/") + "/main/"
    if windows:
        pre = f"$env:CS_REF = '{ref}'; " if ref != "main" else ""
        return f"{pre}irm {raw}install.ps1 | iex"
    pre = f"CS_REF={shlex.quote(ref)} " if ref != "main" else ""
    return f"curl -fsSL {raw}install.sh | {pre}sh"


def _resolved_commit(ref: str) -> str | None:
    from . import REPO_URL
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return ref
    git_exe = exe.find("git")
    if not git_exe:
        return None
    try:
        r = subprocess.run([git_exe, "ls-remote", REPO_URL, ref, f"{ref}^{{}}"], capture_output=True,
                           text=True, timeout=15, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [ln.split() for ln in (r.stdout or "").splitlines() if ln.strip()]
    peeled = [p[0] for p in lines if len(p) == 2 and p[1].endswith("^{}")]
    plain = [p[0] for p in lines if len(p) == 2 and not p[1].endswith("^{}")]
    sha = (peeled or plain or [None])[0]
    return sha if sha and re.fullmatch(r"[0-9a-f]{40}", sha) else None


@app.command("self-update")
def self_update(
    ref: str = typer.Option("main", "--ref", help="Branch, tag or commit to install."),
) -> None:
    """Update cs to the latest version from GitHub."""
    from . import REPO_URL
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", ref) or ".." in ref or "//" in ref
            or ref.endswith("/")):
        die(f"invalid ref {ref!r}")
    if _editable_install():
        die(f"cs is running from a source checkout ({Path(__file__).resolve().parents[2]}); "
            "update it with git pull there instead")
    windows = _is_windows()
    if windows:
        # Replacing the running cs.exe isn't safe (uv --force removes the running tool environment),
        # so hand the update to the installer in a fresh shell.
        info("On Windows, update by running the installer in PowerShell (cs can't replace itself while running):")
        typer.echo(_installer_command(ref, True))
        return
    uv = exe.find("uv")
    if not uv:
        die(f"uv not found on PATH; re-run the installer: {_installer_command(ref, False)}")
    tools = _uv_out(uv, "tool", "dir")
    if tools:
        try:
            under = Path(__file__).resolve().is_relative_to(Path(tools).resolve())
        except (OSError, ValueError):
            under = True
        if not under:
            die("this cs wasn't installed by `uv tool`, so it can't update itself; "
                f"re-run the installer: {_installer_command(ref, False)}")
    info(f"Updating cs from {REPO_URL} ({ref}) ...")
    rc = subprocess.run([uv, "tool", "install", "--force", "--python", "3.13",
                         f"git+{REPO_URL}@{ref}"]).returncode
    if rc != 0:
        die(f"update failed; re-run the installer: {_installer_command(ref, False)}", rc)
    bindir = _uv_out(uv, "tool", "dir", "--bin")
    new_cs = str(Path(bindir) / "cs") if bindir else None
    version = ""
    if new_cs:
        try:  # run the freshly installed binary, not this (old) process
            r = subprocess.run([new_cs, "--version"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
            version = (r.stdout or "").strip() if r.returncode == 0 else ""
        except OSError:
            pass
    commit = _resolved_commit(ref)
    where = f"{ref} @ {commit[:12]}" if commit else ref
    info(f"Updated: {version or 'cs (version check failed)'} ({where})")


@app.command()
def doctor() -> None:
    """Check that sbx, git and the kit are set up."""
    ok = True

    def check(label: str, good: Optional[bool], detail: str = "") -> None:
        """good=None is a note: shown with `·`, doesn't fail the check."""
        nonlocal ok
        ok &= good is not False
        mark = "·" if good is None else ("✓" if good else "✗")
        typer.echo(f"{mark} {label}" + (f"  {detail}" if detail else ""))

    sbx_path = exe.find("sbx")
    has_sbx = sbx_path is not None
    check("sbx on PATH", has_sbx, sbx_path or "")
    try:
        sbx.require()
    except sbx.SbxError as e:
        check("sbx usable", False, str(e))
        has_sbx = False
    if has_sbx:
        v = sbx.run("version", capture=True, check=False)
        check("sbx version", v.returncode == 0, (v.stdout or "").strip().splitlines()[0] if v.stdout else "")
        try:
            check("sbx daemon reachable", True, f"{len(sbx.list_sandboxes())} sandbox(es)")
        except sbx.SbxError as e:
            check("sbx daemon reachable", False, str(e))
    check("git on PATH", exe.find("git") is not None, exe.find("git") or "")
    check("kit present", (config.KIT_DIR / "dev-tools.yaml").exists(), str(config.KIT_DIR))
    check("stacks present", bool(tools.stacks()), ", ".join(tools.stacks()))
    config.ensure()
    check("config dir", True, str(config.CONFIG_DIR))
    check("cache dir", True, str(config.cache_dir()))
    try:
        check("workspace root", True, str(config.workspace_root()))
    except config.ConfigError as e:
        check("workspace root", False, str(e))
    try:
        configured = config.agent()
        check("agent", True, f"{configured} ({agents.label(configured)})")
        if has_sbx:
            good, detail = agent_login(configured)
            check(f"{configured} login", good, detail)
    except config.ConfigError as e:
        check("agent", False, str(e))
    raise typer.Exit(0 if ok else 1)


def agent_login(agent: str) -> tuple[Optional[bool], str]:
    """Is the agent's service secret stored (globally, or for some sandbox)? -> (ok, detail)

    ok is None (a note, not a failure) for a Claude login that hasn't happened yet: a Claude account
    (Pro/Max/Team/Enterprise) logs in inside the first sandbox, and sbx keeps that login for all of them."""
    service = agents.SERVICES[agent]
    try:
        found = any(n == service for _, n in sbx.secret_names())
    except sbx.SbxError as e:
        return False, f"could not list secrets: {e}"
    if found:
        return True, f"`{service}` secret present"
    if agent == "claude":
        return None, ("not logged in yet: run `cs .` in a project and log in inside Claude (`/login`); "
                      "sbx keeps that login for every sandbox. With an API key: `sbx secret set anthropic`")
    return False, f"no `{service}` secret; run `sbx secret set {service}` once (global; the host keeps the credential)"


@app.command("config")
def config_cmd() -> None:
    """Print config file locations."""
    config.ensure()
    typer.echo(f"config:    {config.CONFIG_FILE}")
    typer.echo(f"baseline:  {config.BASELINE_FILE}")
    typer.echo(f"projects:  {config.PROJECTS_DIR}/<folder>-<path-hash>.txt")
    typer.echo(f"state:     {config.STATE_FILE}")
    typer.echo(f"copies:    {config.cache_dir() / 'repos'}/<folder>-<path-hash>")
    typer.echo(f"kit:       {config.KIT_DIR}")
