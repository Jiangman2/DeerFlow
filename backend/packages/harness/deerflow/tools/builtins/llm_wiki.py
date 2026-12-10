"""Search the Wiki selected for the authenticated Gateway user."""

import os
import re
from pathlib import Path

from langchain.tools import tool

from deerflow.runtime.user_context import get_current_user

WIKI_ROOT = Path("/mnt/deerflow-wiki")
MAX_FILE_BYTES = 512 * 1024
MAX_RESULTS = 6
EXCERPT_LENGTH = 800


def select_wiki(root: Path, email: str | None) -> Path:
    """Select the mini Wiki whenever the account cannot be verified."""
    if email:
        try:
            lines = (root / "access" / "allowlist.txt").read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            lines = []
        allowed = {line.partition("#")[0].strip().casefold() for line in lines}
        if email.strip() and email.strip().casefold() in allowed:
            return root / "llm-wiki"
    return root / "mini-llm-wiki"


def search_wiki(wiki: Path, query: str) -> str:
    terms = re.findall(r"[\w]+", query[:500].casefold())
    if not terms:
        return "请提供要在 Wiki 中检索的主题或关键词。"
    if not wiki.is_dir():
        return "当前账号可用的 Wiki 尚未挂载。"

    matches: list[tuple[int, str, str]] = []
    for path in wiki.rglob("*.md"):
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(wiki.resolve()) or not path.is_file():
                continue
            with path.open("rb") as source:
                content = source.read(MAX_FILE_BYTES).decode("utf-8", errors="replace")
        except (OSError, RuntimeError):
            continue
        relative = path.relative_to(wiki).as_posix()
        normalized = content.casefold()
        score = sum(term in normalized or term in relative.casefold() for term in terms)
        if score:
            position = min((index for term in terms if (index := normalized.find(term)) >= 0), default=0)
            start = max(0, position - 160)
            matches.append((score, relative, content[start : start + EXCERPT_LENGTH]))
    if not matches:
        return "当前账号可用的 Wiki 中未找到匹配内容。请尝试更短的关键词。"
    matches.sort(key=lambda match: (-match[0], match[1]))
    return "\n\n".join(f"来源：{relative}\n{excerpt}" for _, relative, excerpt in matches[:MAX_RESULTS])


@tool(parse_docstring=True)
def llm_wiki_search(query: str) -> str:
    """Search the authorized LLM Wiki when the user asks to use llm-wiki or mini-llm-wiki.

    Args:
        query: Short topic or search keywords extracted from the user's request.
    """
    email = getattr(get_current_user(), "email", None)
    root = Path(os.environ.get("DEERFLOW_WIKI_ROOT", str(WIKI_ROOT)))
    return search_wiki(select_wiki(root, email), query)
