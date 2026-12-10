import json
import os
from pathlib import Path

import pytest

from claude_sandbox import config
from claude_sandbox import envsecrets as s


def test_parse_dotenv():
    text = """
# comment
STRIPE_SECRET_KEY="sk_live_abc"
export SESSION_SECRET='xyz'
LOG_LEVEL=debug  # inline comment
EMPTY=
URL=https://example.com/#anchor
not a line
"""
    assert s.parse_dotenv(text) == [
        ("STRIPE_SECRET_KEY", "sk_live_abc"),
        ("SESSION_SECRET", "xyz"),
        ("LOG_LEVEL", "debug"),
        ("EMPTY", ""),
        ("URL", "https://example.com/#anchor"),
    ]


def test_parse_quotes_and_comments():
    text = 'A="x y" # comment\nB=\'p q\'   # c\nexport C=plain # c\nD= # only a comment\nE="say \\"hi\\""\nF=a#b\n'
    assert s.parse_dotenv(text) == [("A", "x y"), ("B", "p q"), ("C", "plain"), ("D", ""),
                                    ("E", 'say "hi"'), ("F", "a#b")]


def test_parse_multiline_quoted_is_skipped_with_key_only_warning():
    secret_line = "TOP-SECRET-CONTENT"
    text = f'BEFORE=1\nMULTI="first {secret_line}\nsecond line\nend"\nAFTER=2\nSQ=\'one\ntwo\'\nLAST=3\n'
    warnings = []
    assert s.parse_dotenv(text, warnings.append) == [("BEFORE", "1"), ("AFTER", "2"), ("LAST", "3")]
    assert warnings == ["MULTI: multi-line value skipped", "SQ: multi-line value skipped"]
    assert not any(secret_line in w for w in warnings)


def test_parse_pem_block_skipped():
    text = ('A=1\nKEY="-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----"\nB=2\n'
            '-----BEGIN CERT-----\nQ=hidden\n-----END CERT-----\nC=3\nD=-----BEGIN X-----\nZ=hidden\n-----END X-----\n')
    warnings = []
    assert s.parse_dotenv(text, warnings.append) == [("A", "1"), ("B", "2"), ("C", "3")]
    assert [w.split(":")[0] for w in warnings] == ["KEY", "D"]


def test_parse_splits_on_newline_only_and_strips_cr():
    text = "A=one two\r\nB=x\u0085y\r\nC=\"q\"\r\n"
    assert s.parse_dotenv(text) == [("A", "one two"), ("B", "x\u0085y"), ("C", "q")]


def test_classify():
    assert s.classify("EMPTY", "") == "empty"
    assert s.classify("DATABASE_URL", "postgres://u:p@db:5432/app") == "connection"
    assert s.classify("REDIS_URL", "redis://:secret@cache:6379/0") == "connection"
    assert s.classify("REDIS_URL", "redis://localhost:6379/0") == "plain"
    assert s.classify("OPENAI_API_KEY", "sk-123") == "secret"
    assert s.classify("JWT_SECRET", "abc") == "secret"
    assert s.classify("LOG_LEVEL", "debug") == "plain"


@pytest.mark.parametrize("value", [
    "sk_live_abc", "sk_test_abc", "rk_live_x", "ghp_abc", "gho_abc", "ghs_abc", "ghu_abc", "github_pat_abc",
    "glpat-abc", "xoxb-1", "xoxp-1", "xoxa-1", "xapp-1", "AKIAZ7Q4XK3VWJ5N2LPD", "ASIAZ7Q4XK", "AIzaSyABC",
    "sk-ant-abc", "sk-abc", "https://hooks.slack.com/services/T0/B0/xyz", "-----BEGIN PRIVATE KEY-----",
    "q8Vt3kzRr7wPmN2xY5bL9cF1hJ4sD6gK0eT8uA3",  # high entropy
])
def test_classify_secret_by_value(value):
    assert s.classify("WHATEVER", value) == "secret"


@pytest.mark.parametrize("value", [
    "mysql://user:p/ss@db:3306/app", "mysql://user:p@ss@db/app", "postgres://:pw@host/db",
    "https://api.example.com/v1?api_key=abc", "https://x.blob.core.windows.net/c?sv=1&sig=abc",
    "https://example.com/?token=1",
])
def test_classify_connection(value):
    assert s.classify("U", value) == "connection"


@pytest.mark.parametrize("value", ["debug", "3000", "true", "http://localhost:3000", "development",
                                   "https://example.com/?page=2"])
def test_classify_plain(value):
    assert s.classify("SETTING", value) == "plain"


@pytest.mark.parametrize("key", [
    "GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_X", "http_proxy",
    "HTTPS_PROXY", "No_Proxy", "ALL_PROXY", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
    "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PATH", "HOME", "USER", "SHELL", "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "PYTHONSTARTUP", "BASH_ENV", "ENV", "GIT_SSH_COMMAND", "DOCKER_HOST",
    "SBX_FOO",
])
def test_reserved_names(key):
    assert s.is_reserved(key)


@pytest.mark.parametrize("key", ["DATABASE_URL", "LOG_LEVEL", "PATHS", "HOMEDIR", "USERNAME", "ENVIRONMENT", "STRIPE_KEY"])
def test_not_reserved(key):
    assert not s.is_reserved(key)


