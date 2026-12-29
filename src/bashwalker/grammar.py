"""The pinned grammar: the one entry point to the parser, the node kinds the rules name,
and helpers that read a node or the bytes around it."""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Iterator

import tree_sitter
import tree_sitter_bash

from bashwalker.facts import MAX_PARSE_SECONDS, ParseRefused
from bashwalker.words import _NAME_BYTES

LANGUAGE = tree_sitter.Language(tree_sitter_bash.language())

ERROR_KIND = "ERROR"
SIMPLE_KINDS = ("command", "declaration_command", "unset_command")
REDIRECT_KINDS = ("file_redirect", "heredoc_redirect", "herestring_redirect")
# Anonymous tokens that are redirect operators.
REDIRECT_OPERATORS = frozenset(
    (">", ">>", ">|", "&>", "&>>", "<>", ">&", "<&", ">&-", "<&-", "<", "<<", "<<-", "<<<")
)
INPUT_OPERATORS = ("<", "<&", "<&-")  # default descriptor 0

_PLAIN_DELIMITER = re.compile(r"[A-Za-z0-9_]+")
_QUOTED_DELIMITER = re.compile(r"'[^']*'|\"[^\"\\$`]*\"")
LOW_FD = ("0", "1", "2")


def named_kinds() -> tuple[str, ...]:
    """Every named node kind of the pinned grammar, plus ``ERROR``."""
    kinds = {
        LANGUAGE.node_kind_for_id(i)
        for i in range(LANGUAGE.node_kind_count)
        if LANGUAGE.node_kind_is_named(i) and LANGUAGE.node_kind_is_visible(i)
    }
    kinds.add(ERROR_KIND)
    return tuple(sorted(kinds))


def parse_source(source: bytes, max_seconds: float = MAX_PARSE_SECONDS) -> tree_sitter.Tree:
    """Parse ``source`` with the pinned grammar (the one entry point to the parser). Raises
    ``ParseRefused`` when that takes over ``max_seconds`` of CPU time: some short lines
    take the parser exponential time (`[ a =~ b ]|` repeated 30 times, #226).

    The parser asks between its steps whether to stop, so it can run past the limit by the
    one step it is in. It asks only when it reads the text through a callback, and a tree
    parsed that way reads each node's text through the callback again. So the first parse
    only shows that half the time is enough, and the second one, of the bytes, does the
    same work in the other half."""
    end = time.thread_time() + max_seconds / 2
    try:
        tree_sitter.Parser(LANGUAGE).parse(
            lambda offset, point: source[offset:],
            progress_callback=lambda offset, has_error: time.thread_time() >= end,
        )
        stopped = time.thread_time() >= end  # it does not ask on a short line
    except ValueError:  # what the binding raises for a parse that was stopped
        stopped = True
    if stopped:
        raise ParseRefused("parse budget exceeded")
    return tree_sitter.Parser(LANGUAGE).parse(source)


# How many nodes the passes of one ``walk()`` may visit per byte of the line. An ordinary
# line needs up to 28; tests and arithmetic nested in each other need over 200, since a
# check of each one reads all that is inside it.
_SCANS_PER_BYTE = 64


class _Scan:
    """Counts the nodes the passes over a tree visit outside the walk, for one ``walk()``
    of ``size`` bytes, and refuses the line when they are not linear in it (Rule 5, #191).
    Every such pass spends here; ``Walk.work`` counts the walk's own nodes."""

    def __init__(self, size: float) -> None:
        self.left = _SCANS_PER_BYTE * (size + 1)

    def spend(self) -> None:
        self.left -= 1
        if self.left < 0:
            raise ParseRefused("scan budget exceeded")


def _iter_nodes(root: tree_sitter.Node, scan: _Scan) -> Iterator[tree_sitter.Node]:
    stack = [root]
    while stack:
        node = stack.pop()
        scan.spend()
        yield node
        stack.extend(reversed(node.children))


def _ancestors(node: tree_sitter.Node, scan: _Scan) -> Iterator[tree_sitter.Node]:
    """The nodes above ``node``, nearest first."""
    above = node.parent
    while above is not None:
        scan.spend()
        yield above
        above = above.parent


def _exact(raw: bytes) -> str:
    """The text of a fact, or one compared with a fact: a lone surrogate the caller passed
    in is kept, so the text encodes back to the same bytes. Refused when the grammar cut a
    character in two, since the text is then not a word of the line (#214)."""
    try:
        return raw.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        pass  # raised below, so that the error, which holds the input, is not its context
    raise ParseRefused("a word the parser cut inside a character")


def _lenient(raw: bytes) -> str:
    """Text a check only searches for ASCII: a node may split a UTF-8 sequence, and what is
    not UTF-8 becomes U+FFFD."""
    return raw.decode("utf-8", "replace")


