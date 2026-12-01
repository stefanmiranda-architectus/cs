"""cs — run Claude Code in a Docker Sandbox, one sandbox per project."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

import typer

from . import __version__, config, sbx, scan as scanner, envsecrets as secrets

app = typer.Typer(
    help="Run Claude Code in Docker Sandboxes (sbx), one sandbox per project.\n\n"
         "Run `cs` with no command to start or re-attach the sandbox for the current directory.",
    no_args_is_help=False,
    add_completion=True,
    rich_markup_mode=None,
)
domain_app = typer.Typer(help="Manage network domains allowed for a project's sandbox.")
app.add_typer(domain_app, name="domain")
secrets_app = typer.Typer(help="Manage secrets and environment variables for a project's sandbox.")
app.add_typer(secrets_app, name="secrets")

PASSTHROUGH = {"allow_extra_args": True, "ignore_unknown_options": True}


def die(msg: str, code: int = 1) -> None:
    typer.secho(f"error: {msg}", fg="red", err=True)
    raise typer.Exit(code)


def info(msg: str) -> None:
    typer.secho(msg, fg="cyan", err=True)


def warn(msg: str) -> None:
    typer.secho(f"warning: {msg}", fg="yellow", err=True)


# ---- git helpers ----------------------------------------------------------------

def git(path: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(path), *args], text=True, capture_output=True, check=check)


def repo_root(path: Path) -> Optional[Path]:
    r = git(path, "rev-parse", "--show-toplevel")
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 else None


def remote_name(sandbox: str) -> str:
    return f"sandbox-{sandbox}"


def fetch_sandbox_commits(path: Path, sandbox: str) -> bool:
    """Fetch the agent's commits from a clone-mode sandbox. Returns True if fetched."""
    remote = remote_name(sandbox)
    if git(path, "remote", "get-url", remote).returncode != 0:
        return False
    r = git(path, "fetch", "--quiet", remote)
    if r.returncode != 0:
        warn(f"could not fetch {remote}: {r.stderr.strip()}")
        return False
    return True


# ---- path safety ----------------------------------------------------------------

def check_project_path(path: Path) -> Path:
    path = path.expanduser().resolve()
    if not path.is_dir():
        die(f"{path} is not a directory")
    home = Path.home().resolve()
    cfg = config.CONFIG_DIR.resolve()
    if path in {Path("/"), home} or path in home.parents or path == cfg or path in cfg.parents or cfg in path.parents:
        die(f"refusing to sandbox {path}: it is (or contains) your home or cs config directory")
    if ":" in str(path)[len(path.drive):]:
        die(f"{path} contains ':', which sbx treats as a mount separator; rename the folder")
    return path


def target(name_or_path: Optional[str]) -> tuple[str, Optional[Path]]:
    """Resolve an argument (sandbox name, path, or nothing = cwd) to (sandbox, project path)."""
    path = Path(name_or_path or ".").expanduser()
    if path.is_dir():
        path = path.resolve()
        return sbx.name_for(path), path
    if name_or_path:
        box = sbx.get(name_or_path)
        if box:
            return box.name, (Path(box.workspaces[0]) if box.workspaces else None)
    die(f"'{name_or_path}' is neither a directory nor a sandbox")


# ---- network domains --------------------------------------------------------------

def reconcile(scope: str, desired: list[str]) -> list[str]:
    """Make live rules in `scope` match `desired`, only touching rules cs itself added.
    Returns hosts in `desired` that are now live. Raises SbxError on failure."""
    sandbox = scope.split(":", 1)[1] if scope.startswith("sandbox:") else None
    state = config.load_state()
    applied = set(state.get(scope, []))
    live = sbx.allowed_in_scope(scope)
    for host in desired:
        if host not in live:
            sbx.allow(host, sandbox=sandbox)
            info(f"Allowed {host} ({'all sandboxes' if not sandbox else sandbox})")
    for host in sorted(applied - set(desired)):
        if host in live:
            sbx.disallow(host, sandbox=sandbox)
            info(f"Revoked {host} ({'all sandboxes' if not sandbox else sandbox})")
    state[scope] = list(desired)
    config.save_state(state)
    return desired


def sync_domains(name: str, project: Path) -> None:
    try:
        reconcile("global", config.read_domains(config.BASELINE_FILE))
        reconcile(f"sandbox:{name}", config.read_domains(config.project_file(project)))
    except sbx.SbxError as e:
        warn(f"could not apply domain lists: {e}")