def test_env_json_roundtrip_and_generated_file(cfg, tmp_path):
    values = {"A": "1", "B": "x=y", "C": 'he said "hi" # not a comment', "D": " spaced ", "E": "ünï", "F": "$HOME 'q'"}
    s.write_env(tmp_path, values)
    assert s.read_env(tmp_path) == values  # lossless
    assert s.env_json(tmp_path).name.endswith(".env.json")
    assert json.loads(s.env_json(tmp_path).read_text(encoding="utf-8")) == values
    lines = s.env_file(tmp_path).read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# project:")
    assert lines[1:] == [f"{k}={v}" for k, v in values.items()]  # literal KEY=VALUE
    assert s.env_file(tmp_path).suffix == ".env"


def test_env_refuses_newlines_and_skips_reserved(cfg, tmp_path):
    with pytest.raises(ValueError):
        s.write_env(tmp_path, {"A": "x\ny"})
    assert not s.env_json(tmp_path).exists()  # nothing half-written
    s.write_env(tmp_path, {"OK": "1", "GH_TOKEN": "real"})
    text = s.env_file(tmp_path).read_text(encoding="utf-8")
    assert "OK=1" in text and "GH_TOKEN" not in text


def test_read_env_falls_back_to_old_env_file(cfg, tmp_path):
    s.env_file(tmp_path).write_text("# project: x\nA=1\nB=x=y\n", encoding="utf-8")
    assert s.read_env(tmp_path) == {"A": "1", "B": "x=y"}


# ---- cs secrets import, run again ----------------------------------------------------

@pytest.fixture
def importer(cfg, tmp_path, monkeypatch):
    """`cs secrets import` against a fake sbx secret store; returns (run, store, proj)."""
    from typer.testing import CliRunner

    from claude_sandbox import cli

    proj = tmp_path / "proj"
    proj.mkdir()
    class Store(dict):  # env -> (value, hosts); .meta: env -> (kind, source, refresh) for `--command` secrets
        meta: dict = {}

    store = Store()
    store.meta = {}
    monkeypatch.setattr(cli, "_existing_sandbox", lambda p: (proj, "claude-proj"))
    monkeypatch.setattr(s, "brokered", lambda name: [s.Brokered(k, h, f"ph-{k}", *store.meta.get(k, (None,) * 3))
                                                     for k, (v, h) in store.items()])

    def fake_sbx_run(*args, **kw):
        a = list(args)
        assert a[:2] == ["secret", "set-custom"]
        env = a[a.index("--env") + 1]
        hosts = [a[i + 1] for i, x in enumerate(a) if x == "--host"]
        cmd = a[a.index("--command") + 1]
        if env in store:  # real sbx 0.51: "custom secret env ... already exists in scope"
            raise s.sbx.SbxError(f'custom secret env "{env}" already exists')
        store[env] = (cmd, hosts)
        store.meta[env] = ("command", cmd, a[a.index("--refresh") + 1])
    monkeypatch.setattr(s.sbx, "run", fake_sbx_run)
    monkeypatch.setattr(s, "broker", lambda name, k, v, hosts: store.__setitem__(k, (v, hosts)))
    monkeypatch.setattr(s, "unbroker", lambda name, b: (store.pop(b.env, None), store.meta.pop(b.env, None)))
    monkeypatch.setattr(cli, "reconcile", lambda scope, desired: [])
    runner = CliRunner()

    def run(text: str, answers: str, *extra: str):
        (proj / ".env").write_text(text, encoding="utf-8")
        r = runner.invoke(cli.app, ["secrets", "import", str(proj / ".env"), *extra], input=answers)
        assert r.exit_code == 0, r.output
        return r.output

    return run, store, proj


def test_reimport_asks_only_about_new_and_changed(importer):
    run, store, proj = importer
    out = run("API_KEY=sk-abcdefghijklmnopqrstuvwx\nLOG_LEVEL=debug\nDB_PASSWORD=hunter2hunter2\n",
              "b\n\napi.example.com\np\ns\n")
    assert store["API_KEY"] == ("sk-abcdefghijklmnopqrstuvwx", ["api.example.com"])
    assert s.read_env(proj) == {"LOG_LEVEL": "debug"}
    raw = s.imports_file(proj).read_text(encoding="utf-8")
    assert "sk-abc" not in raw and "hunter2" not in raw  # fingerprints only, never values

    # same file plus one new variable: only the new one is asked about
    out = run("API_KEY=sk-abcdefghijklmnopqrstuvwx\nLOG_LEVEL=debug\nDB_PASSWORD=hunter2hunter2\nNEW_FLAG=1\n", "p\n")
    assert "NEW_FLAG" in out and "API_KEY:" not in out and "LOG_LEVEL:" not in out
    assert "kept as they were: API_KEY, LOG_LEVEL, DB_PASSWORD" in out
    assert s.read_env(proj) == {"LOG_LEVEL": "debug", "NEW_FLAG": "1"}

    # a changed key is asked again; Enter keeps its current hosts
    out = run("API_KEY=sk-NEWNEWNEWNEWNEWNEWNEWNEWNEW\nLOG_LEVEL=debug\nDB_PASSWORD=hunter2hunter2\nNEW_FLAG=1\n",
              "b\n\n\n")
    assert "API_KEY: looks secret (currently brokered)" in out and "Enter keeps them" in out
    assert store["API_KEY"] == ("sk-NEWNEWNEWNEWNEWNEWNEWNEWNEW", ["api.example.com"])

    # removed from the sandbox behind cs's back (cs secrets rm / sbx): asked again
    del store["API_KEY"]
    out = run("API_KEY=sk-NEWNEWNEWNEWNEWNEWNEWNEWNEW\nLOG_LEVEL=debug\nDB_PASSWORD=hunter2hunter2\nNEW_FLAG=1\n",
              "b\n\napi.example.com\n")
    assert "API_KEY: looks secret\n" in out and "API_KEY" in store

    # --all asks about everything again
    out = run("API_KEY=sk-NEWNEWNEWNEWNEWNEWNEWNEWNEW\nLOG_LEVEL=debug\nDB_PASSWORD=hunter2hunter2\nNEW_FLAG=1\n",
              "s\np\ns\np\n", "--all")
    assert all(f"{k}:" in out for k in ("API_KEY", "LOG_LEVEL", "DB_PASSWORD", "NEW_FLAG"))