def _join_touching(nodes: Iterable[tree_sitter.Node]) -> list[list[tree_sitter.Node]]:
    """``nodes``, in source order, grouped into the words bash reads: pieces with nothing
    between them are one word, which the grammar splits (`A=(x)y`, `a"b"`). Line
    continuations are removed before parsing (#118), so none lies between the pieces."""
    groups: list[list[tree_sitter.Node]] = []
    for node in nodes:
        if groups and groups[-1][-1].end_byte == node.start_byte:
            groups[-1].append(node)
        else:
            groups.append([node])
    return groups


def _span(pieces: list[tree_sitter.Node]) -> tuple[int, int]:
    """Where the word that ``pieces`` make up starts and ends."""
    return pieces[0].start_byte, pieces[-1].end_byte


def _opening(source: bytes, node: tree_sitter.Node) -> int:
    """Where an expansion's or a substitution's `$` or backtick is. In double quotes the
    grammar puts the blanks before it into the node when nothing else is between it and the
    opening quote or the expansion before it (`"$a $(id)"`, #203), so the node's own start
    is not where it opens."""
    start = node.start_byte
    while start < node.end_byte and source[start] in b" \t\n\r\v\f":
        start += 1
    return start


def _heredoc_runs(source: bytes) -> list[tuple[int, int]]:
    """Every run of exactly two ``<`` in the text: what bash reads as a here-doc
    operator wherever ``<<`` is an operator at all."""
    runs, i, n = [], 0, len(source)
    while i < n:
        if source[i] == 0x3C:
            j = i
            while j < n and source[j] == 0x3C:
                j += 1
            if j - i == 2:
                runs.append((i, j))
            i = j
        else:
            i += 1
    return runs


# Quoted or escaped text that bash may later read as a variable reference (`printf -v`,
# `read`, `test -v`, `[[ -v ]]`, `let`, `local`, `declare -n`, `${!v}`): a subscript in
# it is evaluated, and a substitution there runs although the tree never parsed it
# (`printf -v 'a[$(id)0]' x`). Any such text is flagged, wherever it is; harmless text
# such as `echo 'a[$(x)]'` is flagged too, which fails closed.
_TEXT_KINDS = ("word", "raw_string", "string", "ansi_c_string", "concatenation")


def _is_arithmetic(node: tree_sitter.Node) -> bool:
    if node.type in ("arithmetic_expansion", "c_style_for_statement"):
        return True
    return node.type == "compound_statement" and node.text.startswith(b"((")


def _joined_across_lines(node: tree_sitter.Node) -> bool:
    """Whether a simple command's parts are separated by an unescaped line break, which
    ends a command in bash (`HOME=/dev <<<$x` then a new line `if …` parses as one
    command named `if`)."""
    parts = node.children
    for before, after in zip(parts, parts[1:]):
        gap = node.text[before.end_byte - node.start_byte : after.start_byte - node.start_byte]
        if b"\n" in gap.replace(b"\\\n", b""):
            return True
    return False


def _quoted_heredoc(body: tree_sitter.Node) -> bool:
    """Whether a here-doc body's delimiter is quoted, so bash expands nothing in it."""
    redirect = body.parent
    if redirect is None:
        return False
    for child in redirect.children:
        if child.type == "heredoc_start":
            return child.text[:1] in (b"'", b'"')
    return False


# A bash identifier: what bash takes as the NAME of a `NAME=value` assignment (#57).
_IDENTIFIER = re.compile(_NAME_BYTES)

# The nodes a `[ … ]` test is built of: expressions the walker looks through, and the
# word-level nodes and operator tokens whose text is one of the command's words.
_TEST_EXPRESSIONS = ("unary_expression", "binary_expression", "parenthesized_expression")


def _is_bracket_test(node: tree_sitter.Node) -> bool:
    """A single-bracket test, `[ … ]`, which bash runs as the command `[`."""
    return node.type == "test_command" and bool(node.children) and node.children[0].type == "["


_METACHARS = frozenset(b" \t\n;&|()<>")


def _escaped(text: bytes, index: int) -> bool:
    """Whether the byte at ``index`` is escaped: an odd run of backslashes before it."""
    run = 0
    while index - run - 1 >= 0 and text[index - run - 1] == 0x5C:
        run += 1
    return run % 2 == 1


def _metachar_or_edge(source: bytes, index: int) -> bool:
    """Whether the byte at ``index`` ends a bash word (an unescaped metacharacter), or
    there is none (`\\ [` is the word ` [`, not a boundary)."""
    if index < 0 or index >= len(source):
        return True
    return source[index] in _METACHARS and not _escaped(source, index)


def _is_whole_word(source: bytes, start: int, end: int) -> bool:
    """Whether bash starts a word at ``start`` and ends one at ``end``, where the grammar
    does."""
    return _metachar_or_edge(source, start - 1) and _metachar_or_edge(source, end)


def _unescaped_metachar(text: bytes, allowed: frozenset = frozenset()) -> bool:
    """Whether ``text`` holds an unescaped metacharacter not in ``allowed``."""
    return any(c in _METACHARS and c not in allowed and not _escaped(text, i)
               for i, c in enumerate(text))


def _node_text(node: tree_sitter.Node) -> str:
    return _lenient(node.text)
