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


def test_classify():
    assert s.classify("EMPTY", "") == "empty"
    assert s.classify("DATABASE_URL", "postgres://u:p@db:5432/app") == "connection"
    assert s.classify("REDIS_URL", "redis://:secret@cache:6379/0") == "connection"
    assert s.classify("REDIS_URL", "redis://localhost:6379/0") == "plain"
    assert s.classify("OPENAI_API_KEY", "sk-123") == "secret"
    assert s.classify("JWT_SECRET", "abc") == "secret"
    assert s.classify("LOG_LEVEL", "debug") == "plain"


def test_env_file_roundtrip(cfg, tmp_path):
    s.write_env(tmp_path, {"A": "1", "B": "x=y"})
    assert s.read_env(tmp_path) == {"A": "1", "B": "x=y"}
    assert s.env_file(tmp_path).suffix == ".env"