def test_reimport_offers_to_remove_what_the_file_dropped(importer):
    run, store, proj = importer
    run("API_KEY=sk-abcdefghijklmnopqrstuvwx\nLOG_LEVEL=debug\nOLD=x\n", "b\n\napi.example.com\np\np\n")
    # dev values are fingerprinted from the .env value, not the dev value
    run("API_KEY=sk-abcdefghijklmnopqrstuvwx\nLOG_LEVEL=debug\nOLD=x\nDB_URL=postgres://u:p@prod/db\n",
        "d\npostgres://localhost/db\n")
    out = run("API_KEY=sk-abcdefghijklmnopqrstuvwx\nLOG_LEVEL=debug\nOLD=x\nDB_URL=postgres://u:p@prod/db\n", "")
    assert "DB_URL:" not in out and s.read_env(proj)["DB_URL"] == "postgres://localhost/db"

    # API_KEY and OLD dropped from the file: asked (default no), one removed, one kept
    out = run("LOG_LEVEL=debug\nDB_URL=postgres://u:p@prod/db\n", "y\n\n")
    assert "API_KEY is brokered in the sandbox but no longer in .env. Remove it?" in out
    assert "OLD is set in the sandbox but no longer in .env" in out
    assert "API_KEY" not in store and s.read_env(proj).get("OLD") == "x"

    # a variable imported from another file is never offered for removal by this one
    other = proj / ".env.test"
    other.write_text("TEST_ONLY=1\n", encoding="utf-8")
    from typer.testing import CliRunner
    from claude_sandbox import cli
    r = CliRunner().invoke(cli.app, ["secrets", "import", str(other)], input="p\n")
    assert r.exit_code == 0, r.output
    out = run("LOG_LEVEL=debug\nDB_URL=postgres://u:p@prod/db\n", "\n")
    assert "TEST_ONLY" not in out


def test_fingerprint_is_keyed_and_stable(cfg):
    a = s.fingerprint("K", "v")
    assert a == s.fingerprint("K", "v") and a != s.fingerprint("K", "w") and a != s.fingerprint("J", "v")
    import hashlib
    assert a != hashlib.sha256(b"K\0v").hexdigest()  # not guessable without the key file


def test_reimport_never_silently_keeps_an_emptied_or_multiline_variable(importer, capsys):
    run, store, proj = importer
    run("API_KEY=sk-abcdefghijklmnopqrstuvwx\nTLS=abc\n", "b\n\napi.example.com\np\n")
    # API_KEY emptied (revoked), TLS turned into a multi-line value
    (proj / ".env").write_text('API_KEY=\nTLS="line1\nline2"\nOTHER=1\n', encoding="utf-8")
    from typer.testing import CliRunner
    from claude_sandbox import cli
    r = CliRunner().invoke(cli.app, ["secrets", "import", str(proj / ".env")], input="p\ny\n")
    assert r.exit_code == 0, r.output
    assert "API_KEY is brokered in the sandbox but empty in .env. Remove it?" in r.output
    assert "API_KEY" not in store
    assert "TLS now has a multi-line value" in r.output and "TLS is set" not in r.output
    assert s.read_env(proj)["TLS"] == "abc"


def test_reimport_notices_changes_made_outside_cs(importer):
    run, store, proj = importer
    text = "API_KEY=sk-abcdefghijklmnopqrstuvwx\nLOG_LEVEL=debug\n"
    run(text, "b\n\napi.example.com\np\n")
    # hosts changed with sbx directly, and the passed value edited in the env file
    store["API_KEY"] = (store["API_KEY"][0], ["other.example.com"])
    s.write_env(proj, {"LOG_LEVEL": "trace"})
    out = run(text, "b\n\napi.example.com\np\n")
    assert "API_KEY: looks secret (currently brokered)" in out and "LOG_LEVEL: looks like plain config" in out
    assert store["API_KEY"][1] == ["api.example.com"] and s.read_env(proj)["LOG_LEVEL"] == "debug"


def test_reimport_failed_rebroker_says_the_key_is_gone(importer, monkeypatch):
    from claude_sandbox import sbx as sbxmod
    run, store, proj = importer
    text = "API_KEY=sk-abcdefghijklmnopqrstuvwx\n"
    run(text, "b\n\napi.example.com\n")

    def failing(name, k, v, hosts):
        store.pop(k, None)  # the real broker() unbrokers first
        raise sbxmod.SbxError("daemon hiccup")
    monkeypatch.setattr(s, "broker", failing)
    out = run("API_KEY=sk-CHANGEDCHANGEDCHANGEDCHANGED\n", "b\n\n\n")
    assert "daemon hiccup" in out and "API_KEY is not brokered now" in out


