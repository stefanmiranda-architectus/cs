# claude-sandbox (`cs`)

Run a coding agent (Claude Code or GitHub Copilot CLI) in a [Docker Sandbox](https://docs.docker.com/ai/sandboxes/) (`sbx`),
one sandbox per project, with a default dev-tools kit and per-project network allowlists.

## Quick start

1. **Prerequisites:** [Docker Sandboxes](https://docs.docker.com/ai/sandboxes/) (the `sbx` CLI,
   signed in) and git with `user.name`/`user.email` set.
2. **Install `cs`** (Windows: see [Install](#install)), then open a new terminal:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/stefanmiranda-architectus/cs/main/install.sh | sh
   ```
3. **Check your setup:** `cs doctor`. Every line should be ✓, except "claude login" before your
   first login (a `·` note, see step 4).
4. **Start a sandbox for your project:**
   ```bash
   cd ~/workspace/my-repo
   cs .
   ```
   The first time, this scans the repo for secrets, creates the project's sandbox and drops you
   into the agent. After that, `cs .` re-attaches to the same sandbox. A folder that isn't a git
   repo yet gets an offer to `git init` and make a first commit.

   **First time only: log in inside Claude.** Run `/login` (or follow Claude's prompt), choose your
   Claude account (Team/Enterprise/Pro/Max) and finish in the browser. On WSL no browser opens: copy
   the URL Claude prints. sbx keeps that login on your host and hands every sandbox a placeholder, so
   you won't log in again in this or any other sandbox. Using an API key instead? Run
   `sbx secret set anthropic` before step 4.
5. **Work with the agent like a colleague on another machine:**
   - It only sees what you have **committed**. Commit, then run `cs .` (or `cs sync`) to hand it over.
   - It commits on its own branch. Run `cs fetch` to bring its work over as
     `sandbox-claude-<folder>/*` branches, then review and merge them as usual
     (see [the FAQ](#faq-will-the-agents-branches-clutter-my-repo)).
   - `cs sync` does both at once, from your project folder: hands your commits over, fetches the agent's,
     and if you're on the branch the agent works on (say both are on `dev`), fast-forwards your `dev` to
     its commits. It never makes a merge commit, and leaves your branch alone if that could overwrite
     anything of yours.
   - Need a site it can't reach? `cs domain add <host>`. Need your app's env? `cs secrets import .env`.
   - Want it to read test output from a gitignored folder such as `data/`? `cs mount add data`
     (read-only; see [Read-only folders](#read-only-folders-test-data-and-other-output)).
6. **When you're done:** leave the agent as usual. `cs stop` stops the sandbox and `cs rm` deletes it
   (it fetches the agent's commits first).

The rest of this README covers the details. Read [How it works](#how-it-works) before you trust
the sandbox with anything sensitive.

## FAQ: will the agent's branches clutter my repo?

No. The agent works like a teammate on another machine: it commits on a feature branch in its own copy of
the repo, and you decide what to merge. It never commits to or pushes `main`.

**Branch names stay normal.** The agent names its branches the way your repo already does
(`feature/<topic>`, `fix/<topic>` ...), with no tool or sandbox prefix. A branch it pushes to GitHub is just
`feature/login-timeout`.

**`sandbox-claude-<folder>/` only exists on your machine.** It's the git *remote* that `cs fetch` uses, the
same way `origin/` is GitHub. So `cs fetch` gives you `sandbox-claude-my-repo/feature/login-timeout` next to
`origin/feature/login-timeout`:

- `git branch` doesn't list them, only `git branch -r` (or your git GUI's remotes section) does.
- `git push` never sends them to GitHub.
- Your own branches are never touched.

**Two ways to get the agent's work, pick one:**

- **Pull requests (least to manage).** Run `cs token` once per project (see
  [How it works](#how-it-works)). The agent pushes its branch to GitHub and opens a PR. Review and merge it
  like any teammate's PR; turn on *Automatically delete head branches* in the GitHub repo settings and the
  branch disappears on merge. Nothing to fetch locally.
- **Same branch.** You and the agent both work on, say, `dev`: run `cs sync` while on `dev` and your
  `dev` is fast-forwarded to the agent's commits (it prints how to review or undo that). If you both
  committed, it leaves your branch alone and prints the `git merge` to run.
- **Locally.** `cs fetch`, then look at and merge what you want:
  ```bash
  git log -p main..sandbox-claude-my-repo/feature/login-timeout
  git merge sandbox-claude-my-repo/feature/login-timeout
  ```

**Continuing an agent branch yourself?** Create your local branch from the fetched one and push it to GitHub
once with `-u`; after that a plain `git push` goes to GitHub:
```bash
git switch -c feature/login-timeout sandbox-claude-my-repo/feature/login-timeout
git push -u origin feature/login-timeout
```
(A bare `git switch feature/login-timeout` would make the branch track the *sandbox* when only the sandbox has
it, so a plain `git push` would not go to GitHub.)

**Cleaning up.** Fetched branches stay in your repo after `cs rm` (out of sight, never pushed), so the
agent's work survives the sandbox. Once you've merged what you want, `cs prune` deletes the fetched branches
of sandboxes that no longer exist, but only those whose commits are already on one of your branches, tags or
`origin`; it lists the rest and keeps them. `cs prune --dry-run` shows what it would do, `--force` deletes the
unmerged ones too (needed after a squash or rebase merge on GitHub, which creates new commits), and
`--sandbox claude-<folder>` cleans up a sandbox that still exists (`cs fetch` brings its branches back).

## Install

Linux / macOS:
```bash
curl -fsSL https://raw.githubusercontent.com/stefanmiranda-architectus/cs/main/install.sh | sh
```

Windows (PowerShell):
```powershell
irm https://raw.githubusercontent.com/stefanmiranda-architectus/cs/main/install.ps1 | iex
```

The installer sets up [uv](https://docs.astral.sh/uv/) if you don't have it (it brings its own
Python, so you need neither), installs `cs` into `~/.local/bin` (`%USERPROFILE%\.local\bin` on
Windows), adds that to your PATH and runs `cs doctor`. Open a new terminal afterwards. Prefer to
read the script first? Download it, read it, then run it. `CS_REF=<tag|commit>` installs a
specific version.

- Update: `cs self-update` (or `cs self-update --ref <tag>`)
- Uninstall: `uv tool uninstall claude-sandbox` (your config in `~/.config/claude-sandbox` and
  sandboxes are left alone; remove sandboxes first with `cs rm`)

Working on cs itself: `uv tool install --editable <checkout>` so edits apply immediately
(`cs self-update` then refuses and tells you to `git pull` instead).

Requires the `sbx` CLI (Docker Sandboxes, signed in; your agent's login is covered in
[Choosing the agent](#choosing-the-agent)), git with `user.name`/`user.email` set.
`cs` resolves `git`, `sbx`, `docker` and `gitleaks` once to absolute paths using a `PATH` without
`.`, empty or relative entries and without the current directory (so a planted `git.exe` in a project
can't run), and on Windows it needs the real `sbx.exe`: a `.cmd`/`.bat` shim is refused. The secret scan uses a recent `gitleaks` if it's on your PATH, otherwise Docker
(the digest-pinned `ghcr.io/gitleaks/gitleaks:v8.28.0` image, pulled on first use). Config lives in
`%APPDATA%\claude-sandbox` on Windows; clean repo copies live under the cache dir (see below).

## Usage

```bash
cs new billing-api                          # ~/workspace/billing-api, git init + first commit, start sandbox
cs new billing-api --clone <git-url>        # clone on the host instead
cs .                                        # this folder: attach to its sandbox, creating it if needed
cs                                          # same as `cs .`
cs ~/some/repo                              # same as `cs open ~/some/repo`
cs open ~/some/repo -- --continue           # a given path; args after -- go to the agent
cs open -d .                                # create/prepare without attaching
cs shell [PATH]                             # a bash shell in the sandbox instead of the agent
cs open --agent copilot .                   # new sandbox with GitHub Copilot CLI instead of Claude Code

cs up [service...]                          # start the project's docker compose services in the sandbox
cs down [-v]                                # stop them (-v also deletes their data)
cs ports 8000 5433:5432                     # reach sandbox ports from your host (localhost); `cs ports` lists

cs scan [--files]                           # look for secrets in git history (what a sandbox receives)
cs secrets import .env                      # per variable: broker / dev value / pass / skip
                                            # (again after editing it: asks only about new/changed ones)
cs secrets ls | cs secrets rm KEY
cs mount add data                           # show a gitignored folder to the sandbox, read-only + live
cs mount ls | cs mount rm data              # (new or removed folders apply from the next `cs rebuild`)
cs tools ls                                 # base tools, this project's extra tools, ready-made stacks
cs tools add dotnet                         # a ready-made stack (C#, NuGet)
cs tools add terraform                      # Terraform (latest, signature-verified)
cs tools add apt:graphviz apt:jq            # Debian packages
cs tools add ../our-kit                     # a team-maintained kit directory (outside the project)
cs tools rm dotnet                          # take it off the list (an installed one needs `cs rebuild`)

cs token                                    # let the agent push branches + open PRs (repo-scoped token)
cs token --rm                               # take that ability away again
cs sync                                     # both ways, without attaching: your commits in, the agent's out,
                                            # and your checked-out branch fast-forwarded to the agent's
cs fetch                                    # bring the agent's commits over (sandbox-<name>/* branches)
cs prune [--dry-run] [--force]              # delete merged fetched branches of removed sandboxes
cs domain add api.stripe.com                # allow for this project (applied immediately)
cs domain add internal.example.com --all    # allow for every sandbox
cs domain add 192.168.1.5 --private         # LAN / loopback / link-local addresses need --private
cs domain rm api.stripe.com
cs domain ls                                # rules for this project, with where each comes from
cs blocked                                  # recent network log for this project

cs ls | cs stop | cs rm | cs rebuild        # lifecycle (default: current dir); rm/rebuild fetch commits first
cs rebuild --agent copilot                  # recreate with another agent (an existing sandbox keeps its agent)
cs rm --force | cs rebuild --force          # proceed even if that fetch fails (unfetched commits are lost)
cs config                                   # where config lives
cs doctor                                   # sbx, git, kit, configured agent and its login
```

`cs fetch`, `cs rm`, `cs stop` take a sandbox name or a project path. An argument without a path
separator (and not `.`/`..`) that names an existing sandbox is that sandbox, even if a directory of the
same name exists here; write `./name` for the directory.

## Choosing the agent

Two agents are supported: **claude** (Claude Code, the default) and **copilot** (GitHub Copilot CLI).
Set `agent = "claude"` or `"copilot"` in `config.toml`, or pass `--agent` to `cs open`, `cs new` or
`cs rebuild`. The choice is made when a sandbox is **created** and recorded in `state.json`; an existing
sandbox keeps its agent (`cs open --agent X` on a sandbox with another agent warns and ignores it; switch with
`cs rebuild --agent X`, which fetches its commits first). Sandboxes recorded before this feature are Claude
sandboxes. Sandbox names stay `claude-<folder>` for both agents.

**Login (one time).** The credential stays on your host; the sandbox gets a placeholder that the
sbx proxy swaps in. Claude with a Claude account (Team/Enterprise/Pro/Max): log in once inside your first sandbox
(`/login` in Claude). The sbx proxy intercepts the login, stores the tokens on the host as a global `anthropic`
secret (`sbx secret ls` shows `oauth configured`) and refreshes them itself, so every sandbox, existing and new,
is logged in from then on. A Claude login on your host (`~/.claude`) is separate and not used. Claude with an API
key: `sbx secret set anthropic`. Copilot: `sbx secret set copilot` (a GitHub token with Copilot access).
`cs doctor` reports the configured agent and whether that secret exists (for Claude, a missing login is only a
note, since it happens inside the first sandbox).

| | Claude Code | GitHub Copilot CLI |
|---|---|---|
| Guardrails | `managed-settings.json` deny rules (patterns such as `git push *--force*`, `gh pr merge *`) | `--deny-tool` flags that `cs` adds to every `sbx run`: `terraform plan/apply/destroy`, `gh secret/release/api/auth`, `env`, `printenv`, and read/write of `.env*`, `*.pem`, `*.key`, `*.tfstate`, `secrets/**`, `~/.aws`, `~/.azure`, `~/.ssh` |
| Granularity | full command patterns | a shell rule matches the command and its **first** subcommand only: `git push --force`, `git push main`, `gh pr merge` can't be singled out without also blocking `git push` / `gh pr create`. Rely on **branch protection on GitHub** for those |
| Instructions | `/etc/claude-code/CLAUDE.md` (read automatically) | `/etc/cs-agent/AGENTS.md`, found through `COPILOT_CUSTOM_INSTRUCTIONS_DIRS=/etc/cs-agent` (set at creation and on every `sbx run`) |
| Commit attribution | disabled by managed settings | `copilot config includeCoAuthoredBy false`, run once after creation |
| Network | Anthropic + kit rules | `*.githubcopilot.com`, `copilot.github.com`, `github.com`, `api.github.com` ... (the copilot kit's rules) + kit rules |
| Runs as | `claude` in **auto** mode by default (see below) | `copilot --yolo` (prompts off; `--deny-tool` still wins) |

Both agents use the same kit, clone mode, `cs token`, `cs fetch`, domain lists and registry denies. In a
Copilot sandbox `GH_TOKEN` and `COPILOT_GITHUB_TOKEN` both hold the placeholder `proxy-managed`, and `cs token`
(which stores a sandbox-scoped `github` secret) leaves `GH_TOKEN` as it was; the real values are injected by the
proxy. As with Claude, the guardrails are accident protection, not enforcement.

## How it works

**Clone mode (default).** The sandbox gets its own git clone of your repo, made from a
**clean copy** that `cs` keeps for you, not from your folder. `sbx create --clone` mounts
its source folder read-only inside the sandbox *in full*, untracked and gitignored files
included (`.env`, `.git/config` ...) and its whole object store. So `cs` clones your project into its cache dir with
`git clone --no-local --no-checkout` (git data only, no working tree; **reachable objects only**: `--local`
would copy every object, including ones from `git stash -u`, add-then-reset blobs and amended-away commits) and
creates the sandbox from that. After each sync, objects no branch or tag reaches (and reflogs) are pruned from
the copy, and `refs/stash` never enters it. This is why gitignored and stashed files really never enter the sandbox: there
is nothing but reachable history to see. The copy lives in `$CS_CACHE_DIR`, else `$XDG_CACHE_HOME`, else `%LOCALAPPDATA%`
(Windows), else `~/.cache`, under `claude-sandbox/repos/<folder>-<path-hash>` (only absolute
overrides are used; never inside a project or the config dir).

On every launch `cs` syncs the copy from your project (all branches and tags, pruned; its
HEAD follows your current branch), and for an existing sandbox it then runs `git fetch host`
inside it: if the agent's checked-out branch has a matching `host/<branch>` and its working tree is
clean, it is **fast-forwarded** to your commits; if you and the agent have both committed
(diverged), nothing is changed and `cs` tells you to ask the agent to merge or rebase. `cs sync`
does the same without attaching, then also runs `cs fetch` (without ending an open agent session)
and fast-forwards your checked-out branch to the agent's branch of the same name, when that only
adds the agent's commits on top of yours. It never makes a merge commit, runs no git hooks, and
leaves your branch alone (printing the `git merge` to run yourself) when the update would overwrite
uncommitted changes or files git doesn't track (such as a gitignored `.env`), or when the agent changed
`.gitattributes`, `.lfsconfig` or `.gitmodules` (they control what git runs on checkout). It puts the
agent's files in your working tree without a review step, so it prints the `git log -p` to review
and the `git reset --keep` to undo, and warns when the agent changed files that can run code on your
machine when you open, build or test the project (`.envrc`, `.vscode/`, `package.json`,
`Makefile`, `*.csproj`, ...; a heuristic, not a guarantee). `cs fetch` alone never changes your branches.

The agent commits on a branch inside the sandbox and you pull its work with `cs fetch` (git
remote `sandbox-<name>`; `cs` starts the sandbox first, since sbx removes that remote while it
is stopped), then review and merge as you would a colleague's branch. Fetching treats the sandbox as untrusted:
every object is verified (`transfer.fsckObjects`), submodules are never fetched, `FETCH_HEAD` isn't written, the
`git://` protocol is allowed only for the sandbox's own git daemon, and `cs` refuses to fetch when the cache disk
or your project's disk has less than 1 GiB free. That free-space check is the only resource limit `cs` applies:
a sandbox can still fill its own disk or send a huge repository. `cs rm`/`cs rebuild` first **stop** the sandbox
(ending any session), start it without a session, fetch, then remove it. A per-copy lock file keeps concurrent
`cs` runs from racing on one copy. Consequences:

- The agent only sees **committed** work. Commit, then `cs` (or `cs sync`) hands it over.
- Unfetched commits are lost when the sandbox is removed; `cs rm`/`cs rebuild` fetch first
  and **abort if that fails** unless you pass `--force` (even with `-y`). Fetched branches survive in your repo as
  `refs/remotes/sandbox-<name>/*` (what `cs fetch` lists) and `refs/sandboxes/<name>/*` (verified with sbx 0.51:
  both exist after a fetch). Removing a sandbox also deletes its copy. Branch names come from the agent, so `cs`
  prints them escaped (anything outside `A-Za-z0-9._/-` as `\xNN`/`\uNNNN`) and shell-quotes suggested commands.
- The project must be a git repo with at least one commit (`cs new` does this for you).
- Git submodules and Git LFS are not handled specially.
- Sandboxes created by older versions of `cs` (bound directly to the project folder) still work but
  are "legacy": `cs` warns, never syncs or fetches them, and recommends `cs rebuild`.
- All git commands `cs` runs against your project disable hooks and fsmonitor and restrict
  protocols (`core.hooksPath`, `core.fsmonitor`, `protocol.allow`), so a hostile repo config can't run code.
  Git commands in the copy never look for a repository above it (a parent dotfiles repo is never mistaken for
  the copy), and a copy is only deleted when it lies strictly inside `<cache>/repos` and holds a `.git`.

Inside the sandbox, `host` is the copy (your committed work, `/run/sandbox/source`, read-only) and
`origin` is your GitHub repo (SSH URLs are rewritten to HTTPS; credentials in your remote URL are
stripped) or, without a GitHub remote, the same source.

**Letting the agent push and open PRs.** Run `cs token` in the project and paste a
[fine-grained token](https://github.com/settings/personal-access-tokens/new) with:

- *Repository access:* only this repository
- *Permissions:* Contents read/write, Pull requests read/write (Metadata read is automatic)

The token is stored by sbx on your host, scoped to that one sandbox (deleted with it).
The sandbox only sees a placeholder in `GH_TOKEN`; the sbx proxy swaps in the real token
on requests to GitHub. The agent is told to push feature branches (named like the repo's existing ones) and open PRs with
`gh pr create`, never to push `main` or merge. That is guidance, so also **protect your
default branch on GitHub** (require a PR with review, block force pushes and deletion);
with a repo-scoped token, that makes "open a PR" the worst it can do.

`cs open --mount` bind-mounts the folder writable instead (no copy, no sync, no `cs fetch` or
`cs token`; `cs` never runs git fetch on your host for it). Avoid it: the agent could then
plant git hooks, `.envrc`, editor tasks or package scripts that run **on your host**.

**Claude's permission mode.** Claude starts in **auto** mode: a classifier approves actions it
judges safe and asks about risky ones. Change the default with `claude_permission_mode` in
`config.toml`, or per session with `cs open --permission-mode <mode>`: `auto`, `acceptEdits` (file
edits go through, commands ask), `default` or `manual` (everything asks), `plan`, `dontAsk`, or
`bypassPermissions` (nothing asks). sbx always launches Claude with
`--dangerously-skip-permissions`, so for any mode other than `bypassPermissions` cs passes
`--settings` that disable bypass and set the mode; that also means you can't switch into bypass
from inside such a session (arguments you pass yourself after `--` can still override it).
Copilot always runs with `--yolo`; `--permission-mode` doesn't apply to it.

**The sandbox is the security boundary.** Whatever the mode, the agent has
root inside the sandbox. What protects you is the isolation: the clean read-only source, no
host credentials, and deny-by-default networking. The deny rules (`managed-settings.json` for Claude,
`--deny-tool` for Copilot) and the guidance in the kit's `AGENTS.md` are guardrails against accidents, not
enforcement: a determined or prompt-injected agent can bypass them (e.g. `cat .env`).
So: **don't keep real secrets in the repo** (`.env` with production credentials etc.).

**Secrets.** Only when a sandbox is first created does `cs` scan automatically; run `cs scan` any time
to scan again (new commits are not rescanned on later launches). The scan covers the repo's git history (all refs,
including deleted files, since everything committed ends up in the clone) with gitleaks
(`scan_on_create` in `config.toml`, or `--no-scan`). Rotate anything real it finds. The scan is
hardened: it always uses `cs`'s own config (default rules) and an empty ignore file, and ignores
`gitleaks:allow` comments, so a repo's `.gitleaks.toml`/`.gitleaksignore` can't hide findings. If
the scan can't run or fails, `cs` asks before creating the sandbox (default: no).

Your app inside the sandbox gets its environment from `cs secrets import .env`, which
goes through each variable:

- **broker** (API keys, bearer tokens, OAuth client secrets): the real value stays on your host, and
  `cs` asks whether to broker it as a **secret** or as a **token** (see below). The hosts you name are
  added to the project's allowlist.
- **dev value** (database URLs and anything else that can't be brokered): a dev-only
  replacement, e.g. `postgres://postgres:postgres@localhost:5432/app` for the compose DB.
- **pass** (plain config like `LOG_LEVEL`): passed as-is.

**Secret or token?** The sbx proxy swaps a secret's placeholder only in request **headers**, never in
query strings or bodies. So it depends on where your app sends the value:

| Your app sends it ... | Broker as |
|---|---|
| unchanged in a header (`Authorization: Bearer ...`, `X-Api-Key`) | secret |
| in the request body, e.g. an OAuth client secret (`AZURE_CLIENT_SECRET` with azure-identity) | token |
| Basic-auth encoded, or only used to sign requests (`AWS_SECRET_ACCESS_KEY`) | neither: use a dev value or pass it |

Names that contain `CLIENT_SECRET` default to token when the file also has the matching client ID
(`AZURE_CLIENT_ID`); everything else defaults to secret, and token is always offered. `*SECRET_ACCESS_KEY` is never
offered for brokering.

**Token mode.** `cs` exchanges the client secret on your host for a short-lived access token, and
brokers the token. It asks for the token endpoint (default from a tenant variable in the file: the secret's
prefix + `TENANT_ID`, or `AZURE_TENANT_ID`, if it holds a GUID or a `*.onmicrosoft.com` name; otherwise
give such a tenant or the full https token URL), the client ID (default from `AZURE_CLIENT_ID`), the scope (a short list
of common ones, or type one), the hosts, the variable name for the token (default `AZURE_ACCESS_TOKEN`) and
the refresh time (default `45m`). Then it fetches a token once to check the settings.

- The client secret is stored only on the host, in `tokens/<sandbox>-<TOKEN_VAR>.json` (mode 600). The
  sandbox never gets it: the source variable is not set there at all.
- sbx runs `python -I -m claude_sandbox.tokenhelper <that file>` on your host to get the token, and
  runs it again after each refresh time. The command contains no secret. It pins the Python that runs `cs`
  now: after reinstalling `cs` somewhere else, run `cs secrets import` again (it notices and asks again).
- The helper sends the credentials in the request body (`client_secret_post`). Providers that need Basic
  auth, or extra parameters such as Auth0's `audience`, are not supported.
- The token's lifetime must be longer than the refresh time (`cs` warns if it isn't and suggests one).
  After you rotate the secret and re-import, the sandbox can still hold the old token for up to one
  refresh time.
- Your app must change: instead of logging in with the client secret, send
  `Authorization: Bearer $AZURE_ACCESS_TOKEN` to the API. The variable holds a placeholder that the proxy
  swaps for the current token.
- **List only the API's own hosts** (for Power BI: `api.powerbi.com`). sbx 0.51 does not mask the real
  value in responses, so a host that echoes requests back would reveal it. This holds for secrets too.
- If the secret in the file changes, the next `cs secrets import` asks again. Press Enter through the
  prompts (they default to your earlier answers) and it just updates the secret.
- The agent doesn't have to guess variable names: at every session start `cs` writes
  `/etc/cs-agent/env-vars.md` in the sandbox (read-only to the agent), listing each brokered variable,
  the hosts it works for and how to send it, plus the names of plain variables. Names and hosts only,
  never values or placeholders.
- `cs secrets ls` shows these as `token`. `cs secrets rm` takes the token's name or the original
  variable's name, and also deletes the token file. `cs rm` and `cs rebuild` delete the sandbox's token files and token records, so the
  next import asks about those variables afresh. On Windows token mode is untested.
- A token is only for APIs that take a bearer token. Values must be at least 8 characters.

Plain values are kept in `projects/<folder>-<hash>.env.json` (mode 600, lossless); `cs`
generates `projects/<folder>-<hash>.env` (docker env-file format, literal `KEY=VALUE`) from it and
passes that to each agent session; brokered ones are stored by sbx. Values are never printed.
Variables whose names would break the sandbox or hijack its credentials (`GH_TOKEN`,
`ANTHROPIC_*`, proxy and CA settings, `PATH`, `GIT_*`, ...) are refused. Broker hosts must be exact
DNS hostnames (no wildcards, IPs, CIDR ranges or ports). Multi-line values and PEM blocks in a `.env` are skipped. **On Windows** there is
no mode 600: the file's privacy relies on your user profile's ACLs.

**Changed your `.env`? Run `cs secrets import .env` again.** It only asks about variables that are new,
whose value changed, or that the sandbox no longer has the way you chose. Your earlier choices (skip
included) are remembered, so to change how an unchanged variable is handled, use `--all` (asks about
every one) or `cs secrets rm KEY` first. When you re-broker a key, Enter keeps its current hosts.
Variables you deleted or emptied in the file, and ones with no record of where they came from, are
offered for removal (default: no); ones imported from another file are left alone. A value that became
multi-line can't be imported: `cs` says so, and the sandbox keeps the old value.
To tell what changed without storing brokered values, `cs` keeps a keyed fingerprint (HMAC-SHA256) of each
imported value in `projects/<folder>-<hash>.imports.json`; the key is `fingerprint.key` next to it in
the config dir (so it only helps if the imports file leaks on its own). As always, restart the session
(`cs`) for changes to reach the agent.

### Read-only folders (test data and other output)

Gitignored files never reach the sandbox, so the agent can't see, say, test-run output your tools
write to `data/`. `cs mount add data` changes that for one folder: the sandbox gets it **read-only**
and **live**, so files written on your host appear inside immediately. The agent finds it where it
expects it, at `data/` in its checkout (a symlink to `/mnt/cs/data`, which git inside the sandbox
ignores). It can't change anything there, not even as root; it writes its own analyses and temp files
inside the sandbox.

- The folder must be inside the project and **gitignored**, with nothing in it committed (cs refuses
  otherwise; add `data/` to `.gitignore` first). Folder names may use letters, digits, `.`, `_`, `-`.
- sbx only attaches folders when it **creates** a sandbox (and won't mount one inside the agent's
  clone, hence the symlink). For an existing sandbox, run `cs rebuild` once after `cs mount add`;
  `cs` reminds you on every launch until you do. A rebuild fetches the agent's commits first, but
  ends the current session and drops its uncommitted work, tools installed by hand and compose data.
- The folder is **not** scanned for secrets, and the agent can read all of it: keep credentials out.
- If the agent's checkout already has its own `data`, `cs` leaves it alone and tells you; the folder
  is still at `/mnt/cs/data`.
- `--mount` sandboxes see the whole project folder anyway, so `cs mount` doesn't apply to them.

**Docker Compose.** Each sandbox has its own Docker engine. `cs up` starts the project's
committed compose file inside the sandbox (nothing starts automatically), reached on
`localhost` from inside, as on your machine. `cs ports` publishes a port to your host.
Data in volumes survives `cs stop`, not `cs rm`/`cs rebuild`. The agent can also run
`docker compose` itself (compose finds the committed compose file inside the sandbox). Docker Hub
pulls are allowed; other registries need `cs domain add`.

**Network.** Egress is deny-by-default. The base agent kit (claude or copilot) and the dev-tools kit allow
the agent's API, PyPI, npm, GitHub and AWS/Azure auth; anything else must be added with
`cs domain add` (or Docker Hub image pulls, which the kit allows). Every allowed host is a possible exfiltration route, so prefer exact hosts.
Wildcards over public or shared-hosting suffixes (`*.co.uk`, `*.amazonaws.com` ...) and broad
IP ranges (shorter than /16 for IPv4, /48 for IPv6) are refused, and so are loopback, link-local, private
(RFC 1918, `100.64/10`, ULA) and unspecified addresses and `*.local`-style names, which reach your host or LAN,
unless you pass `--private` to `cs domain add`.

Tools added with `cs tools` bring their own network rules (the dotnet stack allows NuGet at runtime,
for example). `cs tools add` prints the hosts a kit allows, and they stay allowed until the next `cs rebuild`.

**Registries are download-only.** For every sandbox `cs` adds deny rules for `POST`, `PUT`, `PATCH`
and `DELETE` on `registry-1.docker.io` and `registry.npmjs.org`: pulls and `npm install` work,
publishing doesn't. Note that `npm audit` uses POST and is blocked too. This **fails closed**: if a deny
can't be applied and verified (it must show up in `sbx policy ls`), `cs` stops before the agent starts, says what
failed and to retry with `cs open`.

Sandboxes are named `claude-<folder>` (a hash suffix is added on collisions). `cs` records each
sandbox (project, mode, copy, agent) in `state.json` and reuses it for the same path. `state.json` and the
`.env.json` files are written atomically (temp file + rename) with a `.bak` of the previous version; state
changes are serialised by a lock file. If one of them can't be parsed, `cs` prints an error and refuses to
overwrite it (fix or remove the file). Records whose `copy` is outside `<cache>/repos` or whose `mode` is unknown
are treated as legacy sandboxes, with a warning. It refuses to
sandbox a filesystem root, your home directory (or any parent of it), anything containing its
config directory, and paths containing newlines.

**Limitations.** Submodules and LFS aren't handled specially. The kit installs the AWS CLI from a
download that isn't signature-verified. The same goes for the .NET SDK (`cs tools add dotnet`), which
comes from Microsoft's install script.

### Extra tools (cs tools)

Every sandbox has the base tools: Python 3 with uv, Node.js/npm with TypeScript, git, gh, the AWS
and Azure CLIs, jq, ripgrep and fd. The agent can't install anything else itself: the sandbox
can't reach Debian or Microsoft download servers. You add tools on your host, per project:

- **Stacks** are ready-made and ship with `cs`. `cs tools add dotnet` gives C# (.NET SDK,
  NuGet). `cs tools add terraform` gives the latest Terraform from HashiCorp: its checksums must be
  signed by HashiCorp's release key (pinned by fingerprint), and `terraform init` can reach the Terraform
  registry and HashiCorp's provider downloads. `cs tools ls` lists them.
- **`apt:`** installs Debian packages: `cs tools add apt:graphviz apt:postgresql-client`. `cs` first
  asks Debian's package index (api.ftp-master.debian.org) whether Debian 13 (trixie, the sandbox's
  release) has a binary package of that name, and refuses names it doesn't, such as `terraform` (not in
  Debian; use the stack). Virtual package names (e.g. `mail-transport-agent`) are refused too: name the
  real package. If the index can't be reached, `cs` warns and adds the package anyway; inside the sandbox
  a package apt can't install then fails at once instead of being retried.
- **Team kits** are directories with a `spec.yaml`, kept **outside** the project (a shared folder or
  a separate repo), so the agent's commits can't change what runs in its sandbox: `cs tools add ../our-kit`.
  `cs` checks it with `sbx kit validate`, prints the hosts it allows and records a checksum of its
  files. If the kit changes later, `cs` skips it with a warning until you review it and run
  `cs tools add` again. A minimal one:

  ```yaml
  # syntax=docker/sandbox-kit:3
  schemaVersion: "3"
  kind: mixin
  displayName: Our tools
  version: "1.0.0"
  capabilities:
    - type: com.docker.sandbox/network-policy@1
      config:
        install:
          allow:
            - deb.debian.org
            - security.debian.org
            - dhi.io
    - type: com.docker.sandbox/lifecycle@1
      config:
        install:
          - command: sh -c 'apt-get update && apt-get install -y --no-install-recommends make'
  ```

  A kit can open network access and run commands in the sandbox, so review team kits like code.

You don't need a kit for language packages: the agent installs pip/uv packages (PyPI), npm
packages and, with the dotnet stack, NuGet packages itself. Kits are for SDKs and system programs.
Other download sites (conda, Hugging Face, ...) need `cs domain add`.

The list is kept in `projects/<folder>-<hash>.tools`. A new sandbox gets all of it. If the
sandbox already exists, `cs tools add` installs the tool right away (`sbx kit add`) and stops the
sandbox once, so `cs` starts it again. This keeps the agent's checkout, commits and login, but it
**ends a running agent session**, so `cs` asks first (default: no). It needs a terminal (sbx asks you
to approve new network access); otherwise run `cs rebuild`.

sbx can't remove a kit. `cs tools rm` takes a tool off the list; an installed one goes away with
the next `cs rebuild` (which fetches the agent's commits first), and its network rules go with it.
Every `cs` launch tells you if the list has tools the sandbox doesn't have yet.

## Configuration (`~/.config/claude-sandbox/`, or `$CS_CONFIG_DIR`)

| File | Purpose |
|---|---|
| `config.toml` | `workspace = "~/workspace"`: where `cs new` creates projects; `agent = "claude"` or `"copilot"` for new sandboxes |
| `baseline-domains.txt` | Domains allowed for every sandbox (global sbx rules) |
| `projects/<folder>-<hash>.txt` | Domains for one project, keyed by its full path |
| `projects/<folder>-<hash>.env.json` | Plain/dev env values for one project (mode 600; Windows: profile ACLs) |
| `projects/<folder>-<hash>.env` | Generated from the JSON for `sbx run --env-file` |
| `projects/<folder>-<hash>.imports.json` | Per variable: a keyed fingerprint of the imported value, what you chose, which file (so a re-import asks only about changes) |
| `tokens/<sandbox>-<VAR>.json` | Token mode: token URL, client ID, scope and the client secret, for the helper sbx runs (files mode 600, folder 700; Windows: profile ACLs) |
| `fingerprint.key` | Key for those fingerprints (mode 600) |
| `projects/<folder>-<hash>.mounts` | Read-only folders for one project (`cs mount`), one relative path per line |
| `projects/<folder>-<hash>.tools` | Extra tools for one project (`cs tools`): a stack name, `apt:<package>` or a kit directory per line |
| `kits/apt-<package>/` | Kits `cs` generates for `apt:` tools |
| `state.json` | `rules`: which rules `cs` applied (so removals can be revoked); `sandboxes`: project, mode, copy and agent per sandbox (`.bak` = previous version) |

`config.toml` also has `scan_on_create = true`. `$CS_CONFIG_DIR` (absolute) overrides
the location; `$CS_CACHE_DIR` (absolute) overrides the cache base (copies go to
`$CS_CACHE_DIR/claude-sandbox/repos/`).

These live outside every project, so the agent can't change its own allowlist. You can
edit the domain files by hand: on the next `cs` launch, new entries are allowed and
removed entries are revoked (invalid lines are skipped with a warning). Rules you added directly
with `sbx policy` are left alone, even if the same host is also listed.

## The kit (`src/claude_sandbox/kit/dev-tools/`)

Every sandbox is created with this sbx mixin:

| File | Purpose |
|---|---|
| `dev-tools.yaml` | Kit manifest: network allowlist (install/runtime) and install hook |
| `dev-tools.dockerfile` | Files layered into the image (careful with `COPY --chmod`; see comment) |
| `install.sh` | Python, uv, Node + TypeScript, AWS CLI v2, Azure CLI (LF line endings); finally hands root-created files in `/home/agent` (e.g. `~/.cache`, which Copilot needs) to the agent user |
| `managed-settings.json` | Claude Code managed settings: guardrail deny rules (Claude only; harmless for Copilot) |
| `AGENTS.md` | Agent-neutral instructions describing the sandbox and workflow; copied to `/etc/claude-code/CLAUDE.md` (Claude) and `/etc/cs-agent/AGENTS.md` (Copilot) |

After changing the kit, run `cs rebuild` in a project to recreate its sandbox.

## Development

```bash
uv run --group dev pytest -q
```

CI (`.github/workflows/ci.yml`, actions pinned by SHA, `uv run --locked`) runs the tests on Ubuntu and Windows. They cover the
parts that don't need `sbx`; sandbox behaviour is tested by hand.
