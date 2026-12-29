"""The CI's locked requirements against pyproject.toml (#195)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from check_metadata import undeclared
from packaging.requirements import Requirement  # pytest needs it, so it is there

HERE = Path(__file__).parent
PROJECT = tomllib.loads((HERE.parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
PIN = re.compile(r"([A-Za-z0-9._-]+)==([^\s;\\]+)")


def pins(name: str) -> dict[str, str]:
    lines = (HERE / name).read_text(encoding="utf-8").splitlines()
    return dict(m.groups() for m in map(PIN.match, lines) if m)


def test_the_grammar_pins_are_the_ones_that_ship():
    """A grammar bump in one file only would test one version and ship another."""
    shipped = dict(PIN.fullmatch(d).groups() for d in PROJECT["project"]["dependencies"])
    assert set(shipped) == {"tree-sitter", "tree-sitter-bash"}
    for name in ("requirements.in", "requirements.txt"):
        assert {k: v for k, v in pins(name).items() if k in shipped} == shipped, name


def test_the_test_and_build_dependencies_are_locked_at_an_allowed_version():
    """`pip check` looks at the runtime dependencies only."""
    needed = PROJECT["project"]["optional-dependencies"]["dev"] + PROJECT["build-system"]["requires"]
    locked = pins("requirements.txt")
    for requirement in map(Requirement, needed):
        assert requirement.specifier.contains(locked[requirement.name]), str(requirement)


def test_a_lost_runtime_requirement_is_found():
    wanted = ["tree-sitter==0.27.0", "tree-sitter-bash==0.25.1"]
    extra = 'pytest>=8; extra == "dev"'
    assert undeclared(wanted, [*wanted, extra]) == set()
    assert undeclared(wanted, [wanted[0], extra]) == {wanted[1]}
    assert undeclared(wanted, []) == set(wanted)
    assert undeclared(wanted, [*wanted, "requests"]) == {"requests"}
