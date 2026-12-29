"""What must hold for the walk of any text at all. The unit tests check it on their lines
and the fuzz target (``fuzz/fuzz_walk.py``) on lines it makes up (#196). It needs no pytest
and no bash, so it cannot tell whether a fact is true, only whether the facts fit together.
"""

from __future__ import annotations

import ast
import itertools
import re
import time
from pathlib import Path

import bashwalker

# Far above what the limits allow (0.5 s for the parse, 4096 nodes), so that a slow machine
# is no finding.
MAX_SECONDS = 5.0

# Every text the package raises `ParseRefused` with. A message that carried input would not
# be among them. "input over … KiB" is the one that is put together, from the limit.
REFUSALS = frozenset(
    text
    for file in Path(bashwalker.__file__).parent.glob("*.py")
    for text in re.findall(r'ParseRefused\("([^"]+)"\)', file.read_text(encoding="utf-8"))
) | {f"input over {bashwalker.Limits().max_input_bytes // 1024} KiB"}


def suite_texts(max_bytes: int = 512) -> set[str]:
    """Every text in the test suite short enough to be a command line, the fuzzer's first
    inputs. Not all are one, which does no harm: any text must hold."""
    return {
        node.value
        for file in Path(__file__).parent.glob("test_*.py")
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and 0 < len(to_bytes(node.value)) <= max_bytes
    }


def to_bytes(text: str) -> bytes:
    """The fuzzer's input for ``text``; ``to_text`` gives it back."""
    return text.encode("utf-8", "surrogatepass")


def to_text(data: bytes) -> str:
    """The line for the fuzzer's bytes. Any bytes give one: those that are not UTF-8 become
    lone surrogates, which a caller can pass in too."""
    try:
        return data.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        return data.decode("utf-8", "surrogateescape")


# Construct words that may match more than their own text (`=~`, or any pattern under
# `nocasematch`), so one may be reported as not literal although all its parts are.
_MATCHING = ("case_pattern", "test_pattern", "test_regex")


def check_word(word: bashwalker.Word, matching: bool = False) -> None:
    """The parts cover the source in order; a word is literal exactly when every part is;
    then their text is the word's text; an unresolved part carries no text."""
    assert "".join(p.source for p in word.parts) == word.source
    assert all(p.source for p in word.parts) or word.source == ""
    literal = all(p.literal for p in word.parts)
    assert word.literal == literal or matching and literal
    if word.literal:
        assert "".join(p.text for p in word.parts) == word.text
    for part in word.parts:
        assert part.literal == (part.text is not None)
        if part.literal and part.quoting == "single":
            # A part's source is its own text, with the quote marks in it.
            assert part.source.replace("'", "") == part.text
        assert part.quoting in ("unquoted", "single", "double", "ansi-c", "locale")
    # Adjacent literal parts in the same quoting are one part.
    for one, two in itertools.pairwise(word.parts):
        assert not (one.literal and two.literal and one.quoting == two.quoting)


def check_walk(line: str) -> bashwalker.Walk | None:
    """Walk ``line`` and check the result; None when it is refused. An exception other than
    ``ParseRefused`` passes through."""
    start = time.process_time()
    try:
        walked = bashwalker.walk(line)
        assert isinstance(walked, bashwalker.Walk)
    except bashwalker.ParseRefused as refused:
        walked = None
        assert str(refused) in REFUSALS, "a refusal with a text of its own"
    assert time.process_time() - start < MAX_SECONDS, "far beyond the limits"
    if walked is None:
        return None
    for construct in walked.construct_words:
        if construct.word.parts is not None:
            check_word(construct.word, construct.role in _MATCHING)
    words = [*walked.words, *(w for i in walked.invocations for w in i.words)]
    words += [r.target for r in walked.redirects if r.target is not None]
    for word in words:
        if word.parts is not None:
            check_word(word)
    assert walked.work <= bashwalker.Limits().max_work
    if walked.untrusted:
        assert {i.stdin.kind for i in walked.invocations} <= {"unknown"}
    for invocation in walked.invocations:
        bashwalker.command_head(invocation)
        bashwalker.may_rewire_stdin(invocation)
    return walked