def test_secrets_rm_makes_the_next_import_ask_again(importer):
    from typer.testing import CliRunner
    from claude_sandbox import cli
    run, store, proj = importer
    run("LOG_LEVEL=debug\n", "p\n")
    r = CliRunner().invoke(cli.app, ["secrets", "rm", "LOG_LEVEL"])
    assert r.exit_code == 0, r.output
    assert "LOG_LEVEL" not in s.read_imports(proj)
    assert "LOG_LEVEL: looks like plain config" in run("LOG_LEVEL=debug\n", "p\n")


def test_malformed_fingerprint_key_stops_the_import(importer, cfg):
    run, store, proj = importer
    (cfg / "fingerprint.key").write_text("not hex", encoding="utf-8")
    from typer.testing import CliRunner
    from claude_sandbox import cli
    (proj / ".env").write_text("LOG_LEVEL=debug\n", encoding="utf-8")
    r = CliRunner().invoke(cli.app, ["secrets", "import", str(proj / ".env")], input="p\n")
    assert r.exit_code != 0 and "fingerprint.key is malformed" in r.output


# ---- tokens ----------------------------------------------------------------------------

AZ = ("AZURE_TENANT_ID=11111111-2222-3333-4444-555555555555\nAZURE_CLIENT_ID=app-id-1\n"
      "AZURE_CLIENT_SECRET=sUp3rS3cretV4lue~x\n")
SECRET = "sUp3rS3cretV4lue~x"


@pytest.fixture
def tokens(importer, monkeypatch, cfg):
    run, store, proj = importer
    calls = []
    result = {"problem": None, "note": None}

    def fake_check(c, refresh=None):
        calls.append(dict(c))
        return result["problem"], result["note"]
    monkeypatch.setattr(s, "check_token", fake_check)
    return run, store, proj, calls, result


def test_default_mode_by_name():
    assert s.default_mode("AZURE_CLIENT_SECRET")[0] == "t" and s.default_mode("FOO_CLIENT_SECRET")[0] == "t"
    assert s.default_mode("API_KEY")[0] == "s"


def test_aws_signing_key_is_not_offered_broker(importer):
    run, store, proj = importer
    out = run("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n", "s\n")
    assert "used to sign requests, can't be brokered" in out and "(d/p/s)" in out
    assert s.classify("MY_SECRET_ACCESS_KEY", "abcdefghijkl") == "signing"
    assert not store


def test_token_flow_with_defaults(tokens, cfg):
    run, store, proj, calls, _ = tokens
    # broker, accept token (default), endpoint/client id defaults, scope 1, hosts default, var, refresh
    out = run(AZ, "p\np\nb\n\n\n\n1\n\n\n\n")
    assert "Recommended: t" in out and "request body" in out
    assert calls[0]["token_url"] == "https://login.microsoftonline.com/11111111-2222-3333-4444-555555555555/oauth2/v2.0/token"
    assert calls[0]["client_id"] == "app-id-1" and calls[0]["scope"].startswith("https://analysis.windows.net/powerbi")
    cmd, hosts = store["AZURE_ACCESS_TOKEN"]
    assert hosts == ["api.powerbi.com"] and store.meta["AZURE_ACCESS_TOKEN"][0] == "command"
    assert store.meta["AZURE_ACCESS_TOKEN"][2] == "45m"
    assert "claude_sandbox.tokenhelper" in cmd and SECRET not in cmd
    assert "AZURE_CLIENT_SECRET" not in store and "AZURE_CLIENT_SECRET" not in s.read_env(proj)
    f = cfg / "tokens" / "claude-proj-AZURE_ACCESS_TOKEN.json"
    assert json.loads(f.read_text())["client_secret"] == SECRET
    if os.name != "nt":
        assert (f.stat().st_mode & 0o777) == 0o600
    assert SECRET not in out and SECRET not in s.imports_file(proj).read_text()
    assert "Authorization: Bearer $AZURE_ACCESS_TOKEN" in out and "api.powerbi.com" in out
    assert "api.powerbi.com" in config.read_domains(config.project_file(proj))


def test_token_flow_asks_for_tenant_without_env_var(tokens):
    run, store, proj, calls, _ = tokens
    run("FOO_CLIENT_SECRET=sUp3rS3cretV4lue~x\nFOO_CLIENT_ID=cid\n",
        "b\nt\nhttp://x\ncontoso.onmicrosoft.com\n\n3\n\nMY_TOKEN\n2h\np\n")
    assert calls[0]["token_url"] == "https://login.microsoftonline.com/contoso.onmicrosoft.com/oauth2/v2.0/token"
    assert store["MY_TOKEN"][1] == ["management.azure.com"] and store.meta["MY_TOKEN"][2] == "2h"


def test_token_failure_registers_nothing_and_hints(tokens, cfg, monkeypatch):
    run, store, proj, calls, result = tokens
    result["problem"] = "HTTP 401 from the token endpoint: invalid_client: AADSTS7000215"
    out = run(AZ, "p\np\nb\n\n\n\n1\n\n\n\nn\n")
    assert not store and "invalid_client" in out and SECRET not in out
    assert not list((cfg / "tokens").glob("*.json")) if (cfg / "tokens").exists() else True
    assert "AZURE_CLIENT_SECRET" not in s.read_imports(proj)


