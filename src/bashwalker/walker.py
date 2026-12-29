"""Rule 2: the walk, with one handler per named node kind of the grammar, and the stdin
facts of Rule 3."""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable
from dataclasses import dataclass, replace

import tree_sitter

from bashwalker.arithmetic import _ARITHMETIC_TESTS, _word_pure
from bashwalker.checks import (
    DECLARATION_BUILTINS,
    NAMEREF_BUILTINS,
    UNREADABLE,
    _ASSIGNMENT_WORD,
    _LOOPS,
    _MAY_BE_ASSIGNMENT,
    _assigns_after_time,
    _builtin_head,
    _exec_changes_stdin,
    _may_rerun,
    _moves_stdin,
    _skip_prefixes,
    _stdin_after,
    _time_reserved,
)
from bashwalker.facts import (
    DEFAULT_LIMITS,
    PIPE,
    UNKNOWN,
    Assignment,
    ConstructWord,
    Invocation,
    Limits,
    ParseRefused,
    Redirect,
    Stdin,
    Walk,
    Word,
)
from bashwalker.grammar import (
    ERROR_KIND,
    INPUT_OPERATORS,
    LOW_FD,
    REDIRECT_KINDS,
    REDIRECT_OPERATORS,
    SIMPLE_KINDS,
    _IDENTIFIER,
    _PLAIN_DELIMITER,
    _QUOTED_DELIMITER,
    _TEST_EXPRESSIONS,
    _escaped,
    _exact,
    _heredoc_runs,
    _is_bracket_test,
    _iter_nodes,
    _lenient,
    _metachar_or_edge,
    _node_text,
    _opening,
    _touch,
    _unescaped_metachar,
    named_kinds,
)
from bashwalker.trust import _bracket_redirects, _heredoc_start
from bashwalker.words import (
    _NAME,
    _NAMED_DESCRIPTOR,
    _NAME_BYTES,
    _is_descriptor_token,
    _reads_as_written,
    _unquoted_any,
    make_word,
)

# Operators that take no descriptor: bash passes a number written right before them to the
# command (`printf %s 0&>out` writes `0`).
NO_DESCRIPTOR_OPERATORS = ("&>", "&>>")


def _is_relative_target(operator: str, target: Word | None) -> bool:
    """A file target that the cwd or ``~`` places (not a dup or close of 0-2)."""
    if target is None:
        return False
    if operator in (">&", "<&") and re.fullmatch(r"[012]-?|-", target.text):
        return False
    return target.source.startswith("~") or not target.text.startswith("/")


def _is_output(descriptor: str | None, operator: str, kind: str) -> bool:
    if kind != "file_redirect":
        return False
    if operator in INPUT_OPERATORS and descriptor in (None, "0"):
        return False
    return True


@dataclass(eq=False)
class Shell:
    """One shell environment: the shell itself, or a subshell (`( … )`, a pipeline stage,
    a substitution, a command run with `&`), whose `exec` redirects end with it (#202)."""

    parent: Shell | None  # the one it takes its stdin from; None when that is a pipe
    in_function: bool = False  # a function body, which runs where it is called
    loop: int | None = None  # where the outermost loop being walked in it starts
    # From where in the source its stdin may be another one, since an `exec` or a redirect
    # that moves descriptor 0 changed it.
    changed_from: int | None = None


@dataclass(frozen=True)
class Ctx:
    stdin: Stdin
    in_function: bool = False
    role: str | None = None  # how a variable_assignment child is used
    # In a simple command's redirects: the stdin its words are expanded with. bash
    # expands words before it performs any redirect.
    command_stdin: Stdin | None = None
    # For a list or a pipeline the grammar put in a pipeline (`a | b | c && d`): the stdin
    # the outer one was given, which the commands bash runs after it read.
    after_pipeline: Stdin | None = None
    # The shell environment the node runs in.
    shell: Shell | None = None


Handler = Callable[["Walker", tree_sitter.Node, Ctx, int, tuple], object]


class Walker:
    def __init__(
        self,
        source: bytes,
        layer: Walk,
        limits: Limits = DEFAULT_LIMITS,
        written: bytes | None = None,
        removed: list[int] | None = None,
    ) -> None:
        # The text the tree was parsed from. With line continuations removed (#118) it is
        # what bash reads: every offset, node text and check works on it. ``written`` is
        # the line as written, and ``removed`` where in ``source`` each removed
        # backslash-newline was; ``text``, ``span`` and ``position`` map back to it, so
        # every fact shows the line as written.
        self.source = source
        self.written = source if written is None else written
        self.removed = removed or []
        self.layer = layer
        self.limits = limits
        self.visits: dict[tuple[int, int, int], int] = {}
        self.work = 0
        self.heredoc_runs = _heredoc_runs(source)
        # Words written after a file redirect's target (`cat <a b`): tree-sitter-bash puts
        # them under the redirect, bash passes them to the command. Keyed by the
        # redirect's id until the simple command that owns the redirect takes them.
        self.operands: dict[int, list[tuple[int, int]]] = {}
        # Where a here-string's word ends when the grammar ends it early and the piece it
        # touches is a separate node (`<<<a<(echo b)`: bash's word is `a/dev/fd/63`), by
        # the redirect's id.
        self.herestring_ends: dict[int, int] = {}
        # Where each redirect target starts, so a later redirect's descriptor that is
        # the same token is caught (`>& 2>f`, #82).
        self.target_starts: set[int] = set()
        # A descriptor the tree shows as one word before a redirect, by where the redirect
        # starts: its key may hold quoted blanks (`{v['a b']}>x`), which
        # `adjacent_token`'s scan stops at (#110).
        self.descriptor_words: dict[int, int] = {}
        # Per invocation, in the same order: its command node's byte span and whether a
        # loop or function body around it may run it again after later commands.
        self.spans: list[tuple[int, int, bool]] = []
        # Command and process substitutions walked so far (each may read stdin).
        self.substitutions = 0
        # Every shell environment, a parent before its subshells, and per invocation (in
        # the same order) the one it runs in.
        self.shells: list[Shell] = []
        self.shell_of: list[Shell] = []

    def new_shell(self, parent: Shell | None, in_function: bool = False) -> Shell:
        shell = Shell(parent, in_function)
        self.shells.append(shell)
        return shell

    def add_invocation(self, node: tree_sitter.Node, invocation: Invocation, ctx: Ctx) -> None:
        self.layer.invocations.append(invocation)
        self.spans.append((node.start_byte, node.end_byte, _may_rerun(node)))
        self.shell_of.append(ctx.shell)
        if _exec_changes_stdin(invocation):
            self.stdin_changes(node, ctx)

    def stdin_changes(self, node: tree_sitter.Node, ctx: Ctx) -> None:
        """``node`` may leave the shell it runs in with another stdin."""
        # In a loop, also what is written before it, on the next pass.
        start = node.start_byte if ctx.shell.loop is None else ctx.shell.loop
        before = ctx.shell.changed_from
        ctx.shell.changed_from = start if before is None else min(before, start)

    def note_untrusted(self, feature: str) -> None:
        """Rule 1, for a feature only the walk can see."""
        if feature not in self.layer.untrusted:
            self.layer.untrusted += (feature,)

    def text(self, node: tree_sitter.Node) -> str:
        return self.span(node.start_byte, node.end_byte)

    def joined(self, node: tree_sitter.Node) -> str:
        """The node's text as bash reads it, its line continuations removed: for a name,
        which checks and callers compare (`PS\\<newline>4` is `PS4`, #129)."""
        return _exact(self.source[node.start_byte : node.end_byte])

    def span(self, start: int, end: int) -> str:
        """The text from ``start`` to ``end`` as written: with the line continuations
        removed inside it put back (`al\\<newline>pha`), so ``make_word`` reads it as bash
        does and its parts join to the source."""
        if not self.removed:
            return _exact(self.source[start:end])
        return _exact(self.written[self.position(start) : self.position(end, True)])

    def position(self, offset: int, end: bool = False) -> int:
        """Where ``offset`` of the parsed text is in the line as written. A removed
        continuation at the offset itself belongs to the text before it at an end, and
        to the text after it at a start."""
        if not self.removed:
            return offset
        before = (bisect.bisect_left if end else bisect.bisect_right)(self.removed, offset)
        return offset + 2 * before

    def visit(self, node: tree_sitter.Node, ctx: Ctx, depth: int, bound: tuple = ()):
        self.work += 1
        if self.work > self.limits.max_work:
            raise ParseRefused("work budget exceeded")
        if depth > self.limits.max_depth:
            raise ParseRefused("nesting too deep")
        kind = ERROR_KIND if node.is_error else node.type
        handler = HANDLERS.get(kind)
        if handler is None:
            raise ParseRefused("unhandled node kind")
        key = (node.id, node.start_byte, node.end_byte)
        self.visits[key] = self.visits.get(key, 0) + 1
        if kind in _LOOPS and ctx.shell.loop is None:
            ctx.shell.loop = node.start_byte
            result = handler(self, node, ctx, depth, bound)
            ctx.shell.loop = None
            return result
        return handler(self, node, ctx, depth, bound)

    # Descriptor written right before a redirect operator that the tree did not attach
    # (`cat 0>&-` parses as the argument `0` and the redirect `>&-`).
    def adjacent_token(self, start: int) -> tuple[int, str] | None:
        """The token written right before ``start`` and its text as bash reads it: from
        the parsed text, whose line continuations are removed (#118)."""
        source, i = self.source, start
        if start in self.descriptor_words:
            i = self.descriptor_words[start]
            return i, _exact(source[i:start])
        while i > 0 and source[i - 1] not in b" \t\n;&|()<>":
            i -= 1
        if i == start:
            return None
        return i, _exact(source[i:start])

    def note_descriptor_word(self, start: int, end: int) -> None:
        """Remember the word at ``start``-``end``, which the tree shows whole, if it is a
        `{name}` descriptor of a redirect that starts at ``end``."""
        text = _exact(self.source[start:end])
        if _NAMED_DESCRIPTOR.fullmatch(text) and _metachar_or_edge(self.source, start - 1):
            self.descriptor_words[end] = start

    def in_heredoc_run(self, start: int) -> bool:
        """True when ``start`` is inside a ``<<`` run with no descriptor in
        front of it, or a literal 0-2 (``3<<E`` and ``{x}<<E`` are never exempt)."""
        for a, b in self.heredoc_runs:
            if a <= start < b:
                token = self.adjacent_token(a)
                return token is None or token[1] in LOW_FD
        return False


