"""Check that the installed bashwalker declares the runtime dependencies of pyproject.toml.

The release installs the locked dependencies first and the built file without any, so a
wheel or sdist that lost a `Requires-Dist` would still pass its tests and `pip check`.

    python -I .github/ci/check_metadata.py
"""

from __future__ import annotations

import sys
import tomllib
from importlib.metadata import requires
from pathlib import Path

from packaging.requirements import Requirement


def undeclared(wanted: list[str], declared: list[str]) -> set[str]:
    """The requirements in one list only; those of an extra do not count."""
    runtime = {str(r) for r in map(Requirement, declared) if "extra" not in str(r.marker)}
    return {str(Requirement(w)) for w in wanted} ^ runtime


def main() -> int:
    pyproject = Path(__file__).parents[2] / "pyproject.toml"
    wanted = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    wrong = undeclared(wanted, requires("bashwalker") or [])
    if wrong:
        print(f"::error::the package metadata and pyproject.toml differ: {sorted(wrong)}")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