def test_check_token_hint_on_invalid_client(cfg, monkeypatch):
    class R:
        returncode, stdout, stderr = 1, "", "error: HTTP 401 from the token endpoint: invalid_client: bad"
    monkeypatch.setattr(s.subprocess, "run", lambda *a, **k: R())
    msg, _ = s.check_token({"client_secret": SECRET})
    assert "invalid_client" in msg and "Value" in msg and SECRET not in msg
    assert not list((cfg / "tokens").glob("check-*"))


def _token_setup(tokens):
    run, store, proj, calls, result = tokens
    run(AZ, "p\np\nb\n\n\n\n1\n\n\n\n")
    return run, store, proj, calls


def test_token_reimport_unchanged_then_changed(tokens, cfg):
    run, store, proj, calls = _token_setup(tokens)
    out = run(AZ, "")
    assert "AZURE_CLIENT_SECRET:" not in out and "kept as they were" in out and "AZURE_CLIENT_SECRET" in out
    # changed secret: asked again, Enter through every default just updates the secret
    out = run(AZ.replace(SECRET, "An0therS3cretV4lue"), "b\n\n\n\n\n\n\n\n")
    assert "AZURE_CLIENT_SECRET: looks secret" in out
    assert len(calls) == 2 and calls[1]["client_secret"] == "An0therS3cretV4lue"
    assert calls[1]["scope"] == calls[0]["scope"] and calls[1]["client_id"] == "app-id-1"
    assert store["AZURE_ACCESS_TOKEN"][1] == ["api.powerbi.com"]
    f = cfg / "tokens" / "claude-proj-AZURE_ACCESS_TOKEN.json"
    assert json.loads(f.read_text())["client_secret"] == "An0therS3cretV4lue"
    # the token vanished from sbx: asked again
    store.clear()
    store.meta.clear()
    assert "AZURE_CLIENT_SECRET: looks secret" in run(AZ.replace(SECRET, "An0therS3cretV4lue"), "s\n")


@pytest.mark.parametrize("name", ["AZURE_ACCESS_TOKEN", "AZURE_CLIENT_SECRET"])
def test_token_ls_and_rm_by_either_name(tokens, cfg, name):
    from typer.testing import CliRunner
    from claude_sandbox import cli
    run, store, proj, calls = _token_setup(tokens)
    r = CliRunner().invoke(cli.app, ["secrets", "ls"])
    assert "AZURE_ACCESS_TOKEN" in r.output and "token" in r.output and "(from AZURE_CLIENT_SECRET)" in r.output
    r = CliRunner().invoke(cli.app, ["secrets", "rm", name])
    assert r.exit_code == 0, r.output
    assert not store and not (cfg / "tokens" / "claude-proj-AZURE_ACCESS_TOKEN.json").exists()
    assert "AZURE_CLIENT_SECRET" not in s.read_imports(proj)


def test_token_removal_offer_when_source_var_disappears(tokens, cfg):
    run, store, proj, calls = _token_setup(tokens)
    out = run("AZURE_TENANT_ID=11111111-2222-3333-4444-555555555555\nAZURE_CLIENT_ID=app-id-1\n", "y\n")
    assert "AZURE_CLIENT_SECRET is brokered in the sandbox but no longer in .env. Remove it?" in out
    assert "AZURE_ACCESS_TOKEN is" not in out
    assert not store and not (cfg / "tokens" / "claude-proj-AZURE_ACCESS_TOKEN.json").exists()


def test_token_removal_declined_keeps_it(tokens, cfg):
    run, store, proj, calls = _token_setup(tokens)
    run("AZURE_TENANT_ID=11111111-2222-3333-4444-555555555555\n", "\n\n")
    assert "AZURE_ACCESS_TOKEN" in store and "AZURE_CLIENT_SECRET" in s.read_imports(proj)


def test_token_var_must_be_new_valid_name(tokens):
    run, store, proj, calls, _ = tokens
    run(AZ, "p\np\nb\n\n\n\n1\n\nAZURE_CLIENT_ID\nPATH\nbad name\nGOOD_TOKEN\n\n" + "n\n" * 5)
    assert "GOOD_TOKEN" in store


# ---- the helper ------------------------------------------------------------------------

def _fake_urlopen(monkeypatch, body=None, http_error=None):
    from claude_sandbox import tokenhelper as th
    seen = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return json.dumps(body).encode()[:n] if n >= 0 else json.dumps(body).encode()

    class Opener:
        def open(self, req, timeout=None):
            seen["req"], seen["timeout"] = req, timeout
            if http_error:
                import io, urllib.error
                raise urllib.error.HTTPError(req.full_url, 401, "x", {}, io.BytesIO(json.dumps(http_error).encode()))
            return Resp()
    monkeypatch.setattr(th.urllib.request, "build_opener", lambda *h: Opener())
    return th, seen


def _cfg_file(tmp_path):
    f = tmp_path / "t.json"
    f.write_text(json.dumps({"token_url": "https://login.example.com/t", "client_id": "cid", "scope": "a/.default",
                             "client_secret": SECRET}), encoding="utf-8")
    return str(f)


def test_tokenhelper_prints_only_the_token(tmp_path, monkeypatch, capsys):
    th, seen = _fake_urlopen(monkeypatch, body={"access_token": "TOK123", "expires_in": 3600})
    assert th.main([_cfg_file(tmp_path)]) == 0
    out = capsys.readouterr()
    assert out.out == "TOK123" and out.err == ""
    sent = seen["req"].data.decode()
    assert "grant_type=client_credentials" in sent and "client_id=cid" in sent and "client_secret=" in sent
    assert seen["timeout"] and seen["timeout"] <= 30


