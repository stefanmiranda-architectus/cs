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
