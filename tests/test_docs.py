"""Documentation must not drift from the code: every environment variable the code reads is documented."""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {"tests", "legacy", ".git", "static", "docs", "__pycache__"}
PATTERNS = [
    re.compile(r"""getenv\(\s*["']([A-Z][A-Z0-9_]+)["']"""),
    re.compile(r"""_env_(?:num|bool)\(\s*["']([A-Z][A-Z0-9_]+)["']"""),
    re.compile(r"""os\.environ(?:\.get)?\(?\[?\s*["']([A-Z][A-Z0-9_]+)["']"""),
]
INTERNAL = {"PATH", "HOME"}


def env_vars_in_code():
    found = set()
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for name in files:
            if name.endswith(".py"):
                text = open(os.path.join(base, name), encoding="utf-8").read()
                for rx in PATTERNS:
                    found.update(rx.findall(text))
    return found - INTERNAL


def read(*parts):
    return open(os.path.join(ROOT, *parts), encoding="utf-8").read()


def test_every_env_var_is_in_configuration_doc():
    doc = read("docs", "CONFIGURATION.md")
    missing = sorted(v for v in env_vars_in_code() if f"`{v}`" not in doc)
    assert not missing, f"undocumented environment variables: {missing}"


def test_every_env_var_is_in_env_example():
    example = read(".env.example")
    missing = sorted(v for v in env_vars_in_code() if not re.search(rf"^#?\s*{v}=", example, re.M))
    assert not missing, f"missing from .env.example: {missing}"


def test_docs_exist_and_architecture_has_a_mermaid_diagram():
    for name in ("ARCHITECTURE.md", "CONFIGURATION.md", "BACKTESTING.md", "SUBSCRIBER_API.md"):
        assert os.path.getsize(os.path.join(ROOT, "docs", name)) > 1000
    assert "```mermaid" in read("docs", "ARCHITECTURE.md")
    assert "## [2.2.0]" in read("CHANGELOG.md")


def test_changelog_version_matches_server():
    import server
    assert f"## [{server.VERSION}]" in read("CHANGELOG.md")