def test_tokenhelper_error_never_leaks_the_secret(tmp_path, monkeypatch, capsys):
    th, _ = _fake_urlopen(monkeypatch, http_error={"error": "invalid_client",
                                                    "error_description": f"AADSTS7000215 bad {SECRET}\nTrace ID: x"})
    assert th.main([_cfg_file(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "invalid_client" in err and SECRET not in err and "\n" not in err.strip()


def test_tokenhelper_refuses_http(tmp_path, capsys):
    from claude_sandbox import tokenhelper as th
    f = tmp_path / "t.json"
    f.write_text(json.dumps({"token_url": "http://x.example.com", "client_id": "a", "scope": "b",
                             "client_secret": SECRET}), encoding="utf-8")
    assert th.main([str(f)]) == 1 and "https" in capsys.readouterr().err


# ---- review follow-ups -----------------------------------------------------------------

CHANGED = AZ.replace(SECRET, "An0therS3cretV4lue")
ENTER_ALL = "b\n" + "\n" * 7


def test_default_mode_needs_a_client_id_sibling_and_names_are_case_insensitive():
    assert s.default_mode("AZURE_CLIENT_SECRET", {"azure_client_id": "x"})[0] == "t"
    assert s.default_mode("AZURE_CLIENT_SECRET", {"OTHER": "x"})[0] == "s"
    assert s.default_mode("API_KEY", {"API_ID": "x"})[0] == "s"
    assert s.token_sibling_names("FOO_CLIENT_SECRET_V2")[1] == "FOO_ACCESS_TOKEN"
    assert s.client_id_name("FOO_CLIENT_SECRET_V2") == "FOO_CLIENT_ID"


def test_token_endpoint_parsing():
    g = "11111111-2222-3333-4444-555555555555"
    assert s.parse_token_endpoint(g).endswith(f"/{g}/oauth2/v2.0/token")
    assert "contoso.onmicrosoft.com" in s.parse_token_endpoint("contoso.onmicrosoft.com")
    assert s.parse_token_endpoint("https://auth.example.com/oauth/token") == "https://auth.example.com/oauth/token"
    for bad in ("contoso.com", "http://auth.example.com/t", "https://u:p@auth.example.com/t", "https://10.0.0.1/t"):
        with pytest.raises(config.ConfigError):
            s.parse_token_endpoint(bad)


def test_token_command_quotes_paths_with_spaces(monkeypatch):
    from claude_sandbox import cli
    monkeypatch.setattr(s.sys, "executable", "/opt/my py/bin/python")
    posix = cli._token_command(Path("/home/a b/tokens/x.json"), windows=False)
    assert posix == "'/opt/my py/bin/python' -I -m claude_sandbox.tokenhelper '/home/a b/tokens/x.json'"
    import shlex
    assert shlex.split(posix)[-1] == "/home/a b/tokens/x.json"
    monkeypatch.setattr(s.sys, "executable", r"C:\Program Files\Python\python.exe")
    win = cli._token_command(Path(r"C:\Users\a b\tokens\x.json"), windows=True)
    assert win == r'"C:\Program Files\Python\python.exe" -I -m claude_sandbox.tokenhelper "C:\Users\a b\tokens\x.json"'
    assert "'" not in win
    assert cli._token_command(Path(r"C:\t\x.json"), windows=True).endswith(r"tokenhelper C:\t\x.json")


def test_skip_after_token_import_keeps_or_removes_the_token(tokens, cfg):
    from pathlib import Path as P
    run, store, proj, calls = _token_setup(tokens)
    f = cfg / "tokens" / "claude-proj-AZURE_ACCESS_TOKEN.json"
    run(CHANGED, "s\nn\n")  # skip, keep the token
    rec = s.read_imports(proj)["AZURE_CLIENT_SECRET"]
    assert rec["how"] == "t" and rec["fp"] == s.fingerprint("AZURE_CLIENT_SECRET", "An0therS3cretV4lue")
    assert "AZURE_ACCESS_TOKEN" in store and f.exists()
    assert "AZURE_CLIENT_SECRET:" not in run(CHANGED, "")  # now unchanged
    out = run(CHANGED, "p\np\ns\ny\n", "--all")  # --all asks again; this time remove it
    assert "Remove the token for AZURE_CLIENT_SECRET" in out
    assert "AZURE_ACCESS_TOKEN" not in store and not f.exists()
    assert s.read_imports(proj)["AZURE_CLIENT_SECRET"]["how"] == "s"


def test_token_var_collisions(tokens):
    run, store, proj, calls, _ = tokens
    s.write_env(proj, {"TAKEN_ENV": "1"})
    store["BROKERED"] = ("v", ["a.example.com"])
    out = run(AZ, "p\np\nb\n\n\n\n1\n\nTAKEN_ENV\nBROKERED\nAZURE_CLIENT_ID\nGOOD_TOKEN\n\n" + "n\n" * 5)
    assert "TAKEN_ENV is already used" in out and "BROKERED is already used (already brokered)" in out
    assert "GOOD_TOKEN" in store
    # another key's token can't be reused as this key's token
    env2 = "OTHER_CLIENT_SECRET=sUp3rS3cretV4lue~x\nOTHER_CLIENT_ID=cid\n"
    out = run(env2, "b\n\ncontoso.onmicrosoft.com\n\n1\n\nGOOD_TOKEN\nOTHER_ACCESS_TOKEN\n\np\n" + "n\n" * 8)
    assert "GOOD_TOKEN is already used (the token for AZURE_CLIENT_SECRET)" in out
    assert "OTHER_ACCESS_TOKEN" in store


def test_cs_rm_cleans_token_files_and_records(tokens, cfg, monkeypatch):
    from claude_sandbox import cli
    run, store, proj, calls = _token_setup(tokens)
    other = cfg / "tokens" / "claude-other-X.json"
    other.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli.sbx, "run", lambda *a, **k: None)
    monkeypatch.setattr(cli.config, "forget_sandbox", lambda n: None)
    cli._remove_locked("claude-proj", True, {"mode": "mount", "project": str(proj)})
    assert not list((cfg / "tokens").glob("claude-proj-*.json")) and other.exists()
    assert "AZURE_CLIENT_SECRET" not in s.read_imports(proj)
    assert s.read_imports(proj)["AZURE_CLIENT_ID"]["how"] == "p"
    # without the record, the next import asks about it afresh
    store.clear()  # sbx dropped the sandbox's secrets
    store.meta.clear()
    assert "AZURE_CLIENT_SECRET: looks secret" in run(AZ, "s\n")


def test_changed_secret_with_same_settings_only_rewrites_the_config(tokens, cfg, monkeypatch):
    from claude_sandbox import sbx as sbxmod
    run, store, proj, calls = _token_setup(tokens)
    f = cfg / "tokens" / "claude-proj-AZURE_ACCESS_TOKEN.json"
    placeholder_before = store["AZURE_ACCESS_TOKEN"]

    def no_sbx(*a, **k):  # sbx refuses a second entry for a variable: cs mustn't re-register
        raise sbxmod.SbxError("must not be called")
    monkeypatch.setattr(s.sbx, "run", no_sbx)
    out = run(CHANGED, ENTER_ALL)
    assert "Updated the client secret for $AZURE_ACCESS_TOKEN" in out
    assert "An0therS3cretV4lue" in f.read_text() and store["AZURE_ACCESS_TOKEN"] == placeholder_before
    assert s.read_imports(proj)["AZURE_CLIENT_SECRET"]["fp"] == s.fingerprint("AZURE_CLIENT_SECRET", "An0therS3cretV4lue")
    assert "An0therS3cretV4lue" not in out


def test_failed_reregistration_puts_the_old_token_back(tokens, cfg, monkeypatch):
    run, store, proj, calls = _token_setup(tokens)
    f = cfg / "tokens" / "claude-proj-AZURE_ACCESS_TOKEN.json"
    before = f.read_text()
    real_run = s.sbx.run
    attempts = []

    def flaky(*a, **k):
        attempts.append(a[a.index("--refresh") + 1])
        if len(attempts) == 1:
            raise s.sbx.SbxError("sbx said no")
        return real_run(*a, **k)
    monkeypatch.setattr(s.sbx, "run", flaky)
    # a new refresh interval means remove + set; the set fails, the old entry is restored
    out = run(CHANGED, "b\n" + "\n" * 6 + "30m\n")
    assert "sbx said no" in out and "put the previous token back" in out
    assert attempts == ["30m", "45m"] and "AZURE_ACCESS_TOKEN" in store
    assert f.read_text() == before


def test_failed_check_keeps_the_old_token(tokens, cfg):
    run, store, proj, calls, result = tokens
    run(AZ, "p\np\nb\n\n\n\n1\n\n\n\n")
    f = cfg / "tokens" / "claude-proj-AZURE_ACCESS_TOKEN.json"
    before = f.read_text()
    result["problem"] = "HTTP 401: invalid_client"
    out = run(CHANGED, ENTER_ALL + "n\n")
    assert "existing token is unchanged and keeps working" in out and f.read_text() == before


def test_changing_the_token_var_registers_new_then_drops_old(tokens, cfg):
    run, store, proj, calls, _ = tokens
    run(AZ, "p\np\nb\n\n\n\n1\n\n\n\n")
    run(CHANGED, "b\n\n\n\n\n\nNEW_TOKEN\n\n")
    assert "NEW_TOKEN" in store and "AZURE_ACCESS_TOKEN" not in store
    assert not (cfg / "tokens" / "claude-proj-AZURE_ACCESS_TOKEN.json").exists()
    assert (cfg / "tokens" / "claude-proj-NEW_TOKEN.json").exists()
    assert s.read_imports(proj)["AZURE_CLIENT_SECRET"]["token_var"] == "NEW_TOKEN"


def test_unchanged_is_false_after_source_or_refresh_change(tokens):
    run, store, proj, calls = _token_setup(tokens)
    assert "AZURE_CLIENT_SECRET:" not in run(AZ, "")
    kind, src, refresh = store.meta["AZURE_ACCESS_TOKEN"]
    store.meta["AZURE_ACCESS_TOKEN"] = (kind, "/other/python -m x", refresh)  # cs reinstalled elsewhere
    assert "AZURE_CLIENT_SECRET: looks secret" in run(AZ, "s\nn\n")
    store.meta["AZURE_ACCESS_TOKEN"] = (kind, src, "10m")
    assert "AZURE_CLIENT_SECRET: looks secret" in run(AZ, "s\nn\n")
    store.meta["AZURE_ACCESS_TOKEN"] = (kind, src, "45m0s")  # same duration, Go formatting
    assert "AZURE_CLIENT_SECRET:" not in run(AZ, "")


def test_check_token_sweeps_stale_files_and_warns_on_short_lifetime(cfg, monkeypatch):
    d = cfg / "tokens"
    d.mkdir(parents=True)
    (d / "check-old.json").write_text("{}", encoding="utf-8")
    (d / "keep.json").write_text("{}", encoding="utf-8")

    class R:
        returncode, stdout, stderr = 0, "TOK", "expires_in=600"
    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, kw=kw)
        return R()
    monkeypatch.setattr(s.subprocess, "run", fake_run)
    problem, note = s.check_token({"client_secret": SECRET}, "45m")
    assert problem is None and "10 min" in note and "5m" in note
    assert not (d / "check-old.json").exists() and (d / "keep.json").exists()
    assert seen["argv"][1:4] == ["-I", "-m", "claude_sandbox.tokenhelper"] and seen["kw"]["cwd"] == cfg
    R.stderr = "expires_in=3599"
    assert s.check_token({"client_secret": SECRET}, "45m") == (None, None)
    if os.name != "nt":
        assert (d.stat().st_mode & 0o777) == 0o700


def _helper_with_raw(monkeypatch, raw: bytes, status=200):
    from claude_sandbox import tokenhelper as th
    import io, urllib.error

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class Opener:
        def open(self, req, timeout=None):
            if status != 200:
                raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(raw))
            return Resp(raw)
    monkeypatch.setattr(th.urllib.request, "build_opener", lambda *h: Opener())
    return th