def _children(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    if bound:
        ctx = _apply_compound(walker, bound, ctx, depth)
    for child in node.named_children:
        walker.visit(child, _async(walker, child, ctx), depth + 1)


def _subshell(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    ctx = _apply_compound(walker, bound, ctx, depth)
    _children(walker, node, replace(ctx, shell=walker.new_shell(ctx.shell)), depth)


def _async(walker: Walker, child: tree_sitter.Node, ctx: Ctx) -> Ctx:
    """A command, pipeline or list run with `&` reads `/dev/null` without job control and
    is stopped if it reads the terminal with it: its stdin is not proven (its own
    redirects still set one)."""
    after = child.next_sibling
    if after is not None and not after.is_named and after.type == "&":
        return replace(ctx, stdin=UNKNOWN, shell=walker.new_shell(None))
    return ctx


def _consumed(stdin: Stdin, substituted: bool) -> Stdin:
    """A literal feed that a substitution in a later redirect may have read part of
    (``bash <<<'#cmd' >"$(read -N 1 s)"`` gives ``bash`` ``cmd``) is no longer proven."""
    if substituted and stdin.kind == "literal":
        return UNKNOWN
    return stdin


def _apply_compound(walker: Walker, bound: tuple, ctx: Ctx, depth: int) -> Ctx:
    """Redirects on a compound command: record them, and let them set the stdin the
    commands inside inherit.

    A literal feed is never passed on: the commands inside share it, so one can consume
    part of it before the next reads (``{ read -N 1 s; bash; } <<<'#cmd'`` gives ``bash``
    ``cmd``), and a loop reads on where the last pass stopped. They get ``unknown``."""
    stdin = ctx.stdin
    for node in bound:
        # Each redirect's substitutions read the stdin the earlier ones set.
        before = walker.substitutions
        visited = walker.visit(node, replace(ctx, stdin=stdin), depth + 1)
        stdin = _consumed(stdin, walker.substitutions != before)
        for record in visited:
            stdin = _stdin_after(record, stdin)
    if stdin.kind == "literal":
        stdin = UNKNOWN
    return replace(ctx, stdin=stdin)


def _error(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    for child in node.children:
        loose = (not child.is_named and child.type in REDIRECT_OPERATORS) or (
            child.child_count == 0 and child.is_error
        )
        if loose:
            text = walker.text(child)
            if child.is_named and not any(c in text for c in "<>"):
                continue
            walker.layer.redirects.append(
                Redirect(
                    kind="loose",
                    descriptor=None,
                    operator=child.type,
                    target=None,
                    readable=False,
                    output=False,
                    feed=None,
                    display=text,
                    heredoc_operator=walker.in_heredoc_run(child.start_byte),
                    start=walker.position(child.start_byte),
                )
            )
    _children(walker, node, ctx, depth, bound)


_TEST_WORDS = (
    "word", "string", "raw_string", "concatenation", "simple_expansion", "expansion",
    "command_substitution", "process_substitution", "ansi_c_string", "translated_string",
    "number", "test_operator", "arithmetic_expansion",
)


def _bracket_words(
    node: tree_sitter.Node, skip: set[int], skipped: list[tuple[int, int]], source: bytes
) -> list[tuple[int, int]] | None:
    """The byte spans of the words bash splits a `[ … ]` test into, from `[` to `]`, or
    None when the tree holds a node the walker does not know there. Tokens in ``skip``
    (a loose `<`/`>` and its target) are not words; their spans go to ``skipped``."""
    pieces: list[tuple[int, int]] = []
    stack = list(node.children)  # iterative, as in `_bracket_operators`
    while stack:
        n = stack.pop()
        if n.id in skip:
            skipped.append((n.start_byte, n.end_byte))
        elif not n.is_named or n.type in _TEST_WORDS:
            pieces.append((n.start_byte, n.end_byte))
        elif n.type == "extglob_pattern":
            # The right side of `==`/`!=` (`[ a == b* ]`): one word to bash, unless the
            # grammar read it across an unescaped metacharacter: whitespace ends the word,
            # and `(`, `|` and the like are shell syntax (`[ x == a(b) ]` is an error).
            if _unescaped_metachar(n.text):
                return None
            pieces.append((n.start_byte, n.end_byte))
        elif n.type in _TEST_EXPRESSIONS:
            stack.extend(n.children)
        else:
            return None
    # Pieces with no space between them are one bash word (`a"b"`), as in `_simple`.
    words: list[list[int]] = []
    for start, end in sorted(pieces):
        if words and _touch(words[-1][1], start):
            words[-1][1] = end
        else:
            words.append([start, end])
    return [(start, end) for start, end in words]


def _test_command(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    """``[ … ]``: bash runs ``[`` as a command like any other (a builtin, which a function
    or a disabled builtin can replace), so the test is reported as an Invocation of
    ``[`` with its words, redirects and stdin (#30). Each ``<``/``>`` inside is a
    redirection bash would perform, with a target the tree does not give, so it is
    recorded as loose (Rule 1 also marks it). ``[[ … ]]`` is a keyword: no Invocation."""
    loose: list[Redirect] = []
    skip: set[int] = set()
    for token in _bracket_redirects(node):
        after = token.next_sibling
        end = after.end_byte if after is not None else token.end_byte
        skip.add(token.id)
        if after is not None:
            skip.add(after.id)
        record = Redirect(
            kind="loose",
            descriptor=None,
            operator=token.type,
            target=None,
            readable=False,
            output=False,
            feed=None,
            display=walker.span(token.start_byte, end),
            heredoc_operator=False,
            start=walker.position(token.start_byte),
            in_test=True,
        )
        walker.layer.redirects.append(record)
        loose.append(record)
    if not _is_bracket_test(node):
        _publish(walker, _test_operands(walker, node))
        _children(walker, node, ctx, depth, bound)
        return

    # As for a simple command, the words are expanded before the redirects are
    # performed: substitutions in them read the stdin the command was given.
    for child in node.named_children:
        walker.visit(child, _async(walker, child, ctx), depth + 1)
    skipped: list[tuple[int, int]] = []
    spans = _bracket_words(node, skip, skipped, walker.source)
    # Cross-check: between the words (and any loose redirect taken out) there is only
    # blank space, so the words cover the test as bash splits it.
    covered = sorted((spans or []) + skipped)
    gaps_ok = spans is not None and all(
        re.fullmatch(r"[ \t]+", walker.span(a_end, b_start))
        for (_, a_end), (b_start, _) in zip(covered, covered[1:])
    )
    if spans is None or not gaps_ok or not spans or walker.span(*spans[0]) != "[":
        # Still an invocation of `[`, with the rest as one word the walker cannot read.
        walker.note_untrusted("[ … ] test the walker cannot split into words")
        rest = walker.span(node.children[0].end_byte, node.end_byte)
        words = [Word(text="[", literal=True, source="["),
                 Word(text=rest, literal=False, source=rest)]
    else:
        words = [make_word(walker.span(start, end)) for start, end in spans]
        # A lone `[` is no glob pattern for bash (it needs a closing `]` in the same word),
        # so the command name is literal.
        words[0] = Word(text="[", literal=True, source="[")
    walker.layer.words.extend(words)

    records: list[Redirect] = []
    stdin = ctx.stdin
    for child in sorted(bound, key=lambda n: n.start_byte):
        before = walker.substitutions
        visited = walker.visit(child, replace(ctx, stdin=stdin, command_stdin=ctx.stdin),
                               depth + 1)
        stdin = _consumed(stdin, walker.substitutions != before)
        for record in visited:
            records.append(record)
            stdin = _stdin_after(record, stdin)
    if any(r.operator in INPUT_OPERATORS or r.operator == "<>" for r in loose):
        stdin = UNKNOWN  # a loose `<` inside the test reads a file the tree does not give
    walker.add_invocation(
        node,
        Invocation(
            kind="command",
            words=tuple(words),
            assignments=(),
            redirects=tuple(records + loose),
            stdin=stdin,
            in_function=ctx.in_function,
            time_reserved=True,
        ),
        ctx,
    )


# The `[[ … ]]` operators whose right-hand side is a pattern (`=~` takes a regex).
_PATTERN_OPERATORS = ("==", "=", "!=")


def _publish(walker: Walker, pieces: list[tuple[tree_sitter.Node, str]]) -> None:
    """Record the words bash reads from ``pieces`` (node, role) as ``ConstructWord``s.
    Pieces of one role with no space between them are one bash word, as in `_simple`."""
    groups: list[list] = []
    for node, role in sorted(pieces, key=lambda p: p[0].start_byte):
        if node.type == "comment":
            continue
        if (groups and _touch(groups[-1][1], node.start_byte)
                and groups[-1][2] == role):
            groups[-1][1] = node.end_byte
        else:
            groups.append([node.start_byte, node.end_byte, role])
    for start, end, role in groups:
        if not (_metachar_or_edge(walker.source, start - 1)
                and _metachar_or_edge(walker.source, end)):
            # `case x in a\|b)` and `for f in x<CR>y`: one word to bash, two pieces in the
            # tree.
            walker.note_untrusted("construct word the parser split where bash does not")
        word = make_word(walker.span(start, end))
        if role == "test_regex":
            word = replace(word, literal=False)  # a regex matches more than its own text
        walker.layer.construct_words.append(ConstructWord(role=role, word=word))


# What bash reads as an operator in `[[ … ]]`, by its text (bash 5.3's `test_unop`,
# `test_binop` and `=~`). A word is one only where bash's grammar expects an operator:
# `-foo` and `-nt` are operands in `[[ -nt ]]` and `[[ -foo -nt bar ]]` (#74).
_TEST_UNARY = frozenset("-" + c for c in "abcdefghknoprstuvwxzGLNORS")
_TEST_BINARY = frozenset(("-nt", "-ot", "-ef", "-eq", "-ne", "-lt", "-le", "-gt", "-ge",
                          "==", "=", "!=", "=~"))
# The tokens bash ends a word at in `[[ … ]]`; any other leaf is (a piece of) a word.
_TEST_TOKENS = ("(", ")", "&&", "||", "<", ">")
# The anonymous leaves the grammar gives that bash reads as words (`!`, the operators, and
# the `-`, `+`, `~`, `--` and `++` of `[[ - -nt x ]]`, which the grammar takes for prefix
# operators).
_TEST_WORD_LEAVES = ("!", "==", "=", "!=", "=~", "-", "+", "~", "--", "++")


class _TestSyntax(Exception):
    """A `[[ … ]]` test bash rejects, as the walker reads its words."""


def _test_operands(
    walker: Walker, node: tree_sitter.Node
) -> list[tuple[tree_sitter.Node, str]]:
    """The operand nodes of a `[[ … ]]` test, each with its role. Operators are not
    words; a node the walker does not look through is one operand.

    The tree's nesting and its node types are not trusted for roles: the grammar labels
    `-foo` an operator in `[[ -foo -nt bar ]]`, where bash compares the files `-foo` and
    `bar` (#74). The leaves are read in source order and joined into bash's words, and
    each word is classed as bash's `[[` parser classes it, by its position: a unary
    operator only where a term starts, a binary one only right after a term's first
    word. A comparison binds tighter than `&&` and `||`, so its right side is the word
    right after `==`, `=`, `!=` or `=~`, wherever the grammar hangs it. A test bash
    rejects (`[[ -a -a -a ]]`, a line break inside a term) is untrusted."""
    leaves: list[tree_sitter.Node] = []  # operand nodes and operator tokens
    stack = list(node.children)  # iterative
    while stack:
        n = stack.pop()
        if n.type in _TEST_EXPRESSIONS or n.type == "postfix_expression":
            stack.extend(n.children)  # `== --` in `[[ -- == -- ]]` is a postfix one
        elif n.type == "comment":
            # `[[ a == # c` then a line break: bash finds no word after `==`. A comment
            # anywhere in a test is not proven, so the tree is untrusted.
            walker.note_untrusted("[[ ]] comparison side the walker cannot split")
        elif n.type not in ("[[", "]]"):
            leaves.append(n)
    leaves.sort(key=lambda n: n.start_byte)
    source = walker.source
    close = node.children[-1] if node.children else None
    if close is not None and close.type == "]]" and not _metachar_or_edge(
        source, close.end_byte
    ):
        # `[[ -1 ]]#x`: bash reads `]]#x` as one word, so the test does not end there,
        # where the grammar ends it and takes `#x` for a comment (#82).
        walker.note_untrusted("[[ ]] test with a ]] that does not end a word")
    # bash's tokens: ("token", [node]) for an operator token, ("word", pieces) for a word.
    tokens: list[tuple[str, list[tree_sitter.Node]]] = []
    breaks: list[bool] = []  # whether a line break is before each token (and the `]]`)
    previous = node.children[0].end_byte if node.children else node.start_byte
    for n in leaves + [None]:
        at = n.start_byte if n is not None else (
            node.children[-1].start_byte if node.children and node.children[-1].type == "]]"
            else node.end_byte
        )
        gap = source[previous:at]
        if not re.fullmatch(rb"(?:[ \t\n]|\\\n)*", gap):
            walker.note_untrusted("[[ ]] test the walker cannot split into words")
        if n is None:
            breaks.append(b"\n" in gap.replace(b"\\\n", b""))
            break
        is_token = not n.is_named and n.type in _TEST_TOKENS
        if not n.is_named and not is_token and n.type not in _TEST_WORD_LEAVES:
            # A token bash does not end a word at (the `|` the grammar reads in
            # `[[ x == a\|b ]]`): the grammar's reading is not bash's.
            walker.note_untrusted("[[ ]] test the walker cannot split into words")
        if (not gap and not is_token and tokens and tokens[-1][0] == "word"):
            tokens[-1][1].append(n)  # a piece of the word before (`"d"e`)
        else:
            if not is_token and source[n.start_byte : n.start_byte + 1] == b"#":
                # A `#` that starts a word starts a comment in bash (`[[ a == #x ]]`,
                # `=~ #c`), which the grammar may take for an operand (#82).
                walker.note_untrusted("[[ ]] comparison side the walker cannot split")
            tokens.append(("token" if is_token else "word", [n]))
            breaks.append(b"\n" in gap.replace(b"\\\n", b""))
        previous = n.end_byte

    def text(i: int) -> str | None:
        """Token ``i``'s text if it is a word, else None (an operator token or the end)."""
        if i >= len(tokens) or tokens[i][0] != "word":
            return None
        pieces = tokens[i][1]
        return walker.span(pieces[0].start_byte, pieces[-1].end_byte)

    roles: dict[int, str] = {}  # word index -> role
    operators: set[int] = set()  # word indexes bash reads as an operator or a `!`
    sides: list[tuple[int, tree_sitter.Node]] = []  # (operator end, first piece)

    def operand(i: int, role: str, after: str) -> None:
        """Token ``i`` must be a word on the same line as the operator before it."""
        if text(i) is None:
            if after in _PATTERN_OPERATORS + ("=~",):
                walker.note_untrusted("[[ ]] comparison with no word on its right")
            raise _TestSyntax
        if breaks[i] and after not in _PATTERN_OPERATORS + ("=~",):
            raise _TestSyntax  # left to `_test_words_split` for a comparison's right side
        roles[i] = role

    if any(text(i) == "]]" for i in range(len(tokens))):
        # bash ends the test at the first `]]` word, wherever it stands (`[[ ]] ]]` is an
        # empty test, an error); the grammar may read it as an operand (#82).
        walker.note_untrusted("[[ ]] test with a ]] that does not end a word")

    def kind(i: int) -> str | None:
        return tokens[i][1][0].type if i < len(tokens) and tokens[i][0] == "token" else None

    # bash's `cond_expr`, iteratively: a term, then `&&` or `||` and a term, and so on;
    # `(` opens a nested expression. A line break may come where a term starts and after
    # a term with an operator, nowhere else (bash 5.3).
    i, depth, expect_term = 0, 0, True
    try:
        while True:
            if expect_term:
                word = text(i)
                if kind(i) == "(":
                    depth, i = depth + 1, i + 1
                elif word == "!":
                    operators.add(i)
                    i += 1
                elif word in _TEST_UNARY:
                    operators.add(i)
                    operand(i + 1, "test_operand", word)
                    i, expect_term = i + 2, False
                elif word is not None:
                    roles[i] = "test_operand"
                    after = text(i + 1)
                    if after in _TEST_BINARY or kind(i + 1) in ("<", ">"):
                        if breaks[i + 1]:
                            raise _TestSyntax
                        operators.add(i + 1)
                        op = after or kind(i + 1) or ""
                        role = {"=~": "test_regex"}.get(op, "test_pattern"
                                                         if op in _PATTERN_OPERATORS
                                                         else "test_operand")
                        operand(i + 2, role, op)
                        if op in _ARITHMETIC_TESTS and not (
                            _word_pure(text(i) or "") and _word_pure(text(i + 2) or "")
                        ):
                            # bash evaluates both sides as arithmetic (`[[ -foo -eq +X ]]`
                            # reads the variables `foo` and `X`), wherever the grammar
                            # hangs the operator.
                            walker.note_untrusted(
                                "arithmetic on a value the walker cannot prove is a number")
                        if op in _PATTERN_OPERATORS + ("=~",):
                            sides.append((tokens[i + 1][1][-1].end_byte, tokens[i + 2][1][0]))
                        i, expect_term = i + 3, False
                    else:
                        # `[[ x ]]` is `[[ -n x ]]`: the term ends at `&&`, `||`, `)` or
                        # the end, on the same line.
                        if after is not None or breaks[i + 1]:
                            raise _TestSyntax
                        i, expect_term = i + 1, False
                else:
                    raise _TestSyntax
            elif i >= len(tokens):
                if depth:
                    raise _TestSyntax
                break
            elif kind(i) in ("&&", "||"):
                i, expect_term = i + 1, True
            elif kind(i) == ")" and depth:
                depth, i = depth - 1, i + 1
            else:
                raise _TestSyntax
    except _TestSyntax:
        # The words past the error keep no proven role: each is published as an operand.
        walker.note_untrusted("[[ ]] test bash does not parse as the walker reads it")
    found: list[tuple[tree_sitter.Node, str]] = []
    for index, (what, pieces) in enumerate(tokens):
        if what == "word" and index not in operators:
            role = roles.get(index, "test_operand")
            found.extend((piece, role) for piece in pieces)
    if not _test_words_split(walker, found, sides):
        walker.note_untrusted("[[ ]] comparison side the walker cannot split")
    return found


# Characters that end a `[[ … ]]` word when unquoted: a regex after `=~` runs to the next
# blank (`"b"|c` is one regex); any other word also ends at an operator (`b&&c` is `b`,
# `&&`, `c`). `;` and `&` end a regex too, to be safe, and so do `<` and `>` outside its
# parentheses (bash 5.3 rejects `[[ x =~ a<b ]]` and accepts `[[ x =~ (<a>) ]]`).
_TEST_WORD_ENDS = {"test_regex": " \t\n;&", None: " \t\n;&|<>()"}


def _test_words_split(
    walker: Walker,
    found: list[tuple[tree_sitter.Node, str]],
    sides: list[tuple[int, tree_sitter.Node]],
) -> bool:
    """Whether the operands of a `[[ … ]]` test are split as bash splits them. The
    walker does not split a word itself, so it proves that each comparison's right side
    stands between blanks (a newline or comment after the operator is an error in bash)
    and that no word-level node holds an unquoted character that ends a word there."""
    source = walker.source
    operator_ends = {first.id: end for end, first in sides}
    # Where the word each piece belongs to ends: pieces with no gap are one word (`"d"e`).
    # One pass from the back, so a long test stays linear (Rule 5, #82).
    word_ends = [0] * len(found)
    for i in range(len(found) - 1, -1, -1):
        n = found[i][0]
        adjacent = i + 1 < len(found) and found[i + 1][0].start_byte == n.end_byte
        word_ends[i] = word_ends[i + 1] if adjacent else n.end_byte
    for i, (n, role) in enumerate(found):
        end = word_ends[i]
        if n.id in operator_ends:
            operator_end = operator_ends[n.id]
            if not re.fullmatch(rb"[ \t]+", source[operator_end : n.start_byte]):
                return False
            if source[end : end + 1] not in (b" ", b"\t", b"\n"):
                return False
        stack = [n]
        while stack:
            piece = stack.pop()
            if piece.type == "concatenation":
                stack.extend(piece.children)
            elif piece.type in ("word", "extglob_pattern", "regex") and _unquoted_any(
                _lenient(piece.text),
                _TEST_WORD_ENDS.get(role, _TEST_WORD_ENDS[None]),
            ):
                return False
            elif piece.type == "regex" and not piece.named_children and any(
                s in piece.text for s in (b"`", b"$(", b"<(", b">(")
            ):
                # `[[ x =~ (`id`) ]]`: bash runs the substitution, which the grammar left
                # in an opaque regex leaf, so no invocation reports it.
                return False
            elif role == "test_regex" and piece.type in ("word", "regex") and _regex_unproven(
                _lenient(piece.text)
            ):
                return False
    return True


def _regex_unproven(text: str) -> bool:
    """Whether bash may read a regex word otherwise than as one word: it holds a ``<`` or
    ``>`` outside quotes, not escaped, not in a ``${…}`` and not inside parentheses (it
    ends the word there), or parentheses bash does not pair (a syntax error). bash pairs
    every unquoted, unescaped ``(`` and ``)``, also inside a bracket expression
    (`[[ x =~ [(] ]]` is an error)."""
    i, quote, depth, angle = 0, "", 0, False  # quote: "'", '"' or "ansi" (`$'…'`)
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if c == {"ansi": "'"}.get(quote, quote):
                quote = ""
        elif c == "$" and text[i + 1 : i + 2] == "$":
            i += 2  # `$$`, the shell's process ID: the next `{` or `'` is not a `$`'s
            continue
        elif c == "$" and text[i + 1 : i + 2] == "[":
            return True  # `$[…]` arithmetic, which bash reads to its `]`
        elif c == "$" and text[i + 1 : i + 2] == "'":
            quote, i = "ansi", i + 1
        elif c == "$" and text[i + 1 : i + 2] == "{" and not depth:
            # A parameter expansion is read whole (`${v:-<}`): skip to its closing brace.
            # Inside parentheses bash pairs the parentheses in it too (`(${v:-(})` is an
            # error), so there it is scanned like the rest.
            braces, i, inner = 1, i + 2, ""  # inner: the quote open in the expansion
            while i < len(text) and braces:
                if text[i] == "\\" and inner != "'":
                    i += 1
                elif inner:
                    if text[i] == {"ansi": "'"}.get(inner, inner):
                        inner = ""
                elif text[i] == "$" and text[i + 1 : i + 2] == "$":
                    i += 1  # `$$`, the PID: the `'` after it is an ordinary quote
                elif text[i] == "$" and text[i + 1 : i + 2] == "'":
                    inner, i = "ansi", i + 1  # `$'…'`: `\'` does not close it (#82)
                elif text[i] in "'\"":
                    inner = text[i]  # a quoted brace does not count (`${v:-"{"}`)
                elif text[i] == "$" and text[i + 1 : i + 2] == "{":
                    braces, i = braces + 1, i + 1  # only `${` nests (`${v:-[{]}` is one)
                elif text[i] == "}":
                    braces -= 1
                i += 1
            if braces:
                return True
            continue
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                return True
        elif c in "<>" and not depth:
            angle = True
        i += 1
    return angle or depth != 0


def _values(node: tree_sitter.Node, role: str) -> list[tuple[tree_sitter.Node, str]]:
    return [(child, role) for child in node.children_by_field_name("value")]


def _for(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    """`for`/`select`: the variable it assigns, the words of its list, then the loop as
    any compound command."""
    variable = node.child_by_field_name("variable")
    if variable is not None:
        if not _IDENTIFIER.fullmatch(variable.text):
            # bash refuses the loop (`for 1x in a`); the grammar takes any word characters.
            walker.note_untrusted("assignment to a name that is not a bash identifier")
        names = [walker.joined(variable)]
        if node.children and node.children[0].type == "select":
            names.append("REPLY")  # the line the user typed
        for name in names:
            walker.layer.assignments.append(Assignment(name=name, value=None, role="loop"))
    _publish(walker, _values(node, "for_word"))
    _children(walker, node, ctx, depth, bound)


def _expansion(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    """`${…}`: the variable it assigns if it is `${name=word}` or `${name:=word}`."""
    written = _expansion_target(walker.source, node)
    if written == INDIRECT:
        walker.note_untrusted("${!name:=word}, which assigns a variable the walker cannot name")
    elif written is not None:
        walker.layer.assignments.append(Assignment(name=written, value=None, role="default"))
    _children(walker, node, ctx, depth, bound)


INDIRECT = "!"  # an assignment through a name the walker cannot read (`${!x:=y}`)

_MAY_ASSIGN = re.compile(
    rb"\$\{(?:!(?:" + _NAME_BYTES + rb"|[0-9]+|[@*#?$!-])|" + _NAME_BYTES + rb")(?:\[|:?=)"
)


def _assigns_at(source: bytes, i: int) -> bool:
    return source[i : i + 1] == b"=" or source[i : i + 2] == b":="


def _expansion_target(source: bytes, node: tree_sitter.Node) -> str | None:
    """The variable an `expansion` node assigns, read from the tree: the name before a
    `=` or `:=` that follows the name or its subscript, ``INDIRECT`` after `${!`, else
    None. The subscript node ends the name, so a quoted `]` in a key is no end
    (`${a["]"]:=x}`). A node of another shape that may assign gives ``INDIRECT``."""
    kids = node.children
    k = 1  # after `${`
    indirect = len(kids) > k and kids[k].type == "!"
    k += indirect
    target = kids[k] if len(kids) > k else None
    name = None
    if target is not None and target.type in ("variable_name", "special_variable_name"):
        name = target  # `${_:=x}` sets `_`; `${!1:=x}` writes through `$1`'s value
    elif target is not None and target.type == "subscript":
        name = target.child_by_field_name("name")
        name = name if name is not None and name.type == "variable_name" else None
    if name is None:
        # Not a name the tree shows (`${#x}`, `${1}`, `${@}` assign nothing); one the text
        # still spells is not proven either way.
        return INDIRECT if _MAY_ASSIGN.match(source, _opening(source, node)) else None
    if not _assigns_at(source, target.end_byte):
        return None
    if indirect:
        return INDIRECT
    if not _IDENTIFIER.fullmatch(name.text):
        # `${1:=x}` and `${@:=x}`: bash refuses ("cannot assign in this way"); `${1a=x}`
        # is a bad substitution. Neither writes (#100).
        return None
    return _exact(name.text)


def _case(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    _publish(walker, _values(node, "case_word"))
    _children(walker, node, ctx, depth, bound)


def _case_item(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    _publish(walker, _values(node, "case_pattern"))
    _children(walker, node, ctx, depth, bound)


def _array(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    _publish(walker, [(child, "array_element") for child in node.named_children])
    _children(walker, node, ctx, depth, bound)


def _heredoc_text(walker: Walker, body: tree_sitter.Node) -> str:
    """A here-doc body as bash reads it: from the line after the operator's to the
    delimiter line. The grammar's body node starts at its first non-blank character, so
    the start is taken from the source (Rule 1 checks that only blank space is between)."""
    start = _heredoc_start(body.parent, walker.source) if body.parent is not None else None
    if start is None or start > body.start_byte:
        start = body.start_byte
    return walker.span(start, body.end_byte)


def _pipeline(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    stages, later = [], False
    for child in node.children:
        if not child.is_named:
            if child.type in ("|", "|&"):
                later = True
            continue
        stages.append((child, later))
    # The stdin the whole pipeline was given. After a here-doc's line (`a <<E | b && c`) the
    # node holds only the later stages, whose own stdin is the pipe.
    given = ctx.stdin if ctx.after_pipeline is None else ctx.after_pipeline
    ctx = replace(ctx, after_pipeline=None)
    # A trailing redirect on a pipeline belongs to its last stage, as in bash.
    last = max((i for i, (c, _) in enumerate(stages) if c.type != "comment"), default=-1)
    # Each stage runs in a subshell. Not all of a list the grammar puts here does
    # (`a | b | c && exec <x`, `a | b <<E && exec <x` change the shell itself), so with one
    # no stage is isolated.
    commands = [c for c, _ in stages if c.type != "comment"]
    own_shells = (
        len(commands) > 1
        and all(map(_is_one_stage, commands))
        and not any(map(_holds_what_follows, (*commands, *bound)))
    )
    for i, (child, is_later) in enumerate(stages):
        stage_ctx = replace(ctx, stdin=PIPE) if is_later else ctx
        if not _is_one_stage(child):
            stage_ctx = replace(stage_ctx, after_pipeline=given)
        if own_shells:
            parent = None if is_later else ctx.shell
            stage_ctx = replace(stage_ctx, shell=walker.new_shell(parent))
        walker.visit(child, stage_ctx, depth + 1, bound if i == last else ())
    if bound and last < 0:
        _apply_compound(walker, bound, ctx, depth)


def _holds_what_follows(node: tree_sitter.Node) -> bool:
    """Whether the grammar hung commands that follow a pipeline's stage under a here-doc of
    it (`b <<E && c`). ``node`` is the stage or one of its redirects."""
    stack = [node]
    while stack:
        node = stack.pop()
        if node.type == "heredoc_redirect" and any(
            node.field_name_for_child(i) == "right" or child.type == "pipeline"
            for i, child in enumerate(node.children)
        ):
            return True
        if node.type in ("redirected_statement", "negated_command", "command", *REDIRECT_KINDS):
            stack.extend(node.named_children)
    return False


def _is_one_stage(node: tree_sitter.Node | None) -> bool:
    """Whether a pipeline's stage is one command, not a list or a pipeline."""
    while node is not None and node.type in ("redirected_statement", "negated_command"):
        if node.type == "negated_command":
            node = next(iter(node.named_children), None)
        else:
            node = node.child_by_field_name("body")
    return node is not None and node.type not in ("list", "pipeline")


def _list(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    """`a && b`, `a || b`: tree-sitter attaches a trailing redirect to the whole list
    (`x || bash 0<f`), but bash attaches it to the last command only, as in a pipeline.

    It also ends a pipeline of three or more stages in a list (`a | b | c && d` is
    `a | (b | c && d)` to it, and `a <<E | b && c` alike). bash runs `d` after the pipeline,
    with the stdin the pipeline was given, so only the list's first command reads the
    pipe."""
    parts = [c for c in node.named_children if c.type != "comment"]
    first = replace(ctx, after_pipeline=None)
    if parts and not _is_one_stage(parts[0]):
        first = ctx
    rest = replace(
        ctx,
        stdin=ctx.stdin if ctx.after_pipeline is None else ctx.after_pipeline,
        after_pipeline=None,
    )
    for child in node.named_children:
        inner = first if parts and child == parts[0] else rest
        last = bool(parts) and child == parts[-1]
        walker.visit(child, _async(walker, child, inner), depth + 1, bound if last else ())


def _negated(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    inner = node.named_children
    if bound and len(inner) == 1:
        walker.visit(inner[0], ctx, depth + 1, bound)
        return
    _children(walker, node, ctx, depth, bound)


def _redirected(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    body = node.child_by_field_name("body")
    mine = tuple(c for c in node.named_children if body is None or c.id != body.id)
    redirects = tuple(c for c in mine if c.type in REDIRECT_KINDS)
    others = tuple(c for c in mine if c.type not in REDIRECT_KINDS)
    for other in others:
        walker.visit(other, ctx, depth + 1)
    if body is None:
        _apply_compound(walker, redirects + bound, ctx, depth)
        return
    walker.visit(body, ctx, depth + 1, redirects + bound)


def _simple(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    kind = {"command": "command", "declaration_command": "declaration"}.get(
        node.type, "unset"
    )
    word_nodes: list = []  # name and argument children, named or not
    prefix: list = []
    redirect_nodes: list = list(bound)
    others: list = []
    unread: list = []  # walked, but not words (a zero-width MISSING command name)
    keyword = None
    seen_name = False
    has_name = False
    # Every record this command adds to the walk's list, its own and its substitutions',
    # sits from here on.
    own_from = len(walker.layer.assignments)
    for i, child in enumerate(node.children):
        fname = node.field_name_for_child(i)
        if not child.is_named:
            if fname == "argument":
                word_nodes.append(child)
            elif keyword is None and kind != "command" and not seen_name:
                keyword = child
                seen_name = True
            continue
        if child.type in REDIRECT_KINDS:
            redirect_nodes.append(child)
        elif fname == "name" and child.end_byte == child.start_byte:
            # `PATH=x >/dev/null` parses with a MISSING command name: bash runs no
            # command there, so this is no name.
            unread.append(child)
            seen_name = True
        elif fname == "name":
            word_nodes.append(child)
            seen_name = True
            has_name = True
        elif child.type == "variable_assignment" and kind == "command" and not seen_name:
            prefix.append(child)
        elif fname == "argument" or kind != "command":
            word_nodes.append(child)
        else:
            others.append(child)
    redirect_nodes.sort(key=lambda n: n.start_byte)

    # The grammar ends some prefix values and here-string words early and makes the rest
    # the command name or arguments (`A=(x)y B=1 printf ok`: `y` is the name;
    # `cat <<<a<(echo b)`), where bash reads one word. Each piece joins the owner it
    # touches; it is walked, but is no word. (Line continuations are removed before
    # parsing, #118, so only pieces that touch join.)
    tails: dict[int, list] = {}
    # Assignment words the grammar took for arguments, as (start, end) of the shell word.
    late_prefix: list[tuple[int, int]] = []
    pieces_after = sorted(word_nodes + prefix, key=lambda n: n.start_byte)
    starts = [n.start_byte for n in pieces_after]
    owners = prefix + [r for r in redirect_nodes if r.type == "herestring_redirect"]
    taken: set[int] = set()
    for owner in sorted(owners, key=lambda n: n.start_byte):
        if owner.id in taken:
            continue
        end, k = owner.end_byte, bisect.bisect_left(starts, owner.end_byte)
        chain = []
        while k < len(pieces_after) and _touch(end, pieces_after[k].start_byte):
            chain.append(pieces_after[k])
            end = pieces_after[k].end_byte
            k += 1
        if chain:
            tails[owner.id] = chain
            taken.update(n.id for n in chain)
    named_taken = False
    if taken:
        name_node = node.child_by_field_name("name")
        named_taken = name_node is not None and name_node.id in taken
        word_nodes = [n for n in word_nodes if n.id not in taken]
        prefix = [n for n in prefix if n.id not in taken]
        unread.extend(n for owner in tails.values() for n in owner if n.is_named)
        if named_taken:
            # The tree's command name is not the command bash runs. The words below are
            # recovered as well as they can be, but every check that reads the command
            # from the tree looks at the wrong word, so nothing here is proven (#114, #159).
            walker.note_untrusted("command name the parser took from the word before it")
            # Assignment words before the next word are prefixes too (`A=x\<nl>y B=1 ls`);
            # the first other word is the command. A shell word may be several nodes
            # (`B=z\<nl>p`), so the touching nodes are grouped first, and a group is taken
            # only once its whole text is an assignment bash reads (#113).
            ordered = sorted(word_nodes, key=lambda n: n.start_byte)
            k = 0
            while k < len(ordered) and ordered[k].is_named:
                j = k + 1
                while j < len(ordered) and _touch(ordered[j - 1].end_byte, ordered[j].start_byte):
                    j += 1
                if not _is_late_prefix(walker, ordered[k].start_byte, ordered[j - 1].end_byte):
                    break
                late_prefix.append((ordered[k].start_byte, ordered[j - 1].end_byte))
                unread.extend(ordered[k:j])
                k = j
            word_nodes = ordered[k:]
            has_name = bool(word_nodes)
        for r in redirect_nodes:
            if r.id in tails:
                walker.herestring_ends[r.id] = tails[r.id][-1].end_byte

    # Descriptors the tree left as a separate word (`cat 0>&-`). Only a token that is a
    # descriptor by the same test `_descriptor` uses is taken out of the words; any other
    # word written against a redirect (`rm -rf />/dev/null`) stays an argument.
    fd_tokens = set()
    redirect_starts = {r.start_byte for r in redirect_nodes}
    for w in word_nodes:
        if w.end_byte in redirect_starts:
            walker.note_descriptor_word(w.start_byte, w.end_byte)
    for r in redirect_nodes:
        if r.child_by_field_name("descriptor") is not None:
            continue
        if _operator(r) not in NO_DESCRIPTOR_OPERATORS:
            token = walker.adjacent_token(r.start_byte)
            if token is not None and _is_descriptor_token(token[1]):
                fd_tokens.add((token[0], r.start_byte))
    fd_words = [w for w in word_nodes if (w.start_byte, w.end_byte) in fd_tokens]
    word_nodes = [w for w in word_nodes if (w.start_byte, w.end_byte) not in fd_tokens]
    if any(w.type == "command_name" for w in fd_words) and word_nodes:
        # `0<<<w B=2 ls`: the grammar takes the descriptor for the command name, so an
        # assignment after it is filed as an argument, and the walk would report it as the
        # command bash runs (#160). The words are not re-sorted; the tree is not bash's.
        first = min(word_nodes, key=lambda n: n.start_byte)
        if _MAY_BE_ASSIGNMENT.match(_node_text(first)):
            walker.note_untrusted("assignment after a descriptor the parser took for the command")

    # With no command word (`PATH=x >/dev/null`) the assignment is not a one-command
    # prefix: bash keeps it in the shell, so it is standalone.
    prefix_role = "prefix" if has_name or kind != "command" else "standalone"
    assignments = []
    # Where each prefix record sits in the walk's one list (`_assignment` appends it
    # before walking its value), so it can be swapped in place below.
    prefix_at: list[int] = []
    for child in prefix:
        prefix_at.append(len(walker.layer.assignments))
        value_from = len(walker.layer.words)
        record = walker.visit(child, replace(ctx, role=prefix_role), depth + 1)
        equals = [c for c in child.children if not c.is_named and c.type in ("=", "+=")]
        if child.id in tails and isinstance(record, Assignment) and equals:
            # The value runs on into the pieces after it (`A=x\<newline>y ls` sets A=xy).
            value = make_word(walker.span(equals[0].end_byte, tails[child.id][-1].end_byte))
            published = walker.layer.words
            if value_from < len(published) and published[value_from] is record.value:
                published[value_from] = value  # `_assignment` published the value first
            joined = replace(record, value=value)
            walker.layer.assignments[prefix_at[-1]] = joined
            record = joined
        assignments.append(record)
    for start, end in late_prefix:
        late, _ = _declared(walker.span(start, end))
        if late is not None:
            late = replace(late, role=prefix_role)
            prefix_at.append(len(walker.layer.assignments))
            walker.layer.assignments.append(late)
            assignments.append(late)
    role = "declaration" if kind == "declaration" else None
    records_of: dict[int, Assignment] = {}  # a word node's own record, by the node's id
    # The part of the walk's list each word node added: its own record first, then those
    # of the commands nested in its value.
    slice_of: dict[int, tuple[int, int]] = {}
    value_at: dict[int, int] = {}  # where a word node's value word sits in the walk's words
    words_from = len(walker.layer.assignments)
    published_from = len(walker.layer.words)  # this command's part of the walk's words
    for child in word_nodes:
        if child.is_named:
            before = len(walker.layer.assignments)
            value_at[child.id] = len(walker.layer.words)
            result = walker.visit(child, replace(ctx, role=role), depth + 1)
            slice_of[child.id] = (before, len(walker.layer.assignments))
            if isinstance(result, Assignment):
                assignments.append(result)
                records_of[child.id] = result
    if kind == "declaration":
        # An operand that is not one `variable_assignment` node is still read by bash
        # as `name=value` after quote removal (`export 'SUDO_PROMPT=x'`). Pieces with no
        # space between them are one bash word (`export S'UDO_PROMPT'=x`).
        operands: list[list] = []
        for child in sorted(word_nodes, key=lambda n: n.start_byte):
            if operands and _touch(operands[-1][-1].end_byte, child.start_byte):
                operands[-1].append(child)
            else:
                operands.append([child])
        # A `variable_assignment` that is only part of the operand
        # (`export FOO=x\<newline>y`, #55) recorded a value bash does not assign: the
        # operand's one record takes the place of its pieces' own, at its first piece and
        # before the records nested in them, as a node's own record is. Rebuilt in one
        # pass over this command's part of the walk's list (Rule 5, #76): a later write
        # to the same name stays later (`export FOO\<newline>=x FOO=z` leaves z).
        layer = walker.layer.assignments
        rebuilt: list[Assignment] = []
        mine: list[Assignment] = []
        # A piece's own record published its value first among the walk's words
        # (`_assignment`); that fragment's value gives way to the operand's.
        published = walker.layer.words
        stale: dict[int, Word | None] = {}
        for pieces in operands:
            if keyword is not None and pieces[0].start_byte == keyword.end_byte:
                # Joined to the keyword (`export""`): part of the command word, no operand.
                for piece in pieces:
                    if piece.id in slice_of:
                        lo, hi = slice_of[piece.id]
                        rebuilt.extend(layer[lo:hi])  # what its substitutions write
                continue
            whole = len(pieces) == 1 and pieces[0].type == "variable_assignment"
            nested: list[Assignment] = []
            for piece in pieces:
                if piece.id in slice_of:
                    lo, hi = slice_of[piece.id]
                    nested.extend(a for a in layer[lo:hi] if a is not records_of.get(piece.id))
            record = records_of.get(pieces[0].id) if whole else _rejoined_operand(
                walker, pieces, records_of.get(pieces[0].id)
            )
            if record is not None:
                rebuilt.append(record)
                mine.append(record)
            rebuilt.extend(nested)
            if not whole:
                for k, piece in enumerate(pieces):
                    own = records_of.get(piece.id)
                    at = value_at.get(piece.id)
                    if own is None or own.value is None or at is None:
                        continue
                    if at < len(published) and published[at] is own.value:
                        new = record.value if k == 0 and record is not None else None
                        stale[at] = new
        layer[words_from:] = rebuilt
        assignments[:] = mine
        if stale:
            # Only this command's part, so a line of many stays linear (Rule 5, #76).
            published[published_from:] = [
                stale[k] if k in stale else w
                for k, w in enumerate(published[published_from:], published_from)
                if k not in stale or stale[k] is not None
            ]
    for child in others + unread + [w for w in fd_words if w.is_named]:
        walker.visit(child, ctx, depth + 1)
    # bash performs redirects left to right and expands each just before, so a
    # substitution in one reads the stdin the earlier ones set (`: </x >"$(bash)"` runs
    # /x).
    records: list[Redirect] = []
    redirect_stdin = ctx.stdin
    for child in redirect_nodes:
        before = walker.substitutions
        redirect_ctx = replace(ctx, stdin=redirect_stdin, command_stdin=ctx.stdin)
        visited = walker.visit(child, redirect_ctx, depth + 1)
        redirect_stdin = _consumed(redirect_stdin, walker.substitutions != before)
        for record in visited:
            records.append(record)
            redirect_stdin = _stdin_after(record, redirect_stdin)
    # Words the grammar put after a redirect target are the command's (`cat <a b`).
    recovered: list[tuple[int, int]] = []
    for record in records:
        recovered.extend(walker.operands.pop(id(record), ()))
    if named_taken and not has_name:
        # They are all the command has (`A=(x)y >/dev/null B=1 printf ok`): assignments
        # first, then the command word (#114).
        recovered.sort()
        while recovered and _is_late_prefix(walker, *recovered[0]):
            late, _ = _declared(walker.span(*recovered.pop(0)))
            if late is not None:
                late = replace(late, role=prefix_role)
                prefix_at.append(len(walker.layer.assignments))
                walker.layer.assignments.append(late)
                assignments.append(late)
        if recovered:
            has_name = True
            for i, at in enumerate(prefix_at):
                assignments[i] = replace(assignments[i], role="prefix")
                walker.layer.assignments[at] = assignments[i]
    if kind == "declaration":
        # They are declaration operands like any other (`declare >/dev/null 'x=1'`).
        for start, end in recovered:
            _declaration_operand(walker, walker.span(start, end), assignments)

    # Words: tree-sitter splits some bash words in two (`$"x"`); join pieces with no
    # space between them, as bash does.
    words: list[Word] = []
    groups: list[list[int]] = []
    if keyword is not None:
        # A continuation can run the keyword on into the next word (`export\<newline>foo`
        # runs `exportfoo`, #55).
        groups.append([keyword.start_byte, keyword.end_byte])
    for child in sorted(word_nodes + others, key=lambda n: n.start_byte):
        if groups and _touch(groups[-1][1], child.start_byte):
            groups[-1][1] = child.end_byte
        else:
            groups.append([child.start_byte, child.end_byte])
    # With the keyword run on into another word the command is no declaration, unless what
    # follows adds nothing (`export""`) or may expand to nothing (`export$x`, #115).
    not_declaring = False
    if keyword is not None and groups[0][1] != keyword.end_byte:
        joined_word = make_word(walker.span(*groups[0]))
        not_declaring = (
            _reads_as_written(joined_word) and joined_word.text != _node_text(keyword)
        )
    groups.extend([start, end] for start, end in recovered)
    groups.sort()
    for start, end in groups:
        words.append(make_word(walker.span(start, end)))
    if kind == "command" and not has_name:
        words.insert(0, Word(text="", literal=False, source=""))
    if kind == "command" and prefix and has_name and not any(map(_reads_as_written, words)):
        # Words that are all non-literal may expand to nothing (`PATH=x $(true)`, `"$@"`,
        # a glob under nullglob): bash then runs no command and keeps the assignment in
        # the shell. A literal word always gives a command name, so only then is a
        # one-command prefix proven; otherwise report the worst case, standalone. The
        # command a non-literal word may run is unknown anyway, so it may get any
        # environment.
        # Only this command's prefix records are replaced, in both lists, so a line of
        # many such commands stays linear (Rule 5, #76). The indices still hold: the only
        # removal (`declare -p` below) drops records a nested command appended after them,
        # from its own part of the list.
        layer = walker.layer.assignments
        for i, at in enumerate(prefix_at):
            record = assignments[i]
            if record is None:
                continue
            if layer[at] is not record:
                raise ParseRefused("an assignment record moved in the walk's list")
            assignments[i] = layer[at] = replace(record, role="standalone")
    walker.layer.words.extend(words)
    # `command export 'PATH=x'`, `"export" 'PATH=x'` and `builtin unset …` are the
    # builtins themselves, which the grammar parses as an ordinary command: look through
    # the prefixes and the quoting.
    head = _builtin_head(words, _time_reserved(node)) if kind == "command" else None
    if kind == "command" and _assigns_after_time(words, _time_reserved(node)):
        walker.note_untrusted("assignment after time, which the walker does not record")
    if kind == "command" and _skip_prefixes(words, _time_reserved(node)) == UNREADABLE:
        walker.note_untrusted("command or builtin prefix with an option the walker cannot read")
    declarer = 0 if kind == "declaration" and not not_declaring else head
    display_only = declarer is not None and _displays_only(words, declarer)
    if not_declaring:
        # `export\<newline>foo A=1` runs `exportfoo`: the operands assign nothing.
        dropped = {id(a) for a in assignments if a.role == "declaration"}
        assignments[:] = [a for a in assignments if a.role != "declaration"]
        layer = walker.layer.assignments
        layer[own_from:] = [a for a in layer[own_from:] if id(a) not in dropped]
    if head is not None and words[head].text in DECLARATION_BUILTINS and not display_only:
        for word in words[head + 1 :]:
            _declaration_operand(walker, word.source, assignments)
    if display_only and kind == "declaration":
        # `declare -p NAME=x` only displays; it assigns nothing.
        # Only this command's part of the walk's list is read, so a line of many stays
        # linear (Rule 5, #76). Each enclosing `declare -p` reads a nested one's records
        # again: at most the depth limit times.
        dropped = {id(a) for a in assignments if a.role == "declaration"}
        assignments[:] = [a for a in assignments if a.role != "declaration"]
        layer = walker.layer.assignments
        layer[own_from:] = [a for a in layer[own_from:] if id(a) not in dropped]
    if declarer is not None and words[declarer].text in NAMEREF_BUILTINS:
        for word in words[declarer + 1 :]:
            option = word.text.startswith("-")
            if option and (not word.literal or "n" in word.text[1:]):
                # A nameref can alias any variable, also one bash runs as code
                # (`declare -n r=PS4; r='$(id)'; set -x; :`).
                walker.note_untrusted("nameref, which may alias a variable bash runs as code")
    hash_at = 0 if words and words[0].literal and words[0].text == "hash" else head
    if hash_at is not None and words[hash_at].text == "hash":
        for word in words[hash_at + 1 :]:
            if not word.literal or (word.text.startswith("-") and "p" in word.text):
                # `hash -p /x ls` makes a later `ls` run /x: command words stop meaning
                # what they say.
                walker.note_untrusted("hash -p, which changes what a command name runs")
                break
    alias_at = 0 if words and words[0].literal and words[0].text == "alias" else head
    if alias_at is not None and words[alias_at].text == "alias":
        if any(not w.literal or "=" in w.text for w in words[alias_at + 1 :]):
            # An alias changes how bash reads the lines after it, which this tree does
            # not show (`alias x='exec <payload'` then `x`).
            walker.note_untrusted("alias definition, which changes how later lines are read")
    if kind == "unset" or (head is not None and words[head].text == "unset"):
        # bash evaluates an array subscript in an unset operand after quote removal, so a
        # quoted operand runs what the tree never parsed (`unset 'a[$(id)0]'`).
        for word in words[(head or 0) + 1 :]:
            match = _SUBSCRIPTED.fullmatch(word.text)
            if match and not _NUMBER_SUBSCRIPT.fullmatch(match.group(1)):
                walker.note_untrusted("unset operand with a subscript bash evaluates")

    stdin = redirect_stdin
    walker.add_invocation(
        node,
        Invocation(
            kind=kind,
            words=tuple(words),
            assignments=tuple(a for a in assignments if a is not None),
            redirects=tuple(records),
            stdin=stdin,
            in_function=ctx.in_function,
            time_reserved=_time_reserved(node),
        ),
        ctx,
    )


_DECLARED = re.compile(r"(" + _NAME + r")(\[[^\]]*\])?\+?=(.*)", re.S)
_NUMBER_SUBSCRIPT = re.compile(r"\[[0-9]+\]")
_SUBSCRIPTED = re.compile(_NAME + r"(\[.*\])", re.S)


def _declared(source: str) -> tuple[Assignment | None, bool]:
    """A declaration operand that is not a ``variable_assignment`` node, as bash reads it
    after quote removal: ``export 'SUDO_PROMPT=x'`` assigns ``SUDO_PROMPT``. An operand
    whose name the walker cannot read (``export "$x"``) gives the name ``""``; a literal
    option or plain name (``-x``, ``A``) gives ``None``.

    The flag is True when the operand has a subscript other than a plain number. bash
    evaluates an indexed array's subscript after quote removal, so a quoted operand runs
    what the tree never parsed (``declare -a 'x[$(id)]=1'`` runs ``id``)."""
    word = make_word(source)
    match = _DECLARED.match(word.text)
    if match is not None:
        value = Word(text=match.group(3), literal=word.literal, source=source)
        subscript = match.group(2)
        unsafe = subscript is not None and not _NUMBER_SUBSCRIPT.fullmatch(subscript)
        return Assignment(name=match.group(1), value=value, role="declaration"), unsafe
    if _reads_as_written(word):  # `-\<newline>x` is the option `-x` (#55)
        return None, False
    return Assignment(name="", value=None, role="declaration"), False


def _displays_only(words: list[Word], declarer: int) -> bool:
    """``declare``/``typeset``/``local`` with ``-p``, ``-f`` or ``-F`` display and assign
    nothing. An option the walker cannot read may assign, so it does not count."""
    if words[declarer].text not in NAMEREF_BUILTINS:
        return False
    for word in words[declarer + 1 :]:
        if not _reads_as_written(word):  # `-p\<newline>x` is `-px` (#55)
            return False
        if word.text == "--" or not word.text.startswith(("-", "+")):
            return False  # options end here (`declare PATH=/x -p` assigns)
        # `-p`, `-f`, `-F` and `+p` display; `+f`/`+F` only turn an attribute off and
        # still assign.
        letters = "pfF" if word.text[0] == "-" else "p"
        if any(c in word.text[1:] for c in letters):
            return True
    return False


def _rejoined_operand(walker: Walker, pieces: list, first: Assignment | None):
    """The record of a declaration operand the grammar left in pieces (#55), or None."""
    equals = [
        c for c in pieces[0].children if not c.is_named and c.type in ("=", "+=")
    ] if pieces[0].type == "variable_assignment" else []
    if first is None or not equals:
        operand, unsafe = _declared(walker.span(pieces[0].start_byte, pieces[-1].end_byte))
        if unsafe:
            walker.note_untrusted("declaration operand with a subscript bash evaluates")
        return operand
    # The parsed name stands (`A["x[y]"]`, which `_DECLARED` cannot read); the value
    # runs on to the end of the operand (`=a\<newline>b`).
    value = make_word(walker.span(equals[0].end_byte, pieces[-1].end_byte))
    name_node = pieces[0].child_by_field_name("name")
    index = (
        name_node.child_by_field_name("index")
        if name_node is not None and name_node.type == "subscript"
        else None
    )
    if index is not None and not _NUMBER_SUBSCRIPT.fullmatch("[" + walker.text(index) + "]"):
        # As for any operand read from its text: bash evaluates the subscript of what it
        # reads as one word (`declare A[1+2]=(x)y`).
        walker.note_untrusted("declaration operand with a subscript bash evaluates")
    return Assignment(name=first.name, value=value, role=first.role)


def _declaration_operand(walker: Walker, source: str, assignments: list) -> None:
    operand, unsafe = _declared(source)
    if unsafe:
        walker.note_untrusted("declaration operand with a subscript bash evaluates")
    if operand is not None:
        assignments.append(operand)
        walker.layer.assignments.append(operand)


def _assignment(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()):
    name_node = node.child_by_field_name("name")
    value_node = node.child_by_field_name("value")
    if name_node is not None and name_node.type == "subscript":
        inner = name_node.child_by_field_name("name")
        name_node = inner if inner is not None else name_node
    name = walker.joined(name_node if name_node is not None else node)
    value = make_word(walker.text(value_node)) if value_node is not None else None
    record = Assignment(name=name, value=value, role=ctx.role or "standalone")
    walker.layer.assignments.append(record)
    if value is not None:
        walker.layer.words.append(value)
    _children(walker, node, replace(ctx, role=None), depth, bound)
    return record


def _function(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    name = node.child_by_field_name("name")
    body = node.child_by_field_name("body")
    start = name.start_byte if name is not None else node.start_byte
    end = body.start_byte if body is not None else node.end_byte
    shown = re.sub(r"\s*\(\s*\)\s*$", "", walker.span(start, end).strip())
    walker.layer.functions.append(shown)
    shell = walker.new_shell(None, in_function=True)
    inner = replace(ctx, stdin=UNKNOWN, in_function=True, role=None, shell=shell)
    redirects = [c for c in node.named_children if c.type in REDIRECT_KINDS]
    for child in node.named_children:
        if child.type in REDIRECT_KINDS:
            continue
        walker.visit(child, inner, depth + 1)
    # bash performs a function's redirects each time the function is called, so what
    # they run is inside the function too (`f() { :; } <"$(cat)"; x | f` gives `cat` the
    # pipe).
    for child in list(bound) + redirects:
        walker.visit(child, inner, depth + 1)


def _command_substitution(walker: Walker, node, ctx, depth, bound=()) -> None:
    walker.substitutions += 1
    shell = walker.new_shell(ctx.shell)
    inner = replace(ctx, role=None, stdin=_unshared(ctx.stdin), shell=shell)
    _children(walker, node, inner, depth, bound)


def _unshared(stdin: Stdin) -> Stdin:
    """The stdin for commands that share a feed: a literal one is not proven for any of
    them, since one may consume part of it before another reads."""
    return UNKNOWN if stdin.kind == "literal" else stdin


def _process_substitution(walker: Walker, node, ctx, depth, bound=()) -> None:
    walker.layer.process_substitutions += 1
    opener = node.children[0].type if node.child_count else ""
    if opener != ">(":
        walker.substitutions += 1  # `>(…)` reads a pipe, not the shell's stdin
    piped = opener == ">("
    inner = replace(
        ctx,
        role=None,
        stdin=PIPE if piped else _unshared(ctx.stdin),
        shell=walker.new_shell(None if piped else ctx.shell),
    )
    _children(walker, node, inner, depth, bound)


def _target_taken_as_descriptor(walker: Walker, start: int) -> None:
    """A descriptor that is also the target of the redirect before it is that target:
    in `>&2>f` and `>& 2>f` bash reads `>&2` then `>f`, so the last one is stdout's,
    where the grammar reads `2` as this redirect's descriptor (#82). The two are the same
    token, so they start at the same byte; a descriptor inside a substitution in a
    target (`>"$(echo 2>x)"`) does not."""
    if start in walker.target_starts:
        walker.note_untrusted("redirect descriptor that is the target of the one before")


def _descriptor(walker: Walker, node) -> str | None:
    child = node.child_by_field_name("descriptor")
    if child is not None:
        # The number bash reads, from the parsed text: `1\<newline>2>x` is descriptor 12.
        text = _node_text(child)
        _target_taken_as_descriptor(walker, child.start_byte)
        if not _is_descriptor_token(text):
            # `echo y 2147483648>&2`: bash reads a number past INT_MAX as a word, which the
            # grammar takes for a descriptor (#82).
            walker.note_untrusted("redirect descriptor bash reads as a word")
        return text
    if _operator(node) in NO_DESCRIPTOR_OPERATORS:
        return None
    token = walker.adjacent_token(node.start_byte)
    if token is None or not _is_descriptor_token(token[1]):
        return None
    if token[0] > 0 and _escaped(walker.source, token[0] - 1):
        # `\;0>&-`, `a\ 2>x`: an escaped metacharacter is no word boundary, so bash reads
        # the digits as the end of a word and the redirect on its default descriptor. The
        # grammar splits the word there, so the tree is untrusted (#84).
        walker.note_untrusted("redirect descriptor after an escaped metacharacter")
        return None
    _target_taken_as_descriptor(walker, token[0])
    return token[1]


def _display_start(node, descriptor: str | None, operator_start: int) -> int:
    """Where a redirect's display starts: at its descriptor, its node or the token just
    before the redirect (`_descriptor`), else at its operator. The display is one span from
    there, so a continuation between descriptor and operator shows as written (#130)."""
    if descriptor is None:
        return operator_start
    child = node.child_by_field_name("descriptor")
    if child is not None:
        return child.start_byte
    return node.start_byte - len(descriptor.encode("utf-8", "surrogatepass"))


def _operator(node) -> str:
    for child in node.children:
        if not child.is_named and child.type in REDIRECT_OPERATORS:
            return child.type
    return ""


def _skipped_word_before(source: bytes, at: int, floor: int = 0) -> bool:
    """Whether the blanks before `at` hide a character the grammar skips as space but
    bash reads as a word (`3>&1 <CR> 0<x`, a vertical tab or form feed too; #84). The
    scan stops at ``floor``, the end of the word before, which the grammar did parse
    (`a\\  0<x` ends that word with an escaped space)."""
    i = at - 1
    while i >= floor and source[i : i + 1] in (b" ", b"\t"):
        if _escaped(source, i):  # `\ ` is a word to bash
            return True
        i -= 1
    return i >= floor and source[i : i + 1] in (b"\r", b"\v", b"\f")


def _redirect_operands(walker: Walker, spans, floor: int) -> list[tuple[int, int]]:
    """The command words among ``spans``, the words the grammar hangs under a redirect
    after its target or here-doc delimiter. A word written right before a redirect
    operator is that redirect's descriptor, not a word (`y 0</dev/null`, #82). A word
    bash does not end where the grammar does (`y<CR>z`) makes the tree untrusted."""
    source, words = walker.source, []
    for a, b in spans:
        if not _metachar_or_edge(source, a - 1):
            # `</x<CR>0>y`: bash reads `/x<CR>0` as one word, the grammar two.
            walker.note_untrusted("redirect operand the parser split where bash does not")
        if source[b : b + 1] in (b"<", b">") and _is_descriptor_token(
            _exact(source[a:b])
        ):
            if _skipped_word_before(source, a, floor):
                walker.note_untrusted("redirect operand the parser split where bash does not")
            walker.note_descriptor_word(a, b)
            floor = b
            continue
        if not _metachar_or_edge(source, b):
            walker.note_untrusted("redirect operand the parser split where bash does not")
        words.append((a, b))
        floor = b
    return words


def _file_redirect(walker: Walker, node, ctx, depth, bound=()) -> list[Redirect]:
    descriptor = _descriptor(walker, node)
    operator = _operator(node)
    targets = node.children_by_field_name("destination")
    missing = any(t.is_missing or t.has_error for t in targets)
    # Destinations with no space between them are one bash word; the first such word is
    # the target and every later one is a word of the command (`cat <a b` reads `a` and
    # passes `b`). A close (`>&-`) has none.
    spans: list[list[int]] = []
    for t in targets:
        if spans and _touch(spans[-1][1], t.start_byte):
            spans[-1][1] = t.end_byte
        else:
            spans.append([t.start_byte, t.end_byte])
    if operator in (">&-", "<&-"):
        # A close has no target, but the grammar hangs the next word under it, which bash
        # passes to the command (`0>&- y`) or reads as an assignment (`FOO=x 0>&- BAR=x`).
        # The walker does not place it: the tree is untrusted (#84).
        source = walker.source
        if any(not (source[a - 1 : a] in (b" ", b"\t") and source[b : b + 1] in (b"<", b">")
                    and _is_descriptor_token(walker.span(a, b))
                    and not _skipped_word_before(source, a)) for a, b in spans):
            # (A descriptor of the next redirect, after a blank, is not such a word:
            # `3>&- 0</x`. Joined to the close, `3>&-0>&-`, bash reads it as the next
            # close's descriptor, which the walker does not see.)
            walker.note_untrusted("word after a redirect close, which has no target")
        operands, spans = [], []
    else:
        operands = spans[1:]
    target = make_word(walker.span(*spans[0])) if spans else None
    if spans:
        a, b = spans[0]
        if operator not in (">&-", "<&-"):  # a close has no target (`3>&- 0<x`)
            walker.target_starts.add(a)
        if not _metachar_or_edge(walker.source, b):
            # `</x<CR> y`: the carriage return is part of bash's filename (#82).
            walker.note_untrusted("redirect target the parser ends where bash does not")
        op = next((c for c in node.children if c.type == operator), None)
        if op is not None and _skipped_word_before(walker.source, a, op.end_byte):
            # `> <CR> /x`: the carriage return the grammar skips is bash's target, and
            # `/x` a word of the command (#84).
            walker.note_untrusted("redirect target the parser starts where bash does not")
    readable = not missing
    # Words after the target are the command's, expanded before any redirect, so their
    # substitutions read the command's stdin (`: </x >/dev/null "$(bash)"` reads the
    # terminal or pipe, not /x).
    operand_start = operands[0][0] if operands else None
    inner = replace(ctx, role=None, command_stdin=None)
    word_ctx = replace(inner, stdin=ctx.command_stdin or UNKNOWN)
    for child in node.named_children:
        late = operand_start is not None and child.start_byte >= operand_start
        walker.visit(child, word_ctx if late else inner, depth + 1)
    op_node = next((c for c in node.children if c.type == operator), None)
    op_start = op_node.start_byte if op_node is not None else node.start_byte
    display_end = spans[0][1] if spans else (
        op_node.end_byte if op_node is not None and operator in (">&-", "<&-")
        else node.end_byte
    )  # a close shows no word after it (`3>&- 0<x` shows `3>&-`)
    record = Redirect(
        kind="file_redirect",
        descriptor=descriptor,
        operator=operator,
        target=target,
        readable=readable,
        output=_is_output(descriptor, operator, "file_redirect"),
        feed=None,
        display=walker.span(_display_start(node, descriptor, op_start), display_end),
        heredoc_operator=walker.in_heredoc_run(op_start),
        start=walker.position(node.start_byte),
        relative=readable and _is_relative_target(operator, target),
    )
    words = _redirect_operands(walker, operands, spans[0][1]) if operands else []
    if words:  # an empty list would read as words no command takes (`3>&- 0<x`)
        walker.operands[id(record)] = words
    walker.layer.redirects.append(record)
    if _moves_stdin(record):
        # `: 3<&0-`, `{ …; } 3<&0-`: bash does not put descriptor 0 back after a builtin, a
        # function or a compound command, so the shell's stdin stays closed.
        walker.stdin_changes(node, ctx)
    return [record]


def _heredoc_redirect(walker: Walker, node, ctx, depth, bound=()) -> list[Redirect]:
    descriptor = _descriptor(walker, node)
    operator = _operator(node)
    delimiter = body = None
    nested: list[Redirect] = []
    nested_substitutions = False
    piped = False
    arguments: list[list[int]] = []  # words of the command after the delimiter
    for i, child in enumerate(node.children):
        fname = node.field_name_for_child(i)
        if not child.is_named:
            if child.type in ("|", "|&"):
                piped = True
            continue
        if child.type == "heredoc_start":
            delimiter = child
            walker.visit(child, ctx, depth + 1)
        elif child.type == "heredoc_body":
            body = child
            walker.visit(child, replace(ctx, role=None), depth + 1)
        elif child.type in REDIRECT_KINDS or fname == "redirect":
            # A redirect written after the here-doc, which tree-sitter hangs under it:
            # bash performs it after the here-doc, so its substitutions may read the
            # feed (`bash <<'E' >"$(read -N 1 s)"`). Their stdin is not proven, and the
            # feed is not proven once they ran.
            before = walker.substitutions
            result = walker.visit(child, replace(ctx, stdin=UNKNOWN), depth + 1)
            nested_substitutions |= walker.substitutions != before
            nested.extend(result if isinstance(result, list) else [])
        elif child.type in ("heredoc_end", "file_descriptor"):
            walker.visit(child, ctx, depth + 1)
        else:
            # The rest of the command line, which tree-sitter hangs under the here-doc.
            # Its words are the command's (`cat <<E x y` runs `cat x y`), as after a file
            # redirect's target; pieces with no space between them are one word (#74).
            if fname == "argument" and not piped:
                if arguments and _touch(arguments[-1][1], child.start_byte):
                    arguments[-1][1] = child.end_byte
                else:
                    arguments.append([child.start_byte, child.end_byte])
            # What follows the command (`&& b`) reads the shell's stdin, which the redirects
            # of the command before it do not change (`a <<<x <<E && b`).
            after = ctx.stdin if ctx.stdin.kind == "terminal" else UNKNOWN
            rest_ctx = replace(ctx, stdin=after, role=None)
            if fname != "right" and (piped or child.type == "pipeline"):
                rest_ctx = replace(rest_ctx, stdin=PIPE, after_pipeline=after)
            walker.visit(child, rest_ctx, depth + 1)
    feed = UNKNOWN
    # The body as bash reads it, from the source: the grammar's body node starts at its
    # first non-blank character, so it would drop leading blank lines and indentation (#70).
    text = _heredoc_text(walker, body) if body is not None else ""
    if delimiter is not None and body is not None and operator == "<<":
        delim = walker.text(delimiter)
        if delim[:1] in ("'", '"') and _QUOTED_DELIMITER.fullmatch(delim):
            feed = Stdin("literal", text)
        elif _PLAIN_DELIMITER.fullmatch(delim) and not any(c in text for c in "$`\\"):
            feed = Stdin("literal", text)
    if body is not None:
        # Literal by the same forms as the feed, before a later redirect may consume it.
        word = Word(text=text, literal=feed.kind == "literal", source=text)
        walker.layer.construct_words.append(ConstructWord(role="heredoc_body", word=word))
    if nested_substitutions:
        feed = UNKNOWN
    op_node = next((c for c in node.children if c.type == operator), node)
    record = Redirect(
        kind="heredoc_redirect",
        descriptor=descriptor,
        operator=operator,
        target=None,
        readable=True,
        output=False,
        feed=feed,
        display=walker.span(_display_start(node, descriptor, op_node.start_byte), op_node.end_byte)
        + (walker.text(delimiter) if delimiter else ""),
        heredoc_operator=True,
        start=walker.position(node.start_byte),
    )
    if arguments:
        if not all(_metachar_or_edge(walker.source, a - 1) and _metachar_or_edge(walker.source, b)
                   for a, b in arguments):
            # `<<E a<CR>b`: one word to bash, two pieces in the tree.
            walker.note_untrusted("here-doc argument the parser split where bash does not")
        walker.operands[id(record)] = _redirect_operands(
            walker, arguments, delimiter.end_byte if delimiter else node.start_byte)
    walker.layer.redirects.append(record)
    return [record, *nested]


def _herestring_redirect(walker: Walker, node, ctx, depth, bound=()) -> list[Redirect]:
    _children(walker, node, replace(ctx, role=None), depth)
    descriptor = _descriptor(walker, node)
    pieces = [c for c in node.named_children if c.type != "file_descriptor"]
    word = None
    end = walker.herestring_ends.pop(node.id, node.end_byte)
    if pieces:
        word = make_word(walker.span(pieces[0].start_byte, max(end, pieces[-1].end_byte)))
    # bash appends a newline to a here-string's word.
    feed = Stdin("literal", word.text + "\n") if word is not None and word.literal else UNKNOWN
    if word is not None:
        walker.layer.words.append(word)
    record = Redirect(
        kind="herestring_redirect",
        descriptor=descriptor,
        operator="<<<",
        target=word,
        readable=word is not None,
        output=False,
        feed=feed,
        display=walker.span(
            _display_start(node, descriptor, node.start_byte), max(end, node.end_byte)
        ),
        heredoc_operator=False,
        start=walker.position(node.start_byte),
    )
    walker.layer.redirects.append(record)
    return [record]


HANDLERS: dict[str, Handler] = {kind: _children for kind in named_kinds()}
HANDLERS.update(
    {
        ERROR_KIND: _error,
        "subshell": _subshell,
        "pipeline": _pipeline,
        "list": _list,
        "negated_command": _negated,
        "test_command": _test_command,
        "redirected_statement": _redirected,
        "command": _simple,
        "declaration_command": _simple,
        "unset_command": _simple,
        "variable_assignment": _assignment,
        "for_statement": _for,
        "expansion": _expansion,
        "case_statement": _case,
        "case_item": _case_item,
        "array": _array,
        "function_definition": _function,
        "command_substitution": _command_substitution,
        "process_substitution": _process_substitution,
        "file_redirect": _file_redirect,
        "heredoc_redirect": _heredoc_redirect,
        "herestring_redirect": _herestring_redirect,
    }
)


def _check_walk(tree: tree_sitter.Tree, walker: Walker) -> None:
    """Rule 2, on every classification: every named node visited exactly once, and one
    invocation per simple command node and per `[ … ]` test."""
    named = 0
    simple = 0
    for node in _iter_nodes(tree.root_node):
        if not node.is_named:
            continue
        named += 1
        if node.type in SIMPLE_KINDS or _is_bracket_test(node):
            simple += 1
        if walker.visits.get((node.id, node.start_byte, node.end_byte)) != 1:
            raise ParseRefused("a node was not walked exactly once")
    if named != len(walker.visits):
        raise ParseRefused("the walk and the tree disagree")
    if simple != len(walker.layer.invocations):
        raise ParseRefused("a simple command gave no invocation")


def _forget_changed_stdin(walker: Walker) -> None:
    """Make the stdin of each command that may run after an `exec` or a moved descriptor 0
    (`: 3<&0-`) changed its shell's own (`exec </x; sudo tee /y`) unknown, another `exec` included (`exec </x; exec bash` runs
    /x): what `exec` leaves is never proven, since a path is a run-time fact, a here-doc is
    shared by all that follow, and bash 5.1 and 5.2 keep the redirect of an `exec` that
    fails where 5.3 undoes it. A command's own here-doc or here-string still counts.

    Judged by source position, not by the order of the walk, which visits what the grammar
    hangs under a here-doc before the command it follows (`exec <<E && cat`)."""
    changed: dict[int, int | None] = {}  # by shell: from where its stdin may be another
    for shell in walker.shells:  # a parent comes before its subshells
        inherited = None if shell.parent is None else changed[id(shell.parent)]
        starts = [at for at in (shell.changed_from, inherited) if at is not None]
        changed[id(shell)] = min(starts, default=None)
    invocations = walker.layer.invocations
    for k, (invocation, shell) in enumerate(zip(invocations, walker.shell_of, strict=True)):
        start = changed[id(shell)]
        if (
            start is not None
            and start < walker.spans[k][0]
            and invocation.stdin.kind in ("terminal", "pipe")
        ):
            invocations[k] = replace(invocation, stdin=UNKNOWN)


# A word bash reads as an assignment before the command: an identifier, written as it
# is (no quote or escape in it), then an optional subscript and `=` or `+=`. A `]` in the
# subscript's quotes does not close it (`B['key]=value']` is a command name, #124).
_PREFIX_ASSIGNMENT = re.compile(
    _NAME + r"""(?:\[(?:'[^']*'|"[^"\\]*"|[^\]'"\\])*\])?\+?=""", re.ASCII
)


def _is_late_prefix(walker: Walker, start: int, end: int) -> bool:
    """Whether the word at ``start``-``end``, which the grammar filed after the command
    name, is an assignment bash reads before the command. One whose name is no bash
    identifier (`Aé=1`) is the command in the C locale, but a single-byte locale may make
    the name a word (§14, #57), so it makes the tree untrusted."""
    # Only continuations can lie inside the word: bash removes them first.
    text = walker.span(start, end).replace("\\\n", "")
    if _PREFIX_ASSIGNMENT.match(text):
        return True
    if _ASSIGNMENT_WORD.match(text):
        walker.note_untrusted("assignment to a name that is not a bash identifier")
    return False
