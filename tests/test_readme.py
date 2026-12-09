"""README.md is also the project page on PyPI (pyproject.toml `readme`).

PyPI resolves a relative link against pypi.org, so every link in the README must be an
absolute URL (#71). Links into this repository point at `main` on GitHub; each one must
name a file or directory that exists, the check docs_links.py makes for relative links.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
REPO = re.compile(r"https://github\.com/getwyrd/bashwalker/(?:blob|tree)/main/([^)#\s]+)")
LINKS = re.findall(r"\]\(([^)\s]+)\)", README)


def test_readme_has_links() -> None:
    assert LINKS, "the pattern found no Markdown links; the test would check nothing"


def test_readme_links_are_absolute() -> None:
    relative = [link for link in LINKS if not re.match(r"(https?|mailto):", link)]
    assert relative == [], f"relative links break on PyPI: {relative}"


def test_readme_links_into_the_repo_exist() -> None:
    missing = [m.group(1) for link in LINKS if (m := REPO.match(link))
               and not (ROOT / m.group(1)).exists()]
    assert missing == [], f"README links to files that are not in the repo: {missing}"