def test_tokenhelper_rejects_huge_and_non_json_answers(tmp_path, monkeypatch, capsys):
    th = _helper_with_raw(monkeypatch, b"x" * (th_max() + 10))
    assert th.main([_cfg_file(tmp_path)]) == 1 and "too large" in capsys.readouterr().err
    th = _helper_with_raw(monkeypatch, b"x" * (th_max() + 10), status=500)
    assert th.main([_cfg_file(tmp_path)]) == 1 and "too large" in capsys.readouterr().err
    th = _helper_with_raw(monkeypatch, b"<html>nope</html>")
    assert th.main([_cfg_file(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error:") and "html" not in err
    th = _helper_with_raw(monkeypatch, b"<html>nope</html>", status=502)
    assert th.main([_cfg_file(tmp_path)]) == 1 and "502" in capsys.readouterr().err


def th_max():
    from claude_sandbox import tokenhelper
    return tokenhelper.MAX_BODY


def test_tokenhelper_200_with_error_field(tmp_path, monkeypatch, capsys):
    body = json.dumps({"error": "invalid_scope", "error_description": f"bad scope {SECRET}"}).encode()
    th = _helper_with_raw(monkeypatch, body)
    assert th.main([_cfg_file(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "invalid_scope" in err and SECRET not in err


def test_tokenhelper_reports_expires_in_only_when_asked(tmp_path, monkeypatch, capsys):
    th, _ = _fake_urlopen(monkeypatch, body={"access_token": "TOK", "expires_in": 600})
    monkeypatch.setenv("CS_TOKEN_INFO", "1")
    assert th.main([_cfg_file(tmp_path)]) == 0
    c = capsys.readouterr()
    assert c.out == "TOK" and "expires_in=600" in c.err


def test_agent_note_lists_names_hosts_and_how_never_values(cfg, tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(s, "brokered", lambda name: [
        s.Brokered("AZURE_ACCESS_TOKEN", ["api.powerbi.com"], "sbx-cs-PLACEHOLDER1", "command", "/x/python -I -m ...", "45m"),
        s.Brokered("STRIPE_KEY", ["api.stripe.com"], "sbx-cs-PLACEHOLDER2"),
    ])
    s.write_env(proj, {"LOG_LEVEL": "debug", "DB_URL": "postgres://localhost/db"})
    s.write_imports(proj, {"AZURE_CLIENT_SECRET": {"how": "t", "token_var": "AZURE_ACCESS_TOKEN", "fp": "x"}})
    note = s.agent_note("claude-proj", proj)
    assert "`AZURE_ACCESS_TOKEN`: OAuth access token for api.powerbi.com" in note
    assert "Authorization: Bearer $AZURE_ACCESS_TOKEN" in note and "never expiring" in note
    assert "Made from `AZURE_CLIENT_SECRET`" in note
    assert "`STRIPE_KEY`: secret for api.stripe.com" in note
    assert "`DB_URL`, `LOG_LEVEL`" in note
    assert "PLACEHOLDER" not in note and "postgres://" not in note and "python" not in note

    monkeypatch.setattr(s, "brokered", lambda name: [])
    s.write_env(proj, {})
    assert "No brokered credentials" in s.agent_note("claude-proj", proj)


def test_write_agent_note_writes_as_root_via_stdin(cfg, tmp_path, monkeypatch):
    from claude_sandbox import cli
    calls = []
    monkeypatch.setattr(s, "agent_note", lambda name, project: "NOTE\n")
    monkeypatch.setattr(cli.sbx, "run", lambda *a, **k: calls.append((a, k)) or
                        __import__("subprocess").CompletedProcess(a, 0, "", ""))
    cli.write_agent_note("claude-proj", tmp_path)
    (args, kw), = calls
    assert args[:5] == ("exec", "-i", "-u", "root", "claude-proj") and kw["input_"] == "NOTE\n"
    assert s.AGENT_NOTE in args[-1]
