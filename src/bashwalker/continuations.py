"""Line continuations: bash removes them before it splits words, so the walker parses the
line without them and keeps where they were (#118)."""

from __future__ import annotations

import bisect
import re
from dataclasses import replace

import tree_sitter

from bashwalker import reasons
from bashwalker.facts import Invocation, Word
from bashwalker.grammar import _Scan, _escaped, _iter_nodes, parse_source
from bashwalker.trust import _backtick_body, _heredoc_start, _kept_quotes
from bashwalker.words import make_word

# Where a backslash-newline stays text, or where the first tree may not show what bash
# keeps (proposal 0002): with a continuation in one, the line is walked as written.
_KEPT_SPANS = frozenset((
    "raw_string", "ansi_c_string", "comment", "heredoc_body", "heredoc_start", "heredoc_end",
))


def _continuations(source: bytes) -> list[int]:
    """Where each line continuation starts: a backslash-newline whose backslash is not
    itself escaped. Each check looks back over its own run of backslashes only (Rule 5)."""
    found = []
    i = source.find(b"\\\n")
    while i >= 0:
        if not _escaped(source, i):
            found.append(i)
        i = source.find(b"\\\n", i + 1)
    return found


def _continuation_in(
    root: tree_sitter.Node, at: list[int], scan: _Scan, removed: bool = False
) -> tuple[bool, bool]:
    """Whether a continuation at ``at`` (sorted offsets) lies in a span the tree keeps, and
    whether one lies where the tree cannot show what bash keeps: a `=~` regex, a backtick
    substitution, which bash reads after removing a level of backslashes, or a line with
    single quotes bash keeps as text (``_kept_quotes``). One pass, a search per node.

    With ``removed``, ``at`` are where removed pairs were in the joined text: a pair at a
    node's first byte stood before the node (`al\\<newline>'pha'`), and one right after the
    `$` of a `$'…'` stood between `$` and the quote (`$\\<newline>'\\x41'` is `$'\\x41'`), so
    a pair is inside only past the node's opener."""
    kept = unclear = False
    for node in _iter_nodes(root, scan):
        if node.type in _KEPT_SPANS:
            hit = True
        elif node.type == "regex" or _backtick_body(node) is not None:
            hit = False
        else:
            continue
        inside = node.start_byte
        if removed:
            inside += 2 if node.type == "ansi_c_string" else 1
        k = bisect.bisect_left(at, inside)
        if k < len(at) and at[k] < node.end_byte:
            if hit:
                kept = True
            else:
                unclear = True
    if at and _kept_quotes(root, scan):
        unclear = True
    return kept, unclear


def _in_quoted_heredoc(
    root: tree_sitter.Node, source: bytes, at: list[int], scan: _Scan
) -> bool:
    """Whether a continuation at ``at`` lies in the lines bash reads as the body of a
    here-doc with a quoted delimiter, where it is text. The grammar's body node may start
    after one the body begins with (`cat <<'E'`, then `\\` alone on a line), which it takes
    for a word of the command line, so the lines are taken from the source (#131)."""
    for node in _iter_nodes(root, scan):
        if node.type != "heredoc_redirect" or not any(
            c.type == "heredoc_start" and any(q in c.text for q in (b"'", b'"', b"\\"))
            for c in node.children
        ):
            continue
        start = _heredoc_start(node, source, scan)
        if start is not None:
            k = bisect.bisect_left(at, start)
            if k < len(at) and at[k] < node.end_byte:
                return True
    return False


def _normalized(
    tree: tree_sitter.Tree, data: bytes, max_parse_seconds: float, scan: _Scan
) -> tuple[tree_sitter.Tree, bytes, list[int]] | str | None:
    """The line with its continuations removed, as bash's reader does (#118, proposal
    0002): the tree parsed from it, the text, and where in that text each removed pair
    was. None when the line has no continuation, or when a continuation lies in a span the
    tree keeps (single quotes, a comment, a here-doc): bash keeps it, and the line is
    walked as written. ``UNREMOVED`` when the line is walked as written because no tree
    shows what bash keeps (a regex, a backtick substitution, ``_kept_quotes``), or the
    joined tree puts a removed pair in such a span or places its here-docs otherwise: the
    line then needs that reason."""
    at = _continuations(data)
    if not at:
        return None
    kept, unclear = _continuation_in(tree.root_node, at, scan)
    if unclear:
        return reasons.UNREMOVED
    if kept or _in_quoted_heredoc(tree.root_node, data, at, scan):
        return None
    pieces, last = [], 0
    for i in at:
        pieces.append(data[last:i])
        last = i + 2
    pieces.append(data[last:])
    text = b"".join(pieces)
    removed = [i - 2 * k for k, i in enumerate(at)]
    joined = parse_source(text, max_parse_seconds)
    kept, unclear = _continuation_in(joined.root_node, removed, scan, removed=True)
    heredocs = [sum(1 for n in _iter_nodes(t.root_node, scan) if n.type == "heredoc_redirect")
                for t in (tree, joined)]
    if kept or unclear or heredocs[0] != heredocs[1]:
        return reasons.UNREMOVED
    return joined, text, removed


_BACKSLASH_PAIR = re.compile(r"\\(.)", re.S)


def _words_as_read(invocation: Invocation) -> Invocation:
    """``invocation``, from a line whose continuations were all removed (``_normalized``),
    with them removed from its words' sources too, for checks that read a source."""

    def as_read(word: Word) -> Word:
        if "\\\n" not in word.source:
            return word
        return make_word(
            _BACKSLASH_PAIR.sub(lambda m: "" if m[1] == "\n" else m[0], word.source)
        )

    return replace(invocation, words=tuple(map(as_read, invocation.words)))