# ---- launching --------------------------------------------------------------

_GITHUB_URL = re.compile(
    r"^(?:https://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


def github_repo(path: Path) -> Optional[str]:
    """owner/repo of the project's GitHub remote (origin preferred), if any."""
    remotes = [r for r in git(path, "remote").stdout.split() if not r.startswith("sandbox-")]
    for remote in sorted(remotes, key=lambda r: r != "origin"):
        m = _GITHUB_URL.match(git(path, "remote", "get-url", remote).stdout.strip())
        if m:
            return m.group("repo")
    return None


def has_github_token(name: str) -> bool:
    try:
        return (name, "github") in sbx.secret_names(name)
    except sbx.SbxError:
        return False


HOST_SOURCE = "/run/sandbox/source"  # where sbx mounts the host repo (read-only) in clone mode


def setup_sandbox_git(name: str, path: Path) -> None:
    """In a clone-mode sandbox: commit as the developer, reach GitHub over HTTPS with the
    proxy-injected token (SSH URLs are rewritten), and add a `host` remote for the
    developer's read-only local repo. Idempotent."""
    def sx(*args: str) -> bool:
        return sbx.run("exec", name, *args, capture=True, check=False).returncode == 0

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
    # sbx exec starts in the sandbox's workspace (the clone), so no host path is needed
    # here; host paths (e.g. C:\\... on Windows) don't exist inside the Linux sandbox.
    has_origin = sx("git", "remote", "get-url", "origin")
    if has_origin and not sx("git", "remote", "set-url", "host", HOST_SOURCE):
        ok &= sx("git", "remote", "add", "host", HOST_SOURCE)
    if not ok:
        warn(f"could not fully configure git inside {name}; pushing from the sandbox may not work")
    repo = github_repo(path)
    if repo and not has_github_token(name):
        info(f"To let Claude push branches and open PRs on {repo}, run `cs token` "
             "(a fine-grained token scoped to that repo).")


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
        findings = scanner.scan(path, history=True, worktree=mount)
    except scanner.ScannerUnavailable as e:
        warn(f"secret scan skipped: {e}")
        return
    if not findings:
        info("No secrets found.")
        return
    warn(f"{len(findings)} possible secret(s) in what the sandbox would receive"
         + (" (git history, including deleted files)" if not mount else "") + ":")
    print_findings(findings)
    typer.echo("Rotate real credentials that were ever committed; deleting them later doesn't remove them "
               "from history.", err=True)
    if not typer.confirm("Create the sandbox anyway?", default=False, err=True):
        raise typer.Exit(1)


def create(name: str, path: Path, mount: bool) -> None:
    args = ["create", "claude", "--kit", str(config.KIT_DIR), "--name", name]
    if mount:
        warn("--mount: the project folder is writable from the sandbox. The agent can plant git hooks, "
             ".envrc, editor tasks etc. that run on your host. Prefer the default clone mode.")
    else:
        args.append("--clone")
    info(f"Creating sandbox {name} for {path} (first run installs tools; a few minutes)")
    try:
        sbx.run(*args, str(path))
    except sbx.SbxError as e:
        die(str(e))
    if not mount:
        info(f"Clone mode: the agent works on its own copy. Bring its commits over with `cs fetch` "
             f"(git remote '{remote_name(name)}').")
        setup_sandbox_git(name, path)


COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")


def compose_file(path: Path, mount: bool) -> Optional[str]:
    """The compose file the sandbox will see: committed files in clone mode, any file with --mount."""
    tracked = set() if mount else set(git(path, "ls-files", "--", *COMPOSE_FILES).stdout.split())
    for f in COMPOSE_FILES:
        if (f in tracked) if not mount else (path / f).is_file():
            return f
    if not mount and any((path / f).is_file() for f in COMPOSE_FILES):
        warn("a compose file exists but isn't committed, so the sandbox can't see it")
    return None


def compose(name: str, path: Path, mount: bool, *args: str) -> int:
    f = compose_file(path, mount)
    if not f:
        die(f"no committed compose file ({', '.join(COMPOSE_FILES)}) in {path}")
    return sbx.run("exec", name, "docker", "compose", "-f", f, *args, check=False).returncode


def launch(path: Path, claude_args: list[str], attach: bool = True, mount: bool = False,
           scan: bool = True) -> None:
    config.ensure()
    path = check_project_path(path)
    if not mount:
        root = repo_root(path)
        if root is None:
            die(f"{path} is not a git repository. Clone mode needs one:\n"
                f"  git -C {path} init && git -C {path} add -A && git -C {path} commit -m 'Initial commit'\n"
                f"or use `cs open --mount` to bind-mount it writable (less safe).")
        if root != path:
            info(f"Using repository root {root}")
            path = check_project_path(root)
        if git(path, "rev-parse", "--verify", "-q", "HEAD").returncode != 0:
            die(f"{path} has no commits yet; clone mode needs at least one "
                f"(git -C {path} commit --allow-empty -m 'Initial commit')")
        if git(path, "status", "--porcelain").stdout.strip():
            warn("you have uncommitted changes; the sandbox only sees committed work "
                 "(commit them, then run `git fetch origin` inside the sandbox).")
    name = sbx.name_for(path)
    if not sbx.get(name):
        if scan:
            precreate_scan(path, mount)
        create(name, path, mount)
    sync_domains(name, path)
    if not attach:
        if claude_args:
            warn("claude arguments are ignored with --detach")
        info(f"Sandbox {name} is ready; attach with `cs open {path}`")
        return
    sbx.exec_("run", "--name", name, *secrets.run_args(name, path),
              *(["--", *claude_args] if claude_args else []))


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", help="Show version and exit."),
) -> None:
    if version:
        typer.echo(f"cs {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        launch(Path.cwd(), [])


@app.command("open", context_settings=PASSTHROUGH)
def open_cmd(
    tokens: Optional[List[str]] = typer.Argument(None, metavar="[PATH] [CLAUDE_ARGS]...",
                                                 help="Project directory (default: current), then args for claude."),
    detach: bool = typer.Option(False, "--detach", "-d", help="Create/prepare the sandbox but don't attach."),
    mount: bool = typer.Option(False, "--mount", help="Bind-mount the folder writable instead of clone mode (less safe)."),
    no_scan: bool = typer.Option(False, "--no-scan", help="Skip the secret scan when creating a sandbox."),
) -> None:
    """Start or re-attach the sandbox for PATH. e.g. `cs open . -- --continue`"""
    tokens = list(tokens or [])
    path = Path(".")
    if tokens and not tokens[0].startswith("-") and Path(tokens[0]).expanduser().is_dir():
        path = Path(tokens.pop(0))
    if tokens and tokens[0] == "--":
        tokens.pop(0)
    launch(path, tokens, attach=not detach, mount=mount, scan=not no_scan)


@app.command()
def new(
    name: str = typer.Argument(..., help="Project folder name, created under the workspace root."),
    clone: Optional[str] = typer.Option(None, "--clone", help="Git URL to clone instead of git init."),
    no_start: bool = typer.Option(False, "--no-start", help="Create the project but don't start a sandbox."),
) -> None:
    """Create a new project folder + git repo and start its sandbox."""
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
        if subprocess.run(["git", "clone", "--", clone, str(path)]).returncode != 0:
            die("git clone failed")
    else:
        path.mkdir()
        git(path, "init", "-q", check=True)
        r = git(path, "commit", "--allow-empty", "-q", "-m", "Initial commit")
        if r.returncode != 0:
            die(f"created {path} but the initial commit failed (is git user.name/email set?):\n{r.stderr.strip()}")
        info(f"Created {path} (git init + initial commit)")
    if not no_start:
        launch(path, [])


# ---- lifecycle ----------------------------------------------------------------

@app.command("ls")
def ls() -> None:
    """List sandboxes."""
    sbx.exec_("ls")


@app.command()
def fetch(sandbox: Optional[str] = typer.Argument(None, help="Sandbox name or project path (default: current dir).")) -> None:
    """Fetch the agent's commits from a clone-mode sandbox into your repo."""
    name, path = target(sandbox)
    if path is None or not fetch_sandbox_commits(path, name):
        die(f"no git remote '{remote_name(name)}' in {path} (is {name} a clone-mode sandbox?)")
    typer.echo(git(path, "branch", "-r", "--list", f"{remote_name(name)}/*").stdout.rstrip())
    info(f"Merge or check out e.g.  git switch -c <branch> {remote_name(name)}/<branch>")


@app.command()
def stop(sandbox: Optional[str] = typer.Argument(None, help="Sandbox name or project path (default: current dir).")) -> None:
    """Stop a sandbox (it can be resumed with `cs`)."""
    sbx.exec_("stop", target(sandbox)[0])


def _remove(name: str, path: Optional[Path]) -> None:
    if path is not None and fetch_sandbox_commits(path, name):
        info(f"Fetched the agent's commits first (kept under refs/sandboxes/{name}/*)")
    sbx.run("rm", "-f", name)
    info(f"Removed {name}")


@app.command()
def rm(
    sandbox: Optional[str] = typer.Argument(None, help="Sandbox name or project path (default: current dir)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
) -> None:
    """Delete a sandbox. The project folder and its domain list are kept."""
    name, path = target(sandbox)
    if not sbx.get(name):
        die(f"no sandbox named {name}")
    if not yes:
        typer.confirm(f"Delete sandbox {name}? (its commits are fetched first; project files are not touched)",
                      abort=True)
    _remove(name, path)


@app.command()
def rebuild(
    path: Path = typer.Argument(Path("."), help="Project directory (default: current)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
    mount: bool = typer.Option(False, "--mount", help="Recreate in bind-mount mode instead of clone mode."),
) -> None:
    """Delete and recreate a project's sandbox with the current kit."""
    path = check_project_path(path)
    name = sbx.name_for(path)
    if sbx.get(name):
        if not yes:
            typer.confirm(f"Delete and recreate sandbox {name}? (its commits are fetched first)", abort=True)
        _remove(name, path)
    launch(path, [], mount=mount)


@app.command()
def token(
    project: Path = typer.Argument(Path("."), help="Project directory (default: current)."),
    remove: bool = typer.Option(False, "--rm", help="Remove the project's GitHub token instead."),
) -> None:
    """Store a repo-scoped GitHub token for this project's sandbox, so Claude can push and open PRs.

    Create a fine-grained token at https://github.com/settings/personal-access-tokens/new with
    access to ONLY this repository and permissions: Contents (read/write), Pull requests
    (read/write). The token stays on your host; the sbx proxy injects it into requests to
    GitHub, and the sandbox only ever sees a placeholder.
    """
    path, name = _project(project)
    if not sbx.get(name):
        die(f"no sandbox for {path} yet; run `cs open -d {path}` first")
    if remove:
        sbx.run("secret", "rm", "github", "--sandbox", name, "-f", check=False)
        info(f"Removed the GitHub token for {name}")
        return
    repo = github_repo(path)
    if not repo:
        die(f"{path} has no GitHub remote; add one (git remote add origin https://github.com/OWNER/REPO.git)")
    try:
        if (("global", "github") in sbx.secret_names()):
            warn("a GLOBAL github secret exists (`sbx secret ls -g`); it applies to every sandbox. "
                 "Consider removing it: sbx secret rm github -g")
    except sbx.SbxError:
        pass
    typer.echo(f"Paste a fine-grained token with access to ONLY {repo}\n"
               f"(Contents: read/write, Pull requests: read/write). Create one at:\n"
               f"  https://github.com/settings/personal-access-tokens/new\n", err=True)
    # Let sbx prompt for the token itself, so cs never sees or passes the value.
    if subprocess.run(["sbx", "secret", "set", "github", "--sandbox", name, "--force"]).returncode != 0:
        die("sbx secret set failed")
    setup_sandbox_git(name, path)
    info(f"Stored. Claude in {name} can now push branches to origin ({repo}) and open PRs with `gh`.")
    info("Protect your default branch on GitHub (require PR review, block force pushes).")


@app.command("scan")
def scan_cmd(
    project: Path = typer.Argument(Path("."), help="Project directory (default: current)."),
    files: bool = typer.Option(False, "--files", help="Also scan the working tree, including untracked/ignored files."),
) -> None:
    """Scan a repo for secrets with gitleaks: its git history (what a sandbox receives)."""
    path = project.expanduser().resolve()
    if not path.is_dir():
        die(f"{path} is not a directory")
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
        typer.echo("\nOnly committed content is scanned (that's what a clone-mode sandbox gets). "
                   "Gitignored files like .env never enter the sandbox.", err=True)
    raise typer.Exit(1)


def _compose_target(project: Path) -> tuple[str, Path, bool]:
    path, name = _project(project)
    box = sbx.get(name)
    if not box:
        die("no sandbox for this project yet; run `cs open -d` first")
    mount = git(path, "remote", "get-url", remote_name(name)).returncode != 0
    return name, path, mount


@app.command()
def up(
    services: Optional[List[str]] = typer.Argument(None, help="Services to start (default: all)."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
) -> None:
    """Start the project's docker compose services inside its sandbox."""
    name, path, mount = _compose_target(project)
    rc = compose(name, path, mount, "up", "-d", "--wait", *(services or []))
    if rc != 0:
        die(f"`docker compose up` failed (exit {rc}); if an image pull was blocked, see `cs blocked`", rc)
    info("Services are up. Publish a port to your host with e.g. `cs ports 8000`.")


@app.command()
def down(
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
    volumes: bool = typer.Option(False, "--volumes", "-v", help="Also delete the services' data volumes."),
) -> None:
    """Stop the project's docker compose services (data is kept unless --volumes)."""
    name, path, mount = _compose_target(project)
    raise typer.Exit(compose(name, path, mount, "down", *(["--volumes"] if volumes else [])))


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
        die(f"no sandbox for this project yet; run `cs open -d` first")
    args = ["ports", name]
    for spec in specs or []:
        if not re.fullmatch(r"(\d{1,5}:)?\d{1,5}(/(tcp|udp))?", spec):
            die(f"invalid port spec {spec!r}; use PORT or HOST_PORT:SANDBOX_PORT")
        if ":" not in spec:
            port, _, proto = spec.partition("/")
            spec = f"{port}:{port}" + (f"/{proto}" if proto else "")
        args += ["--unpublish" if remove else "--publish", spec]
    try:
        out = sbx.run(*args, capture=True).stdout.strip()
    except sbx.SbxError as e:
        die(str(e))
    if out:
        typer.echo(out)


# ---- domains ------------------------------------------------------------------

def _project(project: Path) -> tuple[Path, str]:
    path = project.expanduser().resolve()
    if not path.is_dir():
        die(f"{path} is not a directory")
    root = repo_root(path)
    if root:
        path = root
    return path, sbx.name_for(path)


@domain_app.command("add")
def domain_add(
    host: str = typer.Argument(..., help="Host, e.g. api.stripe.com, *.example.com, host:443"),
    all_: bool = typer.Option(False, "--all", help="Add to the baseline for every sandbox."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
) -> None:
    """Allow HOST for this project (or all sandboxes with --all) and apply it now."""
    try:
        host = config.validate_host(host)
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
    applied = host in config.load_state().get(scope, [])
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
                src = "kit (claude base + dev-tools)"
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


def _ask_hosts(key: str) -> list[str]:
    while True:
        raw = typer.prompt(f"  Host(s) {key} is sent to, comma-separated (e.g. api.stripe.com)")
        try:
            return [config.validate_host(h) for h in raw.split(",") if h.strip()]
        except config.ConfigError as e:
            warn(str(e))


@secrets_app.command("import")
def secrets_import(
    env_path: Path = typer.Argument(Path(".env"), help="dotenv file to import (default: .env)."),
    project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current)."),
) -> None:
    """Go through a .env file and decide, per variable, how the sandbox gets it.

    broker: real value stays on your host; the sandbox sees a placeholder that the proxy
            swaps in HTTP headers sent to the hosts you name (API keys, bearer tokens).
    dev:    give a dev-only replacement value (e.g. a local database URL).
    pass:   pass the value as-is (fine for non-secret config).
    skip:   leave it out.
    Values are never printed. Gitignored .env files don't enter clone-mode sandboxes,
    so this is how the app inside gets its environment.
    """
    path, name = _existing_sandbox(project)
    env_path = env_path if env_path.is_absolute() else (Path.cwd() / env_path)
    if not env_path.is_file():
        die(f"{env_path} not found")
    entries = secrets.parse_dotenv(env_path.read_text())
    if not entries:
        die(f"no variables found in {env_path}")
    env = secrets.read_env(path)
    already = {b.env for b in secrets.brokered(name)}
    hosts_added: list[str] = []
    labels = {"secret": "looks secret", "connection": "URL with a password, can't be brokered",
              "plain": "looks like plain config", "empty": "empty"}
    for key, value in entries:
        kind = secrets.classify(key, value)
        if kind == "empty":
            continue
        choices = {"secret": "b/d/p/s", "connection": "d/p/s", "plain": "p/d/s"}[kind]
        default = {"secret": "b", "connection": "d", "plain": "p"}[kind]
        note = " (currently brokered)" if key in already else (" (currently set)" if key in env else "")
        typer.echo(f"\n{key}: {labels[kind]}{note}", err=True)
        choice = ""
        while choice not in choices.split("/"):
            choice = typer.prompt(f"  [b]roker [d]ev value [p]ass as-is [s]kip ({choices})",
                                  default=default).strip().lower()[:1]
        if choice == "s":
            continue
        if choice == "p" and kind != "plain":
            if not typer.confirm("  Pass the real value? Claude and anything in the sandbox can read it", default=False):
                continue
        if choice == "b":
            hosts = _ask_hosts(key)
            try:
                secrets.broker(name, key, value, hosts)
            except sbx.SbxError as e:
                warn(str(e))
                continue
            env.pop(key, None)
            for h in hosts:
                if config.add_domain(config.project_file(path), h, project=path):
                    hosts_added.append(h)
            info(f"  brokered for {', '.join(hosts)}")
        else:
            if choice == "d":
                value = typer.prompt("  Dev value")
            for b in secrets.brokered(name):
                if b.env == key:
                    secrets.unbroker(name, b)
            env[key] = value
            info("  saved")
    secrets.write_env(path, env)
    if hosts_added:
        try:
            reconcile(f"sandbox:{name}", config.read_domains(config.project_file(path)))
        except sbx.SbxError as e:
            warn(f"could not allow {', '.join(hosts_added)}: {e}")
    info(f"\nDone. Restart the session (`cs`) for the changes to reach Claude's environment.")


@secrets_app.command("ls")
def secrets_ls(project: Path = typer.Option(Path("."), "--project", "-p", help="Project directory (default: current).")) -> None:
    """List the project's brokered secrets and env variables (names only)."""
    path, name = _existing_sandbox(project)
    rows = [(b.env, "brokered", ", ".join(b.hosts)) for b in secrets.brokered(name)]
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
    for b in secrets.brokered(name):
        if b.env == key:
            secrets.unbroker(name, b)
            found = True
    env = secrets.read_env(path)
    if env.pop(key, None) is not None:
        secrets.write_env(path, env)
        found = True
    if not found:
        die(f"{key} is not set for {name}")
    info(f"Removed {key}. Restart the session (`cs`) for it to take effect.")


# ---- misc -----------------------------------------------------------------------

@app.command()
def doctor() -> None:
    """Check that sbx, git and the kit are set up."""
    ok = True

    def check(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= good
        typer.echo(f"{'✓' if good else '✗'} {label}" + (f"  {detail}" if detail else ""))

    has_sbx = shutil.which("sbx") is not None
    check("sbx on PATH", has_sbx)
    if has_sbx:
        v = sbx.run("version", capture=True, check=False)
        check("sbx version", v.returncode == 0, (v.stdout or "").strip().splitlines()[0] if v.stdout else "")
        try:
            check("sbx daemon reachable", True, f"{len(sbx.list_sandboxes())} sandbox(es)")
        except sbx.SbxError as e:
            check("sbx daemon reachable", False, str(e))
    check("git on PATH", shutil.which("git") is not None)
    check("kit present", (config.KIT_DIR / "dev-tools.yaml").exists(), str(config.KIT_DIR))
    config.ensure()
    check("config dir", True, str(config.CONFIG_DIR))
    try:
        check("workspace root", True, str(config.workspace_root()))
    except config.ConfigError as e:
        check("workspace root", False, str(e))
    raise typer.Exit(0 if ok else 1)


@app.command("config")
def config_cmd() -> None:
    """Print config file locations."""
    config.ensure()
    typer.echo(f"config:    {config.CONFIG_FILE}")
    typer.echo(f"baseline:  {config.BASELINE_FILE}")
    typer.echo(f"projects:  {config.PROJECTS_DIR}/<folder>-<path-hash>.txt")
    typer.echo(f"state:     {config.STATE_FILE}")
    typer.echo(f"kit:       {config.KIT_DIR}")
