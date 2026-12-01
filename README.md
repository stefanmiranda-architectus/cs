# claude-sandbox (`cs`)

Run Claude Code in a [Docker Sandbox](https://docs.docker.com/ai/sandboxes/) (`sbx`),
one sandbox per project, with a default dev-tools kit and per-project network allowlists.

## Install

Linux / macOS:
```bash
uv tool install --editable ~/workspace/claude-dev-sandbox   # edits here apply immediately
cs doctor
```

Windows (PowerShell):
```powershell
winget install astral-sh.uv
uv tool install --editable $HOME\workspace\claude-dev-sandbox
cs doctor
```

Requires the `sbx` CLI (Docker Sandboxes, signed in), git with `user.name`/`user.email`
set, and `uv`. The secret scan uses `gitleaks` if it's on your PATH, otherwise Docker
(`ghcr.io/gitleaks/gitleaks`). Config lives in `%APPDATA%\claude-sandbox` on Windows.

## Usage

```bash
cs new billing-api                          # ~/workspace/billing-api, git init + first commit, start sandbox
cs new billing-api --clone <git-url>        # clone on the host instead
cd ~/workspace/existing-repo && cs          # existing repo: start or re-attach its sandbox
cs open ~/some/repo -- --continue           # a given path; args after -- go to claude
cs open -d .                                # create/prepare without attaching

cs up [service...]                          # start the project's docker compose services in the sandbox
cs down [-v]                                # stop them (-v also deletes their data)
cs ports 8000 5433:5432                     # reach sandbox ports from your host (localhost); `cs ports` lists

cs scan [--files]                           # look for secrets in git history (what a sandbox receives)
cs secrets import .env                      # per variable: broker / dev value / pass / skip
cs secrets ls | cs secrets rm KEY

cs token                                    # let Claude push branches + open PRs (repo-scoped token)
cs token --rm                               # take that ability away again
cs fetch                                    # bring the agent's commits over (sandbox-<name>/* branches)
cs domain add api.stripe.com                # allow for this project (applied immediately)
cs domain add internal.example.com --all    # allow for every sandbox
cs domain rm api.stripe.com
cs domain ls                                # rules for this project, with where each comes from
cs blocked                                  # recent network log for this project

cs ls | cs stop | cs rm | cs rebuild        # lifecycle (default: current dir); rm/rebuild fetch commits first
cs config                                   # where config lives
```

## How it works

**Clone mode (default).** The sandbox gets its own clone of your repo; your folder is
mounted **read-only** inside it. The agent commits on a branch inside the
sandbox and you pull its work with `cs fetch` (git remote `sandbox-<name>`), then review
and merge as you would a colleague's branch. Consequences:

- The agent only sees **committed** work. Commit first, then have it `git fetch host`.
- Gitignored files (`.env`, local config) never enter the sandbox.
- Unfetched commits are lost when the sandbox is removed; `cs rm`/`cs rebuild` fetch first,
  and fetched branches survive under `refs/sandboxes/<name>/*`.
- The project must be a git repo with at least one commit (`cs new` does this for you).

Inside the sandbox, `origin` is your GitHub repo (SSH URLs are rewritten to HTTPS) and
`host` is your read-only local copy, so Claude can pick up commits you haven't pushed.

**Letting Claude push and open PRs.** Run `cs token` in the project and paste a
[fine-grained token](https://github.com/settings/personal-access-tokens/new) with:

- *Repository access:* only this repository
- *Permissions:* Contents read/write, Pull requests read/write (Metadata read is automatic)

The token is stored by sbx on your host, scoped to that one sandbox (deleted with it).
The sandbox only sees a placeholder in `GH_TOKEN`; the sbx proxy swaps in the real token
on requests to GitHub. Claude is told to push feature branches (named like the repo's existing ones) and open PRs with
`gh pr create`, never to push `main` or merge. That is guidance, so also **protect your
default branch on GitHub** (require a PR with review, block force pushes and deletion);
with a repo-scoped token, that makes "open a PR" the worst it can do.

`cs open --mount` bind-mounts the folder writable instead. Avoid it: the agent could then
plant git hooks, `.envrc`, editor tasks or package scripts that run **on your host**.

**The sandbox is the security boundary.** Claude runs with permission prompts off and has
root inside the sandbox. What protects you is the isolation: the read-only source, no
host credentials, and deny-by-default networking. The deny rules in `managed-settings.json`
and the guidance in the kit's `CLAUDE.md` are guardrails against accidents, not
enforcement: a determined or prompt-injected agent can bypass them (e.g. `cat .env`).
So: **don't keep real secrets in the repo** (`.env` with production credentials etc.).

**Secrets.** Before a sandbox is first created, `cs` scans the repo's git history with
gitleaks (`scan_on_create` in `config.toml`, or `--no-scan`), including deleted files,
since everything committed ends up in the clone. Rotate anything real it finds.

Your app inside the sandbox gets its environment from `cs secrets import .env`, which
goes through each variable:

- **broker** (API keys, bearer tokens): the real value stays on your host. The sandbox
  gets a placeholder, and the sbx proxy replaces it in **HTTP headers** sent to the hosts
  you name (those hosts are added to the project's allowlist). Not in query strings or
  request bodies.
- **dev value** (database URLs and anything else that can't be brokered): a dev-only
  replacement, e.g. `postgres://postgres:postgres@localhost:5432/app` for the compose DB.
- **pass** (plain config like `LOG_LEVEL`): passed as-is.

Plain values are kept in `projects/<folder>-<hash>.env` (mode 600) and passed to each
Claude session; brokered ones are stored by sbx. Values are never printed.

**Docker Compose.** Each sandbox has its own Docker engine. `cs up` starts the project's
committed compose file inside the sandbox (nothing starts automatically), reached on
`localhost` from inside, as on your machine. `cs ports` publishes a port to your host.
Data in volumes survives `cs stop`, not `cs rm`/`cs rebuild`. Claude can also run
`docker compose` itself. Docker Hub pulls are allowed; other registries need
`cs domain add`.

**Network.** Egress is deny-by-default. The base claude kit and the dev-tools kit allow
Anthropic, PyPI, npm, GitHub and AWS/Azure auth; anything else must be added with
`cs domain add` (or Docker Hub image pulls, which the kit allows). Every allowed host is a possible exfiltration route, so prefer exact hosts.

Sandboxes are named `claude-<folder>` (a hash suffix is added on collisions). `cs`
reuses an existing sandbox bound to the same path. It refuses to sandbox `/`, your home
directory (or any parent of it) and anything containing its config directory.

## Configuration (`~/.config/claude-sandbox/`, or `$CS_CONFIG_DIR`)

| File | Purpose |
|---|---|
| `config.toml` | `workspace = "~/workspace"`: where `cs new` creates projects |
| `baseline-domains.txt` | Domains allowed for every sandbox (global sbx rules) |
| `projects/<folder>-<hash>.txt` | Domains for one project, keyed by its full path |
| `projects/<folder>-<hash>.env` | Plain/dev env values for one project (mode 600) |
| `state.json` | Which rules `cs` applied, so removals can be revoked |

`config.toml` also has `scan_on_create = true`. `$CS_CONFIG_DIR` (absolute) overrides
the location.

These live outside every project, so the agent can't change its own allowlist. You can
edit the domain files by hand: on the next `cs` launch, new entries are allowed and
removed entries are revoked. Rules you added directly with `sbx policy` are left alone.

## The kit (`src/claude_sandbox/kit/dev-tools/`)

Every sandbox is created with this sbx mixin:

| File | Purpose |
|---|---|
| `dev-tools.yaml` | Kit manifest: network allowlist (install/runtime) and install hook |
| `dev-tools.dockerfile` | Files layered into the image (careful with `COPY --chmod`; see comment) |
| `install.sh` | Python, uv, Node + TypeScript, AWS CLI v2, Azure CLI (LF line endings) |
| `managed-settings.json` | Claude Code managed settings: guardrail deny rules |
| `CLAUDE.md` | Managed CLAUDE.md describing the sandbox and workflow to Claude |

After changing the kit, run `cs rebuild` in a project to recreate its sandbox.

## Development

```bash
uv run --group dev pytest -q
```

CI (`.github/workflows/ci.yml`) runs the tests on Ubuntu and Windows. They cover the
parts that don't need `sbx`; sandbox behaviour is tested by hand.
