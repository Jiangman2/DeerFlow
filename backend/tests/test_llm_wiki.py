from types import SimpleNamespace

from deerflow.runtime.user_context import reset_current_user, set_current_user
from deerflow.tools.builtins.llm_wiki import llm_wiki_search, select_wiki


def test_wiki_search_uses_authenticated_email(tmp_path, monkeypatch):
    monkeypatch.setenv("DEERFLOW_WIKI_ROOT", str(tmp_path))
    access = tmp_path / "access"
    access.mkdir()
    (access / "allowlist.txt").write_text("# Accounts\n Allowed@example.org \n", encoding="utf-8")
    for name, text in (("llm-wiki", "oilfield private"), ("mini-llm-wiki", "oilfield public")):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "index.md").write_text(text, encoding="utf-8")

    for email, expected, excluded in (
        ("allowed@EXAMPLE.ORG", "private", "public"),
        ("other@example.org", "public", "private"),
        (None, "public", "private"),
    ):
        token = set_current_user(SimpleNamespace(id="test", email=email))
        try:
            result = llm_wiki_search.invoke({"query": "oilfield"})
            assert expected in result
            assert excluded not in result
        finally:
            reset_current_user(token)


def test_missing_allowlist_selects_mini(tmp_path):
    assert select_wiki(tmp_path, "allowed@example.org") == tmp_path / "mini-llm-wiki"
