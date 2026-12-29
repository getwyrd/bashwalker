"""Fuzz ``walk()`` with Atheris (#196): text of any kind either gives facts that fit
together or is refused, in bounded time. ``check_walk`` has the checks.

    python fuzz/seeds.py corpus
    python fuzz/fuzz_walk.py corpus -max_total_time=60

Run it again on one input: ``python fuzz/fuzz_walk.py <file>``. A finding may be a
vulnerability: see "Fuzzing" in SECURITY.md before you share one.

It does not look for a command the walker fails to report. Only the comparison with bash
does that (``tests/test_differential.py``).
"""

from __future__ import annotations

import sys
from pathlib import Path

import atheris

sys.path.insert(0, str(Path(__file__).parents[1] / "tests"))

# Only Python code is instrumented: coverage guides the walker, not the C parser.
with atheris.instrument_imports(include=["bashwalker"]):
    import bashwalker  # noqa: F401

from invariants import check_walk  # noqa: E402


def one_input(data: bytes) -> None:
    # Bytes that are not UTF-8 become lone surrogates, which a caller can pass in too.
    check_walk(data.decode("utf-8", "surrogateescape"))


if __name__ == "__main__":
    atheris.Setup(sys.argv, one_input)
    atheris.Fuzz()
