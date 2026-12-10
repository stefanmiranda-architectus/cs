import json

import pytest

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
    store: dict[str, tuple[str, list[str]]] = {}  # env -> (value, hosts)
    monkeypatch.setattr(cli, "_existing_sandbox", lambda p: (proj, "claude-proj"))
    monkeypatch.setattr(s, "brokered", lambda name: [s.Brokered(k, h, f"ph-{k}") for k, (v, h) in store.items()])
    monkeypatch.setattr(s, "broker", lambda name, k, v, hosts: store.__setitem__(k, (v, hosts)))
    monkeypatch.setattr(s, "unbroker", lambda name, b: store.pop(b.env, None))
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
              "b\napi.example.com\np\ns\n")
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
              "b\n\n")
    assert "API_KEY: looks secret (currently brokered)" in out and "Enter keeps them" in out
    assert store["API_KEY"] == ("sk-NEWNEWNEWNEWNEWNEWNEWNEWNEW", ["api.example.com"])

    # removed from the sandbox behind cs's back (cs secrets rm / sbx): asked again
    del store["API_KEY"]
    out = run("API_KEY=sk-NEWNEWNEWNEWNEWNEWNEWNEWNEW\nLOG_LEVEL=debug\nDB_PASSWORD=hunter2hunter2\nNEW_FLAG=1\n",
              "b\napi.example.com\n")
    assert "API_KEY: looks secret\n" in out and "API_KEY" in store

    # --all asks about everything again
    out = run("API_KEY=sk-NEWNEWNEWNEWNEWNEWNEWNEWNEW\nLOG_LEVEL=debug\nDB_PASSWORD=hunter2hunter2\nNEW_FLAG=1\n",
              "s\np\ns\np\n", "--all")
    assert all(f"{k}:" in out for k in ("API_KEY", "LOG_LEVEL", "DB_PASSWORD", "NEW_FLAG"))


def test_reimport_offers_to_remove_what_the_file_dropped(importer):
    run, store, proj = importer
    run("API_KEY=sk-abcdefghijklmnopqrstuvwx\nLOG_LEVEL=debug\nOLD=x\n", "b\napi.example.com\np\np\n")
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
    run("API_KEY=sk-abcdefghijklmnopqrstuvwx\nTLS=abc\n", "b\napi.example.com\np\n")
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
    run(text, "b\napi.example.com\np\n")
    # hosts changed with sbx directly, and the passed value edited in the env file
    store["API_KEY"] = (store["API_KEY"][0], ["other.example.com"])
    s.write_env(proj, {"LOG_LEVEL": "trace"})
    out = run(text, "b\napi.example.com\np\n")
    assert "API_KEY: looks secret (currently brokered)" in out and "LOG_LEVEL: looks like plain config" in out
    assert store["API_KEY"][1] == ["api.example.com"] and s.read_env(proj)["LOG_LEVEL"] == "debug"


def test_reimport_failed_rebroker_says_the_key_is_gone(importer, monkeypatch):
    from claude_sandbox import sbx as sbxmod
    run, store, proj = importer
    text = "API_KEY=sk-abcdefghijklmnopqrstuvwx\n"
    run(text, "b\napi.example.com\n")

    def failing(name, k, v, hosts):
        store.pop(k, None)  # the real broker() unbrokers first
        raise sbxmod.SbxError("daemon hiccup")
    monkeypatch.setattr(s, "broker", failing)
    out = run("API_KEY=sk-CHANGEDCHANGEDCHANGEDCHANGED\n", "b\n\n")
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
