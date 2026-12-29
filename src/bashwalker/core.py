"""bashwalker's walker: a bash command line in, proven facts per simple command out.

It parses a command with the pinned tree-sitter-bash and walks the tree with one handler
per named node kind of the pinned grammar (``HANDLERS``). Each simple command becomes an
``Invocation``: its words, assignments, redirects and where its stdin comes from. What a
command is *allowed* to do is the caller's policy; this module only says what it *is*.

One principle runs through this module: **nothing is proven until it is proven**. Every
fact it records (the tree is right, a node was walked, a word is literal, stdin comes from
X) starts as not proven, and becomes proven only through the short lists of forms below.
Anything else is reported as the worst case.

The rules are numbered as in nl-shell's ``policy-gate/v1`` spec, where this walker comes
from. Rule 4 there (which redirects are safe) is policy and stays with the caller; this
module records the redirect facts that rule needs.

The facts are for one line run on its own in a new, non-interactive shell with no startup
files and a clean environment (architecture section 3.2); in an interactive shell, or one
that has already run other lines, they do not hold.

- Rule 1 (``untrusted_features``): the tree is trusted only with no ``ERROR`` or
  ``MISSING`` node and none of the features tree-sitter-bash reads differently from bash.
- Rule 2 (``walk``): every named node is visited exactly once, and every ``command``,
  ``declaration_command`` and ``unset_command`` gives exactly one invocation. Both are
  checked against the tree on every walk; a miss is a ``ParseRefused``.
- Rule 3 (``Stdin``, ``lex_word``, ``word_parts``): stdin sources, the literal flag and a
  word's literal parts are proven only through the forms listed there; anything else is
  ``unknown`` / not literal / unresolved.
- Rule 5 (``Limits``): input over ``max_input_bytes`` is refused before it is parsed, and
  the walk has a total-work budget (``max_work`` nodes, ``max_depth`` levels).
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace

import tree_sitter
import tree_sitter_bash

# Rule 5 defaults. tree-sitter-bash's parse time grows with the square of the input, which
# is why the size cap is checked before parsing.
MAX_INPUT_BYTES = 8 * 1024
MAX_WORK = 4096
MAX_DEPTH = 100


@dataclass(frozen=True)
class Limits:
    """Rule 5: the bounds one ``walk`` runs under."""

    max_input_bytes: int = MAX_INPUT_BYTES
    max_work: int = MAX_WORK
    max_depth: int = MAX_DEPTH


DEFAULT_LIMITS = Limits()

LANGUAGE = tree_sitter.Language(tree_sitter_bash.language())

ERROR_KIND = "ERROR"
SIMPLE_KINDS = ("command", "declaration_command", "unset_command")
REDIRECT_KINDS = ("file_redirect", "heredoc_redirect", "herestring_redirect")
# Anonymous tokens that are redirect operators.
REDIRECT_OPERATORS = frozenset(
    (">", ">>", ">|", "&>", "&>>", "<>", ">&", "<&", ">&-", "<&-", "<", "<<", "<<-", "<<<")
)
INPUT_OPERATORS = ("<", "<&", "<&-")  # default descriptor 0
# Operators that take no descriptor: bash passes a number written right before them to the
# command (`printf %s 0&>out` writes `0`).
NO_DESCRIPTOR_OPERATORS = ("&>", "&>>")
_PLAIN_DELIMITER = re.compile(r"[A-Za-z0-9_]+")
_QUOTED_DELIMITER = re.compile(r"'[^']*'|\"[^\"\\$`]*\"")
LOW_FD = ("0", "1", "2")


class ParseRefused(Exception):
    """The walker could not prove its facts about the command (Rule 2 or Rule 5). The
    message is fixed text: it never quotes the input. Callers treat the command as the
    worst case."""


def named_kinds() -> tuple[str, ...]:
    """Every named node kind of the pinned grammar, plus ``ERROR``."""
    kinds = {
        LANGUAGE.node_kind_for_id(i)
        for i in range(LANGUAGE.node_kind_count)
        if LANGUAGE.node_kind_is_named(i) and LANGUAGE.node_kind_is_visible(i)
    }
    kinds.add(ERROR_KIND)
    return tuple(sorted(kinds))


def parse_source(source: bytes) -> tree_sitter.Tree:
    """Parse ``source`` with the pinned grammar (the one entry point to the parser)."""
    return tree_sitter.Parser(LANGUAGE).parse(source)


# --- facts ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Stdin:
    """Where a simple command's standard input comes from (Rule 3).

    ``kind`` is one of:

    - ``terminal``: a command outside any function body and outside ``>(…)``, with no
      redirect touching fd 0, first in its pipeline or standing alone, and not after an
      ``exec`` that may have changed the shell's stdin;
    - ``pipe``: a later stage of a pipeline, or the command inside ``>(…)``, again not
      after such an ``exec`` in it;
    - ``literal``: the simple command's own here-string whose word is literal (``value``
      is the word with the newline bash appends), or its own here-doc whose delimiter is
      quoted (or unquoted with no ``$``, `` ` `` or ``\\`` in its body; ``value`` is the
      body exactly as bash reads it, its leading blank lines and indentation included). A literal feed is never passed into a compound command or a substitution
      (their commands share it, and one may consume part of it before another reads), and
      a substitution in a later redirect makes it ``unknown``;
    - ``unknown``: everything else, including every ``<path``: what a path names (a
      file, or through a symlink or ``/dev/fd`` a descriptor such as the pipe) is a
      run-time fact. The redirect and its target stay in ``Invocation.redirects`` for a
      caller that resolves the path when the command runs.

    Consumers MUST treat ``unknown`` as the worst case for each of their rules: as a pipe
    where a pipe is the danger, and as the terminal where the terminal is.
    """

    kind: str
    value: str | None = None


TERMINAL = Stdin("terminal")
PIPE = Stdin("pipe")
UNKNOWN = Stdin("unknown")


@dataclass(frozen=True)
class WordPart:
    """One part of a word, in order (``word_parts``): a proven literal fragment or a part
    the walker leaves unresolved.

    A literal part (``literal`` True) is text bash copies verbatim from the source into
    what it makes of the word: ``text`` is that text after quote removal. Nothing bash
    expands, substitutes or decodes is literal, so ``text`` is never a variable name,
    the text of a nested command or a decoded escape. An unresolved part has ``text``
    None: an expansion, a substitution, ``$'…'``, ``$"…"``, a glob, a bracket expression,
    a brace expression, a tilde-prefix, a line continuation, a ``/`` after a part that
    may glob or a quoted pattern character after an unquoted expansion (``word_parts``),
    or a rest of the word the walker does not follow.

    ``source`` is the part as written, quote marks included (the parts' sources join to
    the word's source). ``quoting`` is how it is written: ``unquoted``, ``single``,
    ``double``, ``ansi-c`` (``$'…'``) or ``locale`` (``$"…"``). An unresolved part that is
    ``unquoted`` may give text that bash then splits and pathname-expands.

    Literal parts are not a final word, and do not prove that any word is left. Bash may
    split the word at what an unquoted unresolved part gives, brace expansion may make
    several words of it, and pathname expansion may replace it with the file names that
    match it, or remove it, literal text and all (``nullglob``: ``missing*`` with no
    match gives no word). None of these splits or changes a literal part's text: when
    bash leaves at least one word, the words it makes, joined, hold every literal part
    in order, except that under ``nocaseglob`` a matching file name may differ from it in
    case.
    """

    text: str | None
    literal: bool
    source: str
    quoting: str


@dataclass(frozen=True)
class Word:
    """One shell word: ``text`` after quote removal, ``literal`` when bash would expand
    nothing in it (Rule 3), ``source`` as written. ``parts`` are its literal fragments
    and unresolved parts (``WordPart``), or None for a word the walker builds itself
    rather than from its source; a caller treats None as one unresolved part."""

    text: str
    literal: bool
    source: str
    parts: tuple[WordPart, ...] | None = None


@dataclass(frozen=True)
class Assignment:
    """One variable the line names for writing in shell syntax. ``role`` is one of:

    - ``prefix`` (``VAR=x cmd``), ``declaration`` (inside ``export``/``declare``/…) or
      ``standalone``: one ``variable_assignment`` node. An assignment before a command
      is ``prefix`` only when the command has a literal word; before words that may all
      expand to nothing (``VAR=x $(true)``) it is ``standalone``;
    - ``loop``: the name of a ``for`` or ``select`` loop, which bash assigns on each pass
      (``for NAME in …``), and ``REPLY``, which ``select`` also assigns;
    - ``default``: the name in ``${name=word}`` or ``${name:=word}`` (an array element's
      too, ``${a[i]:=word}``), which bash assigns when the variable is unset (or, with
      ``:``, empty), wherever the expansion is: in any word, quoted or not, nested in
      another expansion or in a here-doc body that expands (#90).

    ``value`` is None for ``loop`` and ``default``: the value is not one word of the line.
    A write whose name the walker cannot read (``${!x:=y}``), or a ``${name:=word}`` the
    grammar does not parse as an expansion, makes the tree untrusted instead. Writes a
    command makes by its meaning (``read X``, ``printf -v X``) are the caller's to judge,
    and variables bash sets itself (``BASH_REMATCH`` after ``=~``, ``PIPESTATUS``, ``_``)
    are not reported; a line's own ``${_:=x}`` is. A positional or special parameter is
    never written this way (bash refuses ``${1:=x}``)."""

    name: str
    value: Word | None
    role: str


@dataclass(frozen=True)
class ConstructWord:
    """One word of a construct other than a simple command, with its syntactic role (#58).

    ``role`` is one of:

    - ``for_word``: a word of a ``for``/``select`` list (``for f in a b``);
    - ``case_word``: the word a ``case`` statement matches (``case x in``);
    - ``case_pattern``: a ``case`` pattern (``a|b)`` gives two);
    - ``test_operand``: an operand of ``[[ … ]]``, other than the two below;
    - ``test_pattern``: the right-hand side of ``==``, ``=`` or ``!=`` in ``[[ … ]]``;
    - ``test_regex``: the right-hand side of ``=~`` in ``[[ … ]]``;
    - ``array_element``: an element of an array assignment (``a=(x y)``), keyed or not;
    - ``heredoc_body``: a here-doc's body, as bash reads it, every line up to the
      delimiter line.

    ``word.literal`` is Rule 3's flag, as for a simple command's words: a word with an
    expansion is published, but never as literal. Where the role makes the word a
    pattern, a literal word also matches only its own text: an unquoted glob character
    (``*``, ``?``, ``[``) makes it not literal, as everywhere (a quoted one is literal,
    ``'*'`` matches only ``*``); no ``case_pattern`` or ``test_pattern`` is literal when the
    line may turn on ``nocasematch`` (``shopt -s nocasematch``, a ``shopt`` word the walker
    cannot read, or code it does not see), and a ``test_regex`` is never literal (it
    matches anywhere in the string). A glob character makes a word not literal also where
    bash does no pathname expansion (a ``case_word``, a ``test_operand``), which is the
    worst case. A word the grammar splits where bash does not (``a\\|b)``, a carriage
    return between pieces) makes the tree untrusted (Rule 1). A ``heredoc_body`` is
    literal when its delimiter is quoted (``<<'E'``), or unquoted with no ``$``, `` ` ``
    or ``\\`` in the body, with the ``<<`` operator; its ``text`` and ``source`` are the
    body as written. A body the grammar places elsewhere than bash (after ``|`` and a line
    break, or ended on a line that is not exactly the delimiter) makes the tree untrusted.
    """

    role: str
    word: Word


@dataclass(frozen=True)
class Redirect:
    """One redirect, as written. Whether it is allowed is the caller's policy.

    ``kind`` is ``file_redirect``, ``heredoc_redirect``, ``herestring_redirect``, or
    ``loose``: a redirect operator the tree did not attach (inside an ``ERROR`` node, or
    ``<``/``>`` inside ``[ ]``, which bash performs as a redirection; ``in_test`` marks
    the latter). A loose redirect has no proven descriptor or target.
    """

    kind: str
    descriptor: str | None
    operator: str
    target: Word | None
    readable: bool  # False when the parser could not read the target (MISSING, several)
    output: bool  # writes a descriptor other than stdin (file redirects only)
    feed: Stdin | None  # the stdin a here-doc/here-string gives
    display: str  # operator and target as written (to be escaped before display)
    heredoc_operator: bool  # its operator bytes are an unquoted `<<` in the text
    start: int
    relative: bool = False  # a file target placed by the cwd or `~` (not a dup of 0-2)
    in_test: bool = False  # a loose `<`/`>` inside `[ ]`


@dataclass(frozen=True)
class Invocation:
    """One simple command handed to the command layer."""

    kind: str  # command | declaration | unset
    words: tuple[Word, ...]
    assignments: tuple[Assignment, ...]
    redirects: tuple[Redirect, ...]
    stdin: Stdin
    in_function: bool
    # False when an assignment or redirect comes before the first word: a leading `time`
    # is then the external program, not bash's reserved word (`X=1 time export Y=z`).
    time_reserved: bool = True

    @property
    def command_word(self) -> Word | None:
        return self.words[0] if self.words else None


@dataclass
class Walk:
    """Everything the walk proved about one command line."""

    untrusted: tuple[str, ...]
    invocations: list[Invocation] = field(default_factory=list)
    assignments: list[Assignment] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    redirects: list[Redirect] = field(default_factory=list)
    process_substitutions: int = 0
    words: list[Word] = field(default_factory=list)
    # Words outside simple commands, in the order the walk meets them (#58). They are not
    # in `words`.
    construct_words: list[ConstructWord] = field(default_factory=list)
    # The nodes the walk visited, the count `Limits.max_work` bounds (#91): a caller that
    # walks text found inside the line again (`bash -c '…'`) can give one budget to the
    # outer walk and every nested one by passing what is left as `max_work`
    # (`dataclasses.replace(limits, max_work=remaining)`, which keeps the other limits).
    work: int = 0


# --- Rule 3: the literal flag --------------------------------------------------------


def lex_word(source: str) -> tuple[str, frozenset[str]]:
    """Quote-remove ``source`` as bash would and say what bash would expand in it.

    Returns the text and the set of causes that make it non-literal (empty means
    literal). ``tilde`` alone, at the very start and followed by ``/`` or nothing, is
    reported as ``leading-tilde``, so a caller may allow it in a redirect target.
    """
    out: list[str] = []
    causes: set[str] = set()
    i, n = 0, len(source)
    while i < n:
        c = source[i]
        if c == "\\":
            if i + 1 < n:
                if source[i + 1] == "\n":
                    causes.add("line continuation")
                else:
                    out.append(source[i + 1])
                i += 2
            else:
                out.append(c)
                i += 1
            continue
        if c == "'":
            end = source.find("'", i + 1)
            if end < 0:
                causes.add("unclosed quote")
                out.append(source[i + 1 :])
                break
            out.append(source[i + 1 : end])
            i = end + 1
            continue
        if c == '"':
            i += 1
            closed = False
            while i < n:
                d = source[i]
                if d == '"':
                    closed = True
                    i += 1
                    break
                if d == "\\" and i + 1 < n and source[i + 1] in '$`"\\\n':
                    if source[i + 1] == "\n":
                        causes.add("line continuation")
                    else:
                        out.append(source[i + 1])
                    i += 2
                    continue
                if d in "$`":
                    causes.add("expansion")
                out.append(d)
                i += 1
            if not closed:
                causes.add("unclosed quote")
            continue
        # bash removes a line continuation before it reads the quote after a `$`
        # (`$\<newline>'\x41'` is `$'\x41'`, #55).
        k = i + 1
        while c == "$" and source[k : k + 2] == "\\\n":
            k += 2
        if k > i + 1 and source[k : k + 1] in ("'", '"'):
            causes.add("line continuation")
        if c == "$" and source[k : k + 1] == '"':
            # `$"…"`: a translated string, which in the C locale is the double-quoted text.
            # The translation is not known, so the word is not literal.
            causes.add("locale translation")
            i = k
            continue
        if c == "$" and source[k : k + 1] == "'":
            # `$'…'`: the text is what bash decodes (`$'PS\064'` is `PS4`). bash expands
            # it, so the word is not literal, but every check reads the decoded text.
            i = k - 1
            j = i + 2
            while j < n and source[j] != "'":
                j += 2 if source[j] == "\\" else 1
            if j >= n:
                causes.add("unclosed quote")
                out.append(source[i + 2 :])
                break
            causes.add("expansion")
            out.append(_ansi_c(source[i + 2 : j]))
            i = j + 1
            continue
        if c in "$`":
            causes.add("expansion")
        elif c in "*?[":
            causes.add("glob")
        elif c in "{}":
            causes.add("brace")
        elif c in "()":
            causes.add("pattern or substitution")
        elif c in " \t\n;&|<>":
            causes.add("metacharacter")
        elif c == "~":
            if i == 0:
                follows = source[1:2]
                causes.add("leading-tilde" if follows in ("", "/") else "tilde")
            elif source[i - 1] in "=:":
                causes.add("tilde")
        out.append(c)
        i += 1
    return "".join(out), frozenset(causes)


def make_word(source: str) -> Word:
    text, causes = lex_word(source)
    return Word(text=text, literal=not causes, source=source, parts=word_parts(source))


# --- word parts (#56) ----------------------------------------------------------------

_PARAMETER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]")
# Characters that end a tilde-prefix the scanner reads as one part (bash ends it at `/`,
# or `:` in an assignment; anything else special is read on its own).
_TILDE_STOP = frozenset("/:\\'\"$`*?[]{}()<>;&| \t\n~=")
_MAX_NESTING = 50
_BRACKET_OPENS = frozenset("[$`~<>")
_BRACKET_CLOSES = frozenset("]$`~<>")
_BRACE_JOINS = frozenset("$`~=:\\")
_NAME_EXPANSION = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")
# Characters a `\` changes in a pattern: the glob and bracket characters, extglob's, and
# the backslash itself.
_PATTERN_CHARS = frozenset("*?[]\\+@!()|")


def _quoted_end(s: str, j: int, depth: int) -> int | None:
    """The index after the ``"`` that closes a double-quoted string whose text starts at
    ``j``, skipping nested expansions; None when the scanner does not follow it."""
    n = len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            if s[j + 1 : j + 2] == "\n":
                return None  # a line continuation, which may join what is on either side
            j += 2
        elif c == '"':
            return j + 1
        elif c in "$`":
            end = _expansion_end(s, j, depth + 1)
            if end is None and c == "$" and s[j + 1 : j + 2] not in ("(", "{", "["):
                end = j + 1  # a lone `$`
            if end is None:
                return None
            j = end
        else:
            j += 1
    return None


def _nested_end(s: str, j: int, closer: str, depth: int) -> int | None:
    """The index after the ``closer`` that ends ``${``, ``$(``, ``$[``, ``<(`` or ``>(``
    whose text starts at ``j``. None for any form whose end the scanner does not prove:
    quotes inside ``${…}`` or ``$[…]``, a comment, a here-doc or a ``case`` (whose
    patterns hold unbalanced ``)``) inside ``$(…)``, a stray ``{`` inside ``${…}``."""
    if depth > _MAX_NESTING:
        return None
    command = closer == ")"
    opener = {")": "(", "]": "[", "}": None}[closer]
    level = 0
    n = len(s)
    start = j
    while j < n:
        c = s[j]
        if c == "\\":
            if s[j + 1 : j + 2] == "\n":
                return None  # a line continuation, which may join what is on either side
            j += 2
            continue
        if c == closer and level == 0:
            if command and re.search(r"\bcase\b", s[start:j]):
                return None
            return j + 1
        if c in "'\"":
            if not command:
                return None
            end = s.find("'", j + 1) + 1 if c == "'" else _quoted_end(s, j + 1, depth)
            if not end:
                return None
            j = end
            continue
        if c in "$`" or (command and c in "<>" and s[j + 1 : j + 2] == "("):
            if command and s.startswith("<<", j):
                return None
            end = _expansion_end(s, j, depth + 1)
            if end is None:
                if c == "$" and s[j + 1 : j + 2] not in ("(", "{", "[", "'", '"'):
                    j += 1  # a lone `$`
                    continue
                return None
            j = end
            continue
        if command and (c == "#" or s.startswith("<<", j)):
            return None
        if c in "{[" and opener is None:
            return None  # a subscript in `${…}` may hold `}` (`${a[foo}bar]}`)
        if c == opener:
            level += 1
        elif c == closer:
            level -= 1
        j += 1
    return None


def _expansion_end(s: str, i: int, depth: int = 0) -> int | None:
    """The index after the expansion or substitution starting at ``s[i]`` (``$``, a
    backtick, or ``<(``/``>(``); None when the scanner does not prove where it ends, or
    for a ``$`` that starts none."""
    if depth > _MAX_NESTING:
        return None
    c = s[i]
    if c == "`":
        j = i + 1
        while j < len(s):
            if s[j] == "\\":
                if s[j + 1 : j + 2] == "\n":
                    return None
                j += 2
            elif s[j] == "`":
                return j + 1
            elif s[j] in "'\"":
                return None  # how quotes nest in backticks is not followed
            else:
                j += 1
        return None
    after = s[i + 1 : i + 2]
    if c in "<>":
        return _nested_end(s, i + 2, ")", depth) if after == "(" else None
    if after == "{":
        if s[i + 2 : i + 3] in (" ", "\t", "\n", "|"):
            return None  # bash 5.3 `${ cmd; }` or `${| cmd; }`: a command, which may hold `}`
        return _nested_end(s, i + 2, "}", depth)
    if after == "(":
        return _nested_end(s, i + 2, ")", depth)
    if after == "[":
        return _nested_end(s, i + 2, "]", depth)
    match = _PARAMETER.match(s, i + 1)
    return match.end() if match else None


def word_parts(source: str) -> tuple[WordPart, ...]:
    """Split ``source``, one word as written, into its literal fragments and unresolved
    parts (``WordPart``), in order. Executes nothing and reads no shell state.

    A part is unresolved when ``lex_word`` would give one of its causes for it, so a word
    is literal exactly when all its parts are. These rules keep a literal part's text
    in what bash makes of the word:
    - a bracket expression matches one character, so the text in it is not output. An
      unquoted expansion may give a ``[`` or ``]`` (``a='[' b=']'; echo ${a}mid${b}``
      prints ``m``), so everything from the first unquoted ``[`` or unquoted unresolved
      part to the last unquoted ``]`` or unquoted unresolved part after it is one
      unresolved part;
    - pathname expansion does not keep the slashes after a part that may glob: under
      ``globstar`` ``**/`` matches no directory, however the ``/`` is quoted
      (``parent/**"/leaf"`` gives ``parent/leaf``), and bash collapses repeated slashes
      after a directory a glob matched (``p?//leaf`` gives ``pa/leaf``). So every ``/``
      after an unquoted ``*``, ``?``, ``[``, unquoted expansion or brace holding one is
      unresolved, quoted or not;
    - an unquoted expansion whose value ends in ``\\`` turns the quoted character after
      it into a pattern character (with ``x='\\'``, ``a$x"*b"`` matches ``a\\b``), so
      that character, with any quoted backslashes before it, is unresolved;
    - where the scanner does not prove where a part ends (an unclosed quote, a ``case``
      or comment in ``$(…)``, quotes or a subscript in ``${…}``, a bash 5.3 ``${ cmd; }``
      or ``${| cmd; }``, quotes in backticks, a line continuation, a stray ``(`` or
      metacharacter), the rest of the word is one unresolved part.
    """
    # Segments: [start, end, text or None, quoting, opens a bracket, closes a bracket].
    segs: list[list] = []
    n = len(source)

    def add(start, end, text, quoting, opens=False, closes=False):
        segs.append([start, end, text, quoting, opens, closes])

    i = 0
    while i < n:
        c = source[i]
        nxt = source[i + 1 : i + 2]
        if c == "\\":
            if nxt == "\n":
                # bash removes it before reading the word: it may join a name, or an
                # extglob operator to its `(` (`@\\<newline>(foo)`, #108).
                k = i
                while source[k : k + 2] == "\\\n":
                    k += 2
                if source[k : k + 1] == "(" and segs and segs[-1][1] == i and (
                    source[i - 1] in "+@!"
                ):
                    i = segs.pop()[0]
                break
            if nxt:
                add(i, i + 2, nxt, "unquoted")
            else:
                add(i, i + 1, c, "unquoted")
            i += 2
            continue
        if c == "'":
            end = source.find("'", i + 1)
            if end < 0:
                break
            add(i, end + 1, source[i + 1 : end], "single")
            i = end + 1
            continue
        if c == '"':
            first = len(segs)
            j = i + 1
            while j < n and source[j] != '"':
                d = source[j]
                if d == "\\" and source[j + 1 : j + 2] == "\n":
                    break  # a line continuation: the string is not followed
                if d == "\\" and source[j + 1 : j + 2] in ("$", "`", '"', "\\"):
                    add(j, j + 2, source[j + 1], "double")
                    j += 2
                elif d in "$`":
                    end = _expansion_end(source, j)
                    if end is None and d == "$" and source[j + 1 : j + 2] not in ("(", "{", "["):
                        end = j + 1  # a lone `$`, which lex_word counts as an expansion
                    if end is None:
                        break
                    add(j, end, None, "double")
                    j = end
                else:
                    add(j, j + 1, d, "double")
                    j += 1
            if j >= n or source[j] != '"':
                del segs[first:]
                break
            if len(segs) == first:
                add(i, j + 1, "", "double")
            else:
                segs[first][0] = i
                segs[-1][1] = j + 1
            i = j + 1
            continue
        if c == "$" and nxt == "'":
            j = i + 2
            while j < n and source[j] != "'":
                j += 2 if source[j] == "\\" else 1
            if j >= n:
                break
            add(i, j + 1, None, "ansi-c")
            i = j + 1
            continue
        if c == "$" and nxt == '"':
            end = _quoted_end(source, i + 2, 0)
            if end is None:
                break
            add(i, end, None, "locale")
            i = end
            continue
        if c in "$`" or (c in "<>" and nxt == "("):
            end = _expansion_end(source, i)
            if end is None and c == "$" and nxt not in ("(", "{", "["):
                add(i, i + 1, None, "unquoted")  # a lone `$` gives itself
                i += 1
                continue
            if end is None:
                break
            add(i, end, None, "unquoted", True, True)
            i = end
            continue
        # A brace with an empty alternative may leave a `~` at the start of a word
        # (`{,}~/z`), or after a `=` or `:` before it.
        last = segs[-1] if segs else None
        after_brace = (
            last is not None and last[1] == i and last[2] is None and source[last[0]] == "{"
        )
        if c == "~" and (i == 0 or source[i - 1] in "=:" or after_brace):
            j = i + 1
            while j < n and source[j] not in _TILDE_STOP:
                j += 1
            add(i, j, None, "unquoted", True, True)
            i = j
            continue
        if c == "{":
            end = _brace_end(source, i + 1)
            if end is None:
                break
            # bash expands braces first and reads the words they make again, so text
            # around them can join a name (`$y{a,b}c` reads `$yac`), a tilde-prefix
            # (`~{a,b}c`, `{x,=}~`) or a quoted string (`{a,$}'x'` is `$'x'`).
            before = segs[-1] if segs else None
            if _BRACE_JOINS.intersection(source[i:end]) or (
                before is not None
                and before[1] == i
                and before[3] == "unquoted"
                and before[2] is None
                and (source[before[0]] == "~" or _NAME_EXPANSION.fullmatch(source[before[0] : i]))
            ):
                break
            # Brace expansion is textual: its words hold `[` or `]` only from its own
            # text or from an expansion in it.
            inner = source[i:end]
            add(i, end, None, "unquoted", bool(_BRACKET_OPENS.intersection(inner)),
                bool(_BRACKET_CLOSES.intersection(inner)))
            i = end
            continue
        if c in "*?}":
            add(i, i + 1, None, "unquoted")
        elif c == "[":
            add(i, i + 1, None, "unquoted", True)
        elif c == "]":
            add(i, i + 1, c, "unquoted", False, True)
        elif c in "()<>;&| \t\n":
            # `@(a)` and the like are extglob patterns when the option is on.
            if c == "(" and segs and segs[-1][1] == i and source[i - 1] in "+@!":
                i = segs.pop()[0]
            break
        else:
            add(i, i + 1, c, "unquoted")
        i += 1
    if i < n:
        add(i, n, None, "unquoted", True, True)

    activated = _after_expansion_backslash(source, segs)
    segs = _slashes_after_glob(source, segs, activated)

    # A possible bracket expression, with everything in it, is one unresolved part.
    opener = next((k for k, seg in enumerate(segs) if seg[4]), None)
    if opener is not None:
        closer = max((k for k, seg in enumerate(segs) if seg[5] and k > opener), default=None)
        if closer is not None:
            segs[opener : closer + 1] = [
                [segs[opener][0], segs[closer][1], None, "unquoted", True, True]
            ]

    # Adjacent literal segments written the same way are one part.
    merged: list[list] = []
    for seg in segs:
        last = merged[-1] if merged else None
        if last and last[2] is not None and seg[2] is not None and last[3] == seg[3]:
            last[1] = seg[1]
            last[2] += seg[2]
        else:
            merged.append(list(seg))
    return tuple(
        WordPart(text=text, literal=text is not None, source=source[start:end], quoting=quoting)
        for start, end, text, quoting, _, _ in merged
    )


def _after_expansion_backslash(source: str, segs: list[list]) -> set[int]:
    """Leave unresolved the quoted characters an unquoted expansion's trailing ``\\`` may
    turn into a pattern; return where those parts start.

    bash quotes a quoted character in a pattern with a ``\\``, and an unquoted ``\\`` an
    expansion gives escapes that one instead: with ``x='\\'``, ``a$x"*b"`` matches the file
    ``a\\b``. So after an unquoted expansion or substitution, the first quoted (or
    escaped) character, with any quoted backslashes before it, is unresolved when it is
    a pattern character or a backslash (``\\a`` matches ``a``); a part that may give
    nothing (``""``, a quoted expansion, a brace) does not stop it. ``segs`` is changed
    in place."""
    activated: set[int] = set()
    out: list[list] = []
    pending = False  # what comes before may end in a `\` that quotes the next character
    for seg in segs:
        start, end, text, quoting = seg[:4]
        written = source[start:end]
        if text is None:
            if quoting == "unquoted" and written[0] != "{":
                pending = written[0] in "$`" and written != "$"
            out.append(seg)
            continue
        if not pending or text == "":
            out.append(seg)
            continue
        if (quoting == "unquoted" and written[0] != "\\") or text[0] not in _PATTERN_CHARS:
            pending = False  # an unquoted character, or one `\` leaves alone (`\a` is `a`)
            out.append(seg)
            continue
        lead = len(text) - len(text.lstrip("\\"))
        take = min(lead + 1, len(text))
        pending = take == lead  # only backslashes: the one after may still be quoted
        if quoting == "single" and take < len(text):
            cut = start + 1 + take
            out.append([start, cut, None, quoting, "[" in text[:take], "]" in text[:take]])
            out.append([cut, end, text[take:], quoting, False, False])
        else:
            out.append([start, end, None, quoting, "[" in text, "]" in text])
        activated.add(start)
    segs[:] = out
    return activated


def _slashes_after_glob(source: str, segs: list[list], activated: set[int]) -> list[list]:
    """Leave unresolved every ``/`` after a part that may glob, quoted or not.

    Pathname expansion does not keep them as written: under ``globstar`` a ``**/`` matches
    no directory, the ``/`` with it, however the ``/`` is quoted (``parent/**"/leaf"`` and
    ``parent/**{,}/leaf`` give ``parent/leaf``), and bash collapses repeated slashes after
    a directory a glob matched, globstar off too (``p?//leaf`` gives ``pa/leaf``,
    ``p?/sub//f`` gives ``pa/sub/f``). A part may glob when it is an unquoted ``*``,
    ``?`` or ``[``, an unquoted expansion or substitution (whose text bash
    pathname-expands), a brace holding either, or a quoted character an expansion's
    ``\\`` may turn into a pattern; a tilde-prefix or a quoted expansion does not."""
    out: list[list] = []
    globbing = False
    for seg in segs:
        start, end, text, quoting = seg[:4]
        if text is None:
            globbing = globbing or _may_glob(source[start:end], quoting, start in activated)
            out.append(seg)
            continue
        if not globbing or "/" not in text:
            out.append(seg)
            continue
        # Split the text at its slashes; only a single-quoted part holds more than one
        # character, and its quote marks go with its first and last pieces.
        # A part split before (`_after_expansion_backslash`) may have lost its opening one.
        offset = start + (source[start] == "'")
        runs = [m.span() for m in re.finditer(r"/+|[^/]+", text)]
        for a, b in runs:
            if len(text) == 1:
                piece_start, piece_end = start, end
            else:
                piece_start = start if a == 0 else offset + a
                piece_end = end if b == len(text) else offset + b
            if text[a] != "/":
                out.append([piece_start, piece_end, text[a:b], quoting, False, False])
                continue
            last = out[-1] if out else None
            if last is not None and last[2] is None and last[3] == quoting and len(last) > 6:
                last[1] = piece_end  # the `/`s that follow it
            else:
                out.append([piece_start, piece_end, None, quoting, False, False, "slash"])
    return [seg[:6] for seg in out]


def _may_glob(written: str, quoting: str, activated: bool) -> bool:
    """Whether an unresolved part may be, or give, a pattern character bash
    pathname-expands (``_slashes_after_glob``)."""
    if quoting != "unquoted":
        return activated
    if written[0] == "{":
        return any(c in written for c in "*?[$`")
    return written not in ("$", "}") and written[0] != "~"


def _brace_end(s: str, j: int) -> int | None:
    """The index after the ``}`` that closes a ``{`` whose text starts at ``j``, nested
    braces counted and quoted text and expansions skipped; None when the scanner does not
    find it."""
    level = 0
    n = len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            if s[j + 1 : j + 2] == "\n":
                return None  # a line continuation, which may join what is on either side
            j += 2
            continue
        if c == "'":
            end = s.find("'", j + 1)
            if end < 0:
                return None
            j = end + 1
            continue
        if c == '"':
            end = _quoted_end(s, j + 1, 0)
            if end is None:
                return None
            j = end
            continue
        if c in "$`" or (c in "<>" and s[j + 1 : j + 2] == "("):
            end = _expansion_end(s, j)
            if end is None:
                if c == "$" and s[j + 1 : j + 2] not in ("(", "{", "[", "'", '"'):
                    j += 1
                    continue
                return None
            j = end
            continue
        if c in "()<>;&| \t\n":
            return None
        if c == "{":
            level += 1
        elif c == "}":
            if level == 0:
                return j + 1
            level -= 1
        j += 1
    return None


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


# --- Rule 1: trusting the tree -------------------------------------------------------


def _iter_nodes(root: tree_sitter.Node) -> Iterator[tree_sitter.Node]:
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))


def _masks(root: tree_sitter.Node, size: int) -> tuple[bytearray, bytearray]:
    """Two byte masks over the source: ``single`` (inside single or ANSI-C quotes) and
    ``quoted`` (also inside double-quoted text, here-doc text and comments)."""
    single = bytearray(size)
    quoted = bytearray(size)
    bodies, spans = [], []
    for node in _iter_nodes(root):
        if node.type == "heredoc_body":
            bodies.append(node)
        elif node.type in ("raw_string", "ansi_c_string"):
            spans.append((node, True))
        elif node.type in ("string_content", "heredoc_content", "comment"):
            spans.append((node, False))
    for body in bodies:
        width = body.end_byte - body.start_byte
        quoted[body.start_byte : body.end_byte] = b"\x01" * width
        for child in body.named_children:
            if child.type != "heredoc_content":
                width = child.end_byte - child.start_byte
                quoted[child.start_byte : child.end_byte] = bytes(width)
    for node, is_single in spans:
        width = node.end_byte - node.start_byte
        quoted[node.start_byte : node.end_byte] = b"\x01" * width
        if is_single:
            single[node.start_byte : node.end_byte] = b"\x01" * width
    return single, quoted


# A backslash bash removes inside a backtick substitution before it parses the command
# there (bash manual, "Command Substitution"): before `$`, a backslash or a newline. A
# backslash before a backtick is a nested substitution, flagged on its own.
_BACKTICK_ESCAPE = re.compile(rb"\\[$\\\n]")
_BACKTICK_ESCAPE_QUOTED = re.compile(rb'\\[$\\\n"]')


def _backtick_body(node: tree_sitter.Node) -> tuple[int, int] | None:
    """Where the text between a backtick substitution's backticks starts and ends, or None
    for any other node. Found by its opening token: in double quotes the node may start
    with the blanks before it (`" `cmd`"`)."""
    if node.type != "command_substitution" or not node.children:
        return None
    first, last = node.children[0], node.children[-1]
    if first.type != "`":
        return None
    end = last.start_byte if len(node.children) > 1 and last.type == "`" else node.end_byte
    return first.end_byte, end


def _double_quoted_backticks(root: tree_sitter.Node) -> set[int]:
    """The ids of the backtick substitutions a double-quoted string encloses within the
    same substitution, in one pass (Rule 5). Also through an expansion
    (`"${a:+`…`}"`), where bash reads the backtick text otherwise: flagging that too
    fails closed."""
    found: set[int] = set()
    stack = [(root, False)]
    while stack:
        node, quoted = stack.pop()
        if quoted and _backtick_body(node) is not None:
            found.add(node.id)
        if node.type in _QUOTE_RESET:
            quoted = False
        elif node.type == "string":
            quoted = True
        stack.extend((child, quoted) for child in node.children)
    return found


# The operators whose word bash expands with the quoting of the surrounding text:
# in double quotes a single quote in that word is an ordinary character.
_DEFAULT_OPERATORS = frozenset(
    (b"-", b":-", b"=", b":=", b"+", b":+", b"?", b":?")
)
# A `$'…'` in such a word is decoded and then expanded (`"${X:-$'\x24(id)'}"` runs id):
# one that may give a `$` or backtick. Plain escapes (`$'a\tb'`) cannot. Nor can a `\\`
# right before an ordinary character (`$'C:\\Temp'`, #106); before anything else the
# backslash it decodes to may escape what follows when bash expands the word
# (`"${X:-$'\\'\$(id)}"` runs id: the two backslashes pair up).
_ANSI_MAY_EXPAND = re.compile(
    rb"""(?!(?:[^\\$`]|\\[tnrabeEfv'"?]|\\\\(?=[^\\$`"}\n]))*\Z)""", re.S
)
# Nodes inside which quotes are read afresh, whatever quotes the node.
_QUOTE_RESET = frozenset(("command_substitution", "process_substitution"))


def _kept_quotes(root: tree_sitter.Node) -> bool:
    """Whether a single-quoted node is in the word of a ``${name:-word}`` that is itself
    in double quotes or a here-doc body, where bash keeps the quotes as text (also in a
    concatenation, `"${X:-a'b'}"`). The pattern and replacement words of the other
    operators (`"${X/a/'b'}"`) read quotes afresh, as a substitution does. One pass down
    the tree: the walk has not checked its depth yet."""
    # (node, in double quotes, in a default word whose quotes are text)
    stack = [(root, False, False)]
    while stack:
        node, in_double, kept = stack.pop()
        if kept and (
            node.type == "raw_string"
            or node.type == "ansi_c_string" and _ANSI_MAY_EXPAND.match(node.text[2:-1])
        ):
            return True
        if node.type in _QUOTE_RESET:
            in_double, kept = False, False
        elif node.type in ("string", "heredoc_body"):
            in_double, kept = True, False
        elif node.type != "concatenation":
            kept = False
        if node.type == "expansion":
            child_double, child_kept = in_double, False
            for child in node.children:
                if not child.is_named and child.type not in ("${", "}"):
                    # An operator: its word keeps the quotes as text, or quotes afresh.
                    default = child.text in _DEFAULT_OPERATORS
                    child_double, child_kept = (in_double, in_double) if default else (
                        False, False
                    )
                    continue
                stack.append((child, child_double, child_kept))
            continue
        for child in node.children:
            stack.append((child, in_double, kept))
    return False


def _escaped(source: bytes, i: int) -> bool:
    count = 0
    while i - count - 1 >= 0 and source[i - count - 1] == 0x5C:
        count += 1
    return count % 2 == 1


def _touch(source: bytes, end: int, start: int) -> bool:
    """Whether a piece ending at ``end`` and one starting at ``start`` are one bash word:
    nothing between them, where the grammar splits a word bash reads whole
    (`A=(x)y`). Line continuations are removed before parsing (#118), so none lies
    between the pieces of a word the walker reads."""
    return end == start


def _opening(source: bytes, node: tree_sitter.Node) -> int:
    """Where an expansion's or a substitution's `$` or backtick is. In double quotes the
    grammar puts the blanks before it into the node when nothing else is between it and the
    opening quote or the expansion before it (`"$a $(id)"`, #203), so the node's own start
    is not where it opens."""
    start = node.start_byte
    while start < node.end_byte and source[start] in b" \t\n\r\v\f":
        start += 1
    return start


def _reads_as_written(word: Word) -> bool:
    """Whether bash reads ``word`` as its text: it is literal, or only a removed line
    continuation keeps it from being so (`ec\\<newline>ho`, #55). The word itself stays
    non-literal; this is for checks that only need to know what it says."""
    return word.literal or lex_word(word.source)[1] == {"line continuation"}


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


def _bracket_redirects(node: tree_sitter.Node) -> list[tree_sitter.Node]:
    """The redirect-operator tokens inside a single-bracket test (``[ x > y ]``).
    tree-sitter-bash reads them as test operators; bash runs ``[`` as a command, so for
    bash they are redirections. ``[[ … ]]`` compares strings and is not affected."""
    if node.type != "test_command" or not node.children or node.children[0].type != "[":
        return []
    return [n for n in _iter_nodes(node) if not n.is_named and n.type in REDIRECT_OPERATORS]


# Quoted or escaped text that bash may later read as a variable reference (`printf -v`,
# `read`, `test -v`, `[[ -v ]]`, `let`, `local`, `declare -n`, `${!v}`): a subscript in
# it is evaluated, and a substitution there runs although the tree never parsed it
# (`printf -v 'a[$(id)0]' x`). Any such text is flagged, wherever it is; harmless text
# such as `echo 'a[$(x)]'` is flagged too, which fails closed.
_TEXT_KINDS = ("word", "raw_string", "string", "ansi_c_string", "concatenation")
_ANSI_C_ESCAPE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|([0-7]{1,3})|c(.)|(.))",
    re.S,
)
_ANSI_C_SIMPLE = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
                  "r": "\r", "t": "\t", "v": "\v"}


_SUBSTITUTION_TEXT = re.compile(r"\$\(|`|\$\{")


def _holds_substitution_text(value: Word | None) -> bool:
    """A value that holds a ``$`` or a backtick as text, not as an expansion: pieces
    joined later can spell a substitution (``x='a[$'; x+='(id)0]'``), and a ``$(`` split
    this way leaves the ``$`` in one of them. Harmless text such as ``x='$5'`` is flagged
    too, which fails closed."""
    return value is not None and _text_specials(value.source)


# What may follow `$` to start an expansion; any other `$` is plain text.
_EXPANSION_START = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_{([@*#?$!-'\"")


def _text_specials(source: str) -> bool:
    """Whether ``source`` yields a ``$`` or a backtick as plain text once bash removes
    the quoting: inside single quotes, escaped with a backslash, decoded from ``$'…'``,
    or a ``$`` that starts no expansion (``"a[$"``)."""
    i, n = 0, len(source)
    in_double = False
    while i < n:
        c = source[i]
        if c == "\\":
            if i + 1 < n and source[i + 1] in "$`":
                return True
            i += 2
            continue
        if not in_double and c == "'":
            end = source.find("'", i + 1)
            body = source[i + 1 :] if end < 0 else source[i + 1 : end]
            if "$" in body or "`" in body:
                return True
            i = n if end < 0 else end + 1
            continue
        if not in_double and c == "$" and source[i + 1 : i + 2] == "'":
            j = i + 2
            while j < n and source[j] != "'":
                j += 2 if source[j] == "\\" else 1
            decoded = _ansi_c(source[i + 2 : j])
            if "$" in decoded or "`" in decoded:
                return True
            i = j + 1
            continue
        if c == '"':
            in_double = not in_double
            i += 1
            continue
        if c == "$":
            after = source[i + 1 : i + 2]
            if not after or after not in _EXPANSION_START or (in_double and after in "'\""):
                return True
        i += 1
    return False


def _is_arithmetic(node: tree_sitter.Node) -> bool:
    if node.type in ("arithmetic_expansion", "c_style_for_statement"):
        return True
    return node.type == "compound_statement" and node.text.startswith(b"((")


def _ansi_c(body: str) -> str:
    """The text of a ``$'…'`` body, as bash decodes its escapes."""

    def one(m: re.Match) -> str:
        hex2, hex4, hex8, octal, control, other = m.groups()
        if octal is not None:
            return chr(int(octal, 8) & 0xFF)  # bash keeps the low byte (`\444` is `$`)
        for digits in (hex2, hex4, hex8):
            if digits is not None:
                code = int(digits, 16)
                return chr(code) if code < 0x110000 else ""
        if control is not None:
            return chr(ord(control) & 0x1F)
        return _ANSI_C_SIMPLE.get(other, other)

    # bash ends the string at its first NUL (`$'a\0b'` is `a`; also `\c@`).
    return _ANSI_C_ESCAPE.sub(one, body).split("\0", 1)[0]


def _decoded(node: tree_sitter.Node) -> str:
    """A text node as bash reads it after quote removal, ``$'…'`` escapes decoded. The
    patterns checked on it are ASCII, and a node may split an invalid UTF-8 sequence, so
    it decodes leniently."""
    if node.type == "ansi_c_string":
        return _ansi_c(node.text.decode("utf-8", "replace")[2:-1])
    if node.type == "concatenation":
        return "".join(_decoded(child) for child in node.children)
    return lex_word(node.text.decode("utf-8", "replace"))[0]


def _hides_subscript(text: str) -> bool:
    """Whether a `[` has a substitution anywhere after it, not only up to the next `]`:
    subscripts nest (`a[b[0]+$(id)]`). Only the first `[` counts, so this is one pass: a
    pattern that tries every `[` takes quadratic time on `[[[[…` (#173)."""
    bracket = text.find("[")
    return bracket >= 0 and _SUBSTITUTION_TEXT.search(text, bracket + 1) is not None


def _dollar_read_across_blank(node: tree_sitter.Node) -> bool:
    """Whether the grammar took a lone `$` and the word after a blank for one expansion
    (`<<<$ echo ran`, `>$ "x" ls`): bash ends the word at the `$`, which is text, so the
    next word is lost, the command name included (#143). In double quotes the blank ends
    no word, and the string is one word either way (`"$ a"`)."""
    if node.type not in ("simple_expansion", "translated_string") or len(node.children) < 2:
        return False
    if node.parent is not None and node.parent.type == "string":
        return False
    dollar, name = node.children[0], node.children[1]
    gap = node.text[dollar.end_byte - node.start_byte : name.start_byte - node.start_byte]
    return bool(gap.replace(b"\\\n", b""))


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
_IDENTIFIER = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*")


# Nodes a newline inside does not end the command line in: bash reads a quoted word or a
# substitution whole, and reads a here-doc body only at the next newline token (#74).
_ONE_LINE_KINDS = frozenset((
    "word", "string", "raw_string", "ansi_c_string", "translated_string", "concatenation",
    "simple_expansion", "expansion", "command_substitution", "process_substitution",
    "arithmetic_expansion",
))


def _in_comment(root: tree_sitter.Node, i: int) -> bool:
    """Whether byte ``i`` is in a comment (a backslash ending one escapes nothing)."""
    node = root.descendant_for_byte_range(i, i + 1)
    while node is not None:
        if node.type == "comment":
            return True
        node = node.parent
    return False


def _heredoc_start(redirect: tree_sitter.Node, source: bytes) -> int | None:
    """Where bash starts reading a here-doc's body: after the newline that ends the
    operator's command line (a here-doc before `|` or `&&` and a line break too). A
    newline inside a word or a substitution on that line (`: <<E "a⏎b"`), or escaped,
    does not end it."""
    root = redirect
    while root.parent is not None:
        root = root.parent
    for child in redirect.children:
        if child.type == "heredoc_start":
            newline = source.find(b"\n", child.end_byte)
            while newline >= 0:
                inside = root.descendant_for_byte_range(newline, newline + 1)
                word = None
                while inside is not None:
                    if (inside.type in _ONE_LINE_KINDS and inside.start_byte < newline
                            and inside.start_byte >= child.end_byte):
                        word = inside  # the outermost one after the operator
                    inside = inside.parent
                if word is not None:
                    newline = source.find(b"\n", max(word.end_byte, newline + 1))
                elif _escaped(source, newline) and not _in_comment(root, newline - 1):
                    newline = source.find(b"\n", newline + 1)
                else:
                    return newline + 1
            return None
    return None


def _misplaced_heredoc(redirect: tree_sitter.Node, source: bytes) -> str | None:
    """Why the grammar's here-doc body is not the one bash reads, or None. bash reads it
    from the line after the operator's (`cat <<E |` then a line break: the grammar takes
    the body for the next command) and ends it on the first line that is exactly the
    delimiter (not `E ` or ` E`)."""
    parts = {c.type: c for c in redirect.children}
    start = _heredoc_start(redirect, source)
    body, end = parts.get("heredoc_body"), parts.get("heredoc_end")
    if start is None or end is None:
        return None
    first = body.start_byte if body is not None else end.start_byte
    if first < start or source[start:first].strip(b" \t\n"):
        return "here-doc body the parser did not place where bash reads it"
    delimiter = lex_word(parts["heredoc_start"].text.decode("utf-8", "surrogatepass"))[0]
    lines = source[start : end.start_byte].decode("utf-8", "surrogatepass").split("\n")
    if (
        end.start_byte != start and source[end.start_byte - 1 : end.start_byte] != b"\n"
        or source[end.end_byte : end.end_byte + 1] not in (b"", b"\n")
        or end.text.decode("utf-8", "surrogatepass") != delimiter
        or delimiter in lines[:-1]
    ):
        return "here-doc delimiter line bash does not end the body on"
    return None


def untrusted_features(tree: tree_sitter.Tree, source: bytes) -> tuple[str, ...]:
    """Rule 1. The features that make the tree untrusted (empty means trusted)."""
    root = tree.root_node
    found: list[str] = []

    def note(feature: str) -> None:
        if feature not in found:
            found.append(feature)

    heredocs = []
    # Only a line with both can hold a `\"` bash drops in a double-quoted backtick.
    in_quotes = _double_quoted_backticks(root) if b"`" in source and b'\\"' in source else set()
    for node in _iter_nodes(root):
        if node.is_error or node.type == ERROR_KIND:
            note("syntax error")
        if node.is_missing:
            note("missing token")
        if node.type == "heredoc_start":
            text = node.text.decode("utf-8", "surrogatepass")
            if not (_PLAIN_DELIMITER.fullmatch(text) or _QUOTED_DELIMITER.fullmatch(text)):
                note("here-doc delimiter is not a plain or fully quoted word")
        if node.type == "heredoc_redirect":
            heredocs.append(node)
            misplaced = _misplaced_heredoc(node, source)
            if misplaced:
                note(misplaced)
        # tree-sitter-bash parses neither of these backtick forms; bash runs both
        # (nl-shell#213).
        body = _backtick_body(node)
        if body is not None:
            start, end = body
            if b"\\`" in source[start:end]:
                note("backtick substitution nested in a backtick substitution")
            escape = _BACKTICK_ESCAPE_QUOTED if node.id in in_quotes else _BACKTICK_ESCAPE
            if escape.search(source, start, end):
                # In backticks bash drops the backslash of `\$`, `\\` and `\<newline>` before
                # it parses the command, also inside single quotes there; the grammar
                # parses the text as written (`` `printf %s 'a\\b'` `` passes `a\b`, #122).
                # In double quotes `\"` loses its backslash too (`"`printf %s 'a\"b'`"`).
                note("backslash bash removes in a backtick substitution before parsing it")
            if re.search(rb"(?<!\\)`", source[start:end]):
                # An unescaped backtick cannot be inside one: the grammar merged two
                # (`` `id` `rm x` `` parses as one substitution running "id` `rm").
                note("backtick substitutions the parser merged into one")
        if node.type == "heredoc_body" and b"`" in node.text and not _quoted_heredoc(node):
            note("backtick in an unquoted here-doc body")
        if not node.is_named and node.type == "<<-":
            note("here-doc with <<-")
        if (node.type == "negated_command" and node.parent is not None
                and node.parent.type == "pipeline" and node.prev_sibling is not None):
            # bash takes `!` only where a pipeline starts: `a | ! b` is a syntax error.
            note("`!` after a pipe")
        if node.type == "word" and re.search(rb"(?<!\\)[ \t\n]", node.text):
            # An unquoted word cannot hold unescaped whitespace: the grammar read two
            # words as one (`inside [ ]` gives the single word "[ ]").
            note("word the parser read across whitespace")
        if _dollar_read_across_blank(node):
            note("lone `$` the parser joined to the word after it")
        if node.type in SIMPLE_KINDS and _joined_across_lines(node):
            note("command the parser continued across a line break")
        if _bracket_redirects(node):
            note("'<' or '>' inside [ ], which bash reads as a redirection")
        if node.type in ("file_redirect", "herestring_redirect") and _joined_across_lines(node):
            # `cat >` then a new line `y`: bash reports a syntax error at the newline; the
            # grammar takes `y` as the target.
            note("redirect the parser continued across a line break")
        if _is_bracket_test(node) and not (
            _metachar_or_edge(source, node.start_byte - 1)
            and _metachar_or_edge(source, node.end_byte)
        ):
            # `[ x ]1<&2`: bash reads `]1` as one word and `<&2` as a redirect of fd 0;
            # the grammar ends the test at `]` and gives the `1` to the redirect.
            note("word joined to the [ or ] of a [ ] test")
        if _bracket_operators(node):
            # `[ x || touch ]`: the grammar reads `||` as a test operator; bash ends the
            # command there and runs `touch ]`.
            note("operator inside [ ], which bash reads as ending the command")
        if node.type in _TEXT_KINDS and _hides_subscript(_decoded(node)):
            note("quoted text holding a subscript with a substitution bash may evaluate")
        if _is_arithmetic(node):
            # Inside `$(( ))`, `(( ))` and `for (( ))` bash expands quoted text again:
            # `$(( '$(id)0' ))` and `$'\x24(id)'` there run `id`.
            for inner in _iter_nodes(node):
                if inner.type in _TEXT_KINDS and _SUBSTITUTION_TEXT.search(_decoded(inner)):
                    note("quoted text in an arithmetic context holding a substitution")
                    break
        if node.type == "command" and _is_coproc(node):
            # `coproc cmd` runs cmd in a subshell whose stdin and stdout are pipes to the
            # shell; the grammar reads `coproc` as the command word and misparses
            # `coproc NAME { …; }`, so no fact about it holds (#26).
            note("coproc, whose command runs in a subshell the walker does not model")
        if node.type == "for_statement":  # also `select`, which the grammar parses so
            target = node.child_by_field_name("variable")
            name = target.text.decode("utf-8", "replace") if target is not None else ""
            if name in CODE_VARIABLES:
                # `for PS4 in '$(id)'; do set -x; :; done` sets PS4 to each value.
                note("a variable bash runs as code (PS4, PROMPT_COMMAND, …) is set")
            if name in MODE_VARIABLES:
                note("a shell option that changes how bash reads the line is set")
            if name in FD_VARIABLES:
                note("BASH_XTRACEFD, which can close the shell's stdin, is set")
        if node.type == "expansion":
            # `${PS4:='$(id)'}` and `${POSIXLY_CORRECT:=1}` assign the variable.
            assigned = _DEFAULT_ASSIGNMENT.match(
                source[_opening(source, node) : node.end_byte].decode("utf-8", "replace")
            )
            if assigned and assigned.group(1) in CODE_VARIABLES:
                note("a variable bash runs as code (PS4, PROMPT_COMMAND, …) is set")
            if assigned and assigned.group(1) in MODE_VARIABLES:
                note("a shell option that changes how bash reads the line is set")
            if assigned and assigned.group(1) in FD_VARIABLES:
                note("BASH_XTRACEFD, which can close the shell's stdin, is set")
        if node.type == "expansion" and node.text.endswith(b"@P}"):
            # `${v@P}` expands v's value as a prompt, which runs `$(…)` in it; the value
            # is only known at run time.
            note("${…@P} prompt expansion, which runs the value's substitutions")
        if node.type == "subscript":
            # The whole index, whose quoted pieces are separate nodes (`a['$(id)0']=1`).
            index = node.child_by_field_name("index")
            if index is not None and _hides_subscript("[" + _decoded(index)):
                note("quoted text holding a subscript with a substitution bash may evaluate")
        if node.type == "variable_assignment":
            # The grammar takes any word characters as the name (`сurl=1 ls`, `1a=1 ls`);
            # bash makes the word an assignment only when the name is an identifier, and
            # otherwise runs it as the command. For a non-ASCII name that depends on the
            # locale: in a single-byte one (CP1251) the bytes of `сurl` are letters.
            name = node.child_by_field_name("name")
            if name is not None and name.type == "subscript":
                name = name.child_by_field_name("name") or name
            if name is None or not _IDENTIFIER.fullmatch(name.text):
                note("assignment to a name that is not a bash identifier")
    if _kept_quotes(root):
        # `"${X:-'$(id)'}"`: in double quotes bash keeps the single quotes of a default
        # word as text and expands what they hold; the grammar reads them as quoting,
        # so the substitution or write in them is not a node.
        note("single quotes in a double-quoted ${name:-word}, which bash expands")
    single, quoted = _masks(root, len(source))
    # Text bash does not expand beyond single quotes: comments, quoted here-doc bodies and
    # here-doc delimiters (only quotes are removed from them). All of these are nodes.
    unexpanded = bytearray(single)
    expansions = set()
    opened = set()  # where a substitution the parser did read starts, or its backtick ends
    for node in _iter_nodes(root):
        if node.type in ("regex", "word", "extglob_pattern") and any(
            not _escaped(node.text, m.start()) for m in re.finditer(rb"[<>]\(", node.text)
        ):
            note(UNREAD_EXPANSION)  # `${x#<(id)}`
        if node.type in ("command_substitution", "arithmetic_expansion"):
            opened.update((_opening(source, node), node.end_byte - 1))
        if node.type == "expansion":
            expansions.add(_opening(source, node))
        elif node.type in ("comment", "heredoc_start", "heredoc_end") or (
            node.type == "heredoc_body" and _quoted_heredoc(node)
        ):
            width = node.end_byte - node.start_byte
            unexpanded[node.start_byte : node.end_byte] = b"\x01" * width
    unread = "${name:=word} the parser did not read as an expansion"
    lines: dict[int, int] = {}
    for start, _ in _heredoc_runs(source):
        if quoted[start] or _escaped(source, start):
            continue
        if source[start + 2 : start + 3] == b"-":
            note("here-doc with <<-")
        line = source.count(b"\n", 0, start)
        lines[line] = lines.get(line, 0) + 1
    if any(count > 1 for count in lines.values()):
        note("more than one here-doc on one line")
    if sum(lines.values()) != len(heredocs):
        note("here-doc the parser did not place")
    for i in range(len(source) - 1):
        pair = source[i : i + 2]
        if (
            (pair in (b"$(", b"$[") or pair[:1] == b"`" or pair == b"${" and i not in expansions)
            and i not in opened
            and not unexpanded[i]
            and not _escaped(source, i)
            and not (pair == b"${" and _PLAIN_EXPANSION.match(source, i))
        ):
            # `${x#$(id)}`, `[[ a =~ ${x:Y} ]]`: the grammar reads a pattern or regex as
            # text, so the command or the arithmetic in it is in no node, and bash runs it (#165).
            note(UNREAD_EXPANSION)
        if pair == b"\\\n" and not single[i]:
            note("backslash-newline")
        elif pair[1:] == b"(" and pair[:1] in (b"?", b"*", b"+", b"@", b"!"):
            if not quoted[i] and not _escaped(source, i):
                note("extglob pattern")
        elif pair == b"${" and not single[i]:
            offset = _SPECIAL_SUBSTRING.match(source, i)
            if (
                offset
                and not unexpanded[i]
                and not _escaped(source, i)
                and not _pure(offset.group(1).decode("utf-8", "replace"))
            ):
                # `${#:X}`, `${!:X}`: a substring of `$#` or `$!`, whose offset is
                # arithmetic. The grammar has no node for it, so the arithmetic rule, which
                # reads nodes, does not see it (#17).
                note(UNPROVEN_ARITHMETIC)
            if source[i + 2 : i + 3] in (b" ", b"\t", b"\n", b"|"):
                note("bash 5.3 ${ } substitution")
            elif (
                unread not in found
                and i not in expansions
                and not unexpanded[i]
                and not _escaped(source, i)
                and _UNPARSED_WRITE.match(source, i)
            ):
                # `[[ a =~ ${X:=y} ]]`: the grammar reads the regex as text, bash expands
                # it and assigns X; the walk only sees writes in expansion nodes (#90).
                # One coarse rule, with no copy of bash's quoting (#119): a `${name` with
                # a subscript or an assignment operator after it may write. Quoting that
                # hides it (`'${A:=y}'` in a regex, `$${A:=y}`) is not read, so such a
                # line is untrusted too, which fails closed.
                note(unread)
    return tuple(found)


# --- Rule 2: the walk ----------------------------------------------------------------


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
        return self.source[node.start_byte : node.end_byte].decode("utf-8", "surrogatepass")

    def span(self, start: int, end: int) -> str:
        """The text from ``start`` to ``end`` as written: with the line continuations
        removed inside it put back (`al\\<newline>pha`), so ``make_word`` reads it as bash
        does and its parts join to the source."""
        if not self.removed:
            return self.source[start:end].decode("utf-8", "surrogatepass")
        return self.written[self.position(start) : self.position(end, True)].decode(
            "utf-8", "surrogatepass"
        )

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
            return i, source[i:start].decode("utf-8", "surrogatepass")
        while i > 0 and source[i - 1] not in b" \t\n;&|()<>":
            i -= 1
        if i == start:
            return None
        return i, source[i:start].decode("utf-8", "surrogatepass")

    def note_descriptor_word(self, start: int, end: int) -> None:
        """Remember the word at ``start``-``end``, which the tree shows whole, if it is a
        `{name}` descriptor of a redirect that starts at ``end``."""
        text = self.source[start:end].decode("utf-8", "surrogatepass")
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


def _stdin_after(record: Redirect, stdin: Stdin) -> Stdin:
    if record.kind in ("heredoc_redirect", "herestring_redirect"):
        if record.descriptor in (None, "0"):
            return record.feed or UNKNOWN
        if record.descriptor in LOW_FD:
            return stdin
        return UNKNOWN
    if record.descriptor is not None and not record.descriptor.isdigit():
        return UNKNOWN
    if record.descriptor is None:
        fd = "0" if record.operator in INPUT_OPERATORS or record.operator == "<>" else "1"
    else:
        fd = record.descriptor.lstrip("0") or "0"
    if record.operator in (">&", "<&") and record.target is not None:
        target = record.target
        if not target.literal or re.fullmatch(r"0+-", target.text):
            # `3<&0-` moves fd 0 away and closes it; a target the walker cannot read
            # may do the same.
            return UNKNOWN
    if fd != "0":
        return stdin
    # `<path`: the path may name any descriptor at run time (a symlink to /dev/stdin
    # reads the pipe), so it proves no stdin.
    return UNKNOWN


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


# The nodes a `[ … ]` test is built of: expressions the walker looks through, and the
# word-level nodes and operator tokens whose text is one of the command's words.
_TEST_EXPRESSIONS = ("unary_expression", "binary_expression", "parenthesized_expression")
_TEST_WORDS = (
    "word", "string", "raw_string", "concatenation", "simple_expansion", "expansion",
    "command_substitution", "process_substitution", "ansi_c_string", "translated_string",
    "number", "test_operator", "arithmetic_expansion",
)


def _is_bracket_test(node: tree_sitter.Node) -> bool:
    """A single-bracket test, `[ … ]`, which bash runs as the command `[`."""
    return node.type == "test_command" and bool(node.children) and node.children[0].type == "["


# `<` and `>` inside `[ … ]` are redirections, handled by `_bracket_redirects`.
_REDIRECT_BYTES = frozenset(b"<>")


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


def _unescaped_metachar(text: bytes, allowed: frozenset = frozenset()) -> bool:
    """Whether ``text`` holds an unescaped metacharacter not in ``allowed``."""
    return any(c in _METACHARS and c not in allowed and not _escaped(text, i)
               for i, c in enumerate(text))


def _bracket_operators(node: tree_sitter.Node) -> list[tree_sitter.Node]:
    """The tokens of a single-bracket test, outside its words, that bash reads as shell
    syntax rather than as part of a word: any token holding a metacharacter (`||`, `&&`,
    `|`, `&`, `(`), which ends the command or is an error, so the grammar's reading is
    wrong. Word pieces the grammar gives as tokens (`~`, `-`, `!`, `=`) are not listed, nor
    a `<`/`>`, which is a redirection (`_bracket_redirects`)."""
    if not _is_bracket_test(node):
        return []
    found: list[tree_sitter.Node] = []
    stack = [node]  # iterative: deep nesting must reach Rule 5, not the Python stack
    while stack:
        for child in stack.pop().children:
            if not child.is_named:
                if _unescaped_metachar(child.text, _REDIRECT_BYTES) or (
                    child.type not in REDIRECT_OPERATORS and set(child.text) & _REDIRECT_BYTES
                ):
                    found.append(child)
            elif child.type in _TEST_EXPRESSIONS:
                stack.append(child)
    return found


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
        if words and _touch(source, words[-1][1], start):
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
        if (groups and _touch(walker.source, groups[-1][1], node.start_byte)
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
                piece.text.decode("utf-8", "surrogatepass"),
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
                piece.text.decode("utf-8", "surrogatepass")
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


def _unquoted_any(text: str, chars: str) -> bool:
    """Whether ``text`` holds one of ``chars`` outside quotes and not escaped."""
    i, quote = 0, ""
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c in chars:
            return True
        i += 1
    return False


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


UNREAD_EXPANSION = "expansion in text the parser did not read"
# A `${…}` that evaluates nothing itself: a name or a special parameter, an index that is a
# number, `@` or `*`, then the end or an operator that takes a word or a pattern. What that
# word holds is scanned on its own.
_PLAIN_EXPANSION = re.compile(
    rb"\$\{#?(?:[A-Za-z_][A-Za-z0-9_]*(?:\[(?:[0-9]+|[@*])\])?|[0-9]+|[@*#?$!-])"
    rb"(?:[}#%/^,]|:?[-+?])"
)


def _expansion(walker: Walker, node, ctx: Ctx, depth: int, bound: tuple = ()) -> None:
    """`${…}`: the variable it assigns if it is `${name=word}` or `${name:=word}`."""
    written = _expansion_target(walker.source, node)
    if written == INDIRECT:
        walker.note_untrusted("${!name:=word}, which assigns a variable the walker cannot name")
    elif written is not None:
        walker.layer.assignments.append(Assignment(name=written, value=None, role="default"))
    _children(walker, node, ctx, depth, bound)


INDIRECT = "!"  # an assignment through a name the walker cannot read (`${!x:=y}`)
# Text the grammar did not parse as an expansion that may write a variable: `${`, an
# optional `!`, a parameter, then a subscript or `=` / `:=` (#90, #119).
_UNPARSED_WRITE = re.compile(rb"\$\{!?(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-])(?:\[|:?=)")
# A substring of `$#` or `$!`, up to the first `}`. `:-`, `:=`, `:?` and `:+` are other
# operators.
_SPECIAL_SUBSTRING = re.compile(rb"\$\{[#!]:(?![-=?+])([^}]*)")
_MAY_ASSIGN = re.compile(
    rb"\$\{(?:!(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-])|[A-Za-z_][A-Za-z0-9_]*)(?:\[|:?=)"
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
    return name.text.decode("utf-8", "surrogatepass")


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
        while k < len(pieces_after) and _touch(walker.source, end, pieces_after[k].start_byte):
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
                while j < len(ordered) and _touch(
                    walker.source, ordered[j - 1].end_byte, ordered[j].start_byte
                ):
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
            if operands and _touch(walker.source, operands[-1][-1].end_byte, child.start_byte):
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
        if groups and _touch(walker.source, groups[-1][1], child.start_byte):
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


_DECLARED = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\[[^\]]*\])?\+?=(.*)", re.S)
_NUMBER_SUBSCRIPT = re.compile(r"\[[0-9]+\]")
_SUBSCRIPTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[.*\])", re.S)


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


_NUMBER_DESCRIPTOR = re.compile(r"[0-9]+")
# bash's `{varname}` redirect: an identifier, optionally with one non-empty subscript.
_NAMED_DESCRIPTOR = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]+\])?\}")


def _is_descriptor_token(text: str) -> bool:
    """Whether a token written right before a redirect operator is its descriptor, as
    bash reads it: ASCII digits (``0>&-``) or ``{name}`` / ``{name[subscript]}``
    (``{fd}>x``, ``{a[0]}>&-``). Anything else is an ordinary word, as in bash:
    ``echo secret>out`` keeps ``secret``, ``rm ١>x`` keeps ``١`` (not an ASCII digit) and
    ``rm {a,b}>x`` keeps ``{a,b}`` (brace expansion), all as arguments."""
    if _NUMBER_DESCRIPTOR.fullmatch(text):
        # bash 5.3 reads a number past INT_MAX as a word (`echo y 2147483648>&2` prints
        # `y 2147483648`), #82.
        # Compared as digits: `int()` refuses a string of more than 4,300 digits, which
        # fits in the input cap.
        digits = text.lstrip("0") or "0"
        return len(digits) < 10 or (len(digits) == 10 and digits <= "2147483647")
    return bool(_NAMED_DESCRIPTOR.fullmatch(text))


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
            source[a:b].decode("utf-8", "surrogatepass")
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
        if spans and _touch(walker.source, spans[-1][1], t.start_byte):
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


def _moves_stdin(record: Redirect) -> bool:
    """Whether a redirect may move descriptor 0 to another one (`3<&0-`, `3>&$x-`)."""
    target = record.target
    if record.operator not in (">&", "<&") or target is None:
        return False
    return re.fullmatch(r"0+-", target.text) is not None if target.literal else (
        target.source.endswith("-")
    )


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
                if arguments and _touch(walker.source, arguments[-1][1], child.start_byte):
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


# Where a backslash-newline stays text, or where the first tree may not show what bash
# keeps (proposal 0002): with a continuation in one, the line is walked as written.
_KEPT_SPANS = frozenset((
    "raw_string", "ansi_c_string", "comment", "heredoc_body", "heredoc_start", "heredoc_end",
))
UNREMOVED = "backslash-newline the walker could not remove"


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
    root: tree_sitter.Node, at: list[int], removed: bool = False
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
    for node in _iter_nodes(root):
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
    if at and _kept_quotes(root):
        unclear = True
    return kept, unclear


def _in_quoted_heredoc(root: tree_sitter.Node, source: bytes, at: list[int]) -> bool:
    """Whether a continuation at ``at`` lies in the lines bash reads as the body of a
    here-doc with a quoted delimiter, where it is text. The grammar's body node may start
    after one the body begins with (`cat <<'E'`, then `\\` alone on a line), which it takes
    for a word of the command line, so the lines are taken from the source (#131)."""
    for node in _iter_nodes(root):
        if node.type != "heredoc_redirect" or not any(
            c.type == "heredoc_start" and any(q in c.text for q in (b"'", b'"', b"\\"))
            for c in node.children
        ):
            continue
        start = _heredoc_start(node, source)
        if start is not None:
            k = bisect.bisect_left(at, start)
            if k < len(at) and at[k] < node.end_byte:
                return True
    return False


def _normalized(
    tree: tree_sitter.Tree, data: bytes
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
    kept, unclear = _continuation_in(tree.root_node, at)
    if unclear:
        return UNREMOVED
    if kept or _in_quoted_heredoc(tree.root_node, data, at):
        return None
    pieces, last = [], 0
    for i in at:
        pieces.append(data[last:i])
        last = i + 2
    pieces.append(data[last:])
    text = b"".join(pieces)
    removed = [i - 2 * k for k, i in enumerate(at)]
    joined = parse_source(text)
    kept, unclear = _continuation_in(joined.root_node, removed, removed=True)
    heredocs = [sum(1 for n in _iter_nodes(t.root_node) if n.type == "heredoc_redirect")
                for t in (tree, joined)]
    if kept or unclear or heredocs[0] != heredocs[1]:
        return UNREMOVED
    return joined, text, removed


def _refuse_deep(tree: tree_sitter.Tree, max_depth: int) -> None:
    """Raise ``ParseRefused`` when named nodes nest deeper than ``max_depth``, in one pass.
    The walk visits every named node of the tree it walks at this depth or a greater one, so
    for that tree this refuses nothing the walk would accept. The tree as written is checked
    too, since it is scanned as well: it can be deeper than the tree with the continuations
    removed (`a\\<newline>b=1`), and the line is then refused."""
    stack = [(tree.root_node, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise ParseRefused("nesting too deep")
        stack.extend((child, depth + 1) for child in node.named_children)


def walk(source: str, limits: Limits = DEFAULT_LIMITS) -> Walk:
    """Parse and walk ``source``. Raises ``ParseRefused`` when a fact cannot be proven
    (Rule 2) or a limit is exceeded (Rule 5); the size cap is checked before parsing."""
    refused = ParseRefused(f"input over {limits.max_input_bytes // 1024} KiB")
    # Every character is at least one byte: refuse an oversized string before encoding
    # it, so a huge input costs no allocation.
    if len(source) > limits.max_input_bytes:
        raise refused
    data = source.encode("utf-8", "surrogatepass")
    if len(data) > limits.max_input_bytes:
        raise refused
    tree = parse_source(data)
    # Before any scan of the tree: the scans run outside the work budget, and several do
    # work at each level for all that is inside it (#173).
    _refuse_deep(tree, limits.max_depth)
    # The scan runs on the line as written on every path, so removing continuations never
    # drops a reason (proposal 0002).
    found = untrusted_features(tree, data)
    normalized = _normalized(tree, data)
    if isinstance(normalized, tuple):
        tree, text, removed = normalized
        _refuse_deep(tree, limits.max_depth)
        found += tuple(r for r in untrusted_features(tree, text) if r not in found)
        layer = Walk(untrusted=found)
        walker = Walker(text, layer, limits, written=data, removed=removed)
    else:
        if normalized == UNREMOVED and UNREMOVED not in found:
            found += (UNREMOVED,)
        layer = Walk(untrusted=found)
        walker = Walker(data, layer, limits)
    walker.visit(tree.root_node, Ctx(stdin=TERMINAL, shell=walker.new_shell(None)), 0)
    _check_walk(tree, walker)
    # A line continuation outside single quotes (`OPT\<newline>IND=$X`): bash joins the
    # pieces into a name the arithmetic checks would match, so they cannot rule it out.
    if "backslash-newline" in layer.untrusted or _unproven_arithmetic(
        tree.root_node, walker.source
    ):
        walker.note_untrusted(UNPROVEN_ARITHMETIC)
    if any(_holds_substitution_text(a.value) for a in layer.assignments):
        # A quoted value that spells a substitution: bash may evaluate it later, also
        # once pieces are joined (`x='a['; x+='$(id)]'; : $((x))`).
        walker.note_untrusted("assigned text holding a substitution bash may evaluate")
    if any(a.name in CODE_VARIABLES for a in layer.assignments) or _may_write(
        layer, _NAMES_CODE_VARIABLE
    ):
        # bash runs these variables' values as code later (`PS4='$(id)'; set -x; :`),
        # however they are set (`printf -v PS4`, `read PS4`, `declare`); the walker sees
        # no command for it.
        walker.note_untrusted("a variable bash runs as code (PS4, PROMPT_COMMAND, …) is set")
    if (
        any(a.name in MODE_VARIABLES for a in layer.assignments)
        or _may_write(layer, _NAMES_MODE_VARIABLE)
        # `{POSIXLY_CORRECT}>/dev/null` assigns the descriptor number to the name.
        or any(
            r.descriptor is not None
            and _NAMES_MODE_VARIABLE.match(r.descriptor.strip("{}"))
            for r in layer.redirects
        )
        or any(_changes_line_reading(i) for i in layer.invocations)
    ):
        # History expansion, POSIX mode, `keyword` and `interactive_comments` change how
        # bash reads and runs the commands after the one that sets them (`set -H` on one
        # line, `!!` on the next); the facts assume them at their defaults (§3.2).
        walker.note_untrusted("a shell option that changes how bash reads the line is set")
    elif _unseen_code_runs_first(layer.invocations, walker.spans):
        # Code the walker does not see (`eval 'set -o posix'`, a trap, a sourced file, a
        # command word it cannot read) may set one of those options before the others run.
        walker.note_untrusted("shell code the walker does not see may change how bash reads the line")
    if (
        any(a.name in FD_VARIABLES for a in layer.assignments)
        or _may_write(layer, _NAMES_FD_VARIABLE)
        or any(
            r.descriptor is not None and _NAMES_FD_VARIABLE.match(r.descriptor.strip("{}"))
            for r in layer.redirects
        )
    ):
        # Any write or `unset` (`unset BASH_XTRACEFD`, `read BASH_XTRACEFD`,
        # `{BASH_XTRACEFD}>f`) may close a descriptor, stdin included, that the facts
        # still report as open.
        walker.note_untrusted("BASH_XTRACEFD, which can close the shell's stdin, is set")
    if any(_rebinds_names(i) for i in layer.invocations):
        # `enable -n command` makes a later `command x` run a `command` program from PATH,
        # like `hash -p`.
        walker.note_untrusted("enable with a builtin name, which changes what a command name runs")
    if any(
        i.kind == "command" and not i.assignments and i.words and i.words[0].source == "]]"
        and i.time_reserved  # after a leading redirect (`</x ]]`) it is a command name
        for i in layer.invocations
    ):
        # bash reads an unquoted `]]` in command position as the reserved word, so
        # `true && ]]` is a syntax error; the grammar takes it for a command name (#82).
        walker.note_untrusted("]] as a command name, a reserved word in bash")
    if any(i.kind == "command" and _reserved_command(i) for i in layer.invocations):
        # `! ! git push`, `time ! git push`, `time if a; then b; fi`: the grammar takes the
        # reserved word for the command and the real command for its arguments (#167).
        walker.note_untrusted("reserved word the parser took for a command name")
    if any(_may_set_nocasematch(i) for i in layer.invocations):
        # With nocasematch a pattern matches its text in any case (`[[ A == "a" ]]`). It
        # changes no other fact, so the tree stays trusted (ADR-0010 covers reading).
        layer.construct_words = [
            replace(c, word=replace(c.word, literal=False)) if c.role in _PATTERN_ROLES else c
            for c in layer.construct_words
        ]
    if walker.operands:
        # Words after a redirect target with no simple command to take them
        # (`{ cat; } <a b`, a syntax error in bash): the tree is not bash's.
        walker.note_untrusted("words after a redirect target with no command to take them")
    if layer.untrusted:
        # No stdin fact from a tree the walker does not trust.
        layer.invocations = [replace(i, stdin=UNKNOWN) for i in layer.invocations]
    elif any(_runs_unseen_code(i) for i in layer.invocations) or any(
        s.in_function and s.changed_from is not None for s in walker.shells
    ):
        # Code the walker does not see (`eval`, a trap, `"$cmd"`), or an `exec` (or `3<&0-`) in a
        # function body, which takes effect wherever the function is called, may change the shell's
        # own stdin before any command: none is proven.
        layer.invocations = [replace(i, stdin=UNKNOWN) for i in layer.invocations]
    else:
        _forget_changed_stdin(walker)
    layer.work = walker.work
    return layer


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


DECLARATION_BUILTINS = ("declare", "typeset", "local", "export", "readonly")
NAMEREF_BUILTINS = ("declare", "typeset", "local")  # `-n` makes a nameref (export -n does not)
# Variables whose value bash later runs or expands as code: the prompts (an interactive
# shell expands PS0-PS2 and runs PROMPT_COMMAND; `set -x` expands PS4), the startup
# files a child shell sources, the mail message and the `fc` editor.
CODE_VARIABLES = (
    "PS0", "PS1", "PS2", "PS3", "PS4", "PROMPT_COMMAND", "BASH_ENV", "ENV",
    "MAILPATH",  # an interactive shell command-expands its `?message` on new mail
    "FCEDIT",  # `fc` runs it as the editor
    "BASH_ALIASES",  # defines aliases, like `alias`
    "BASH_CMDS",  # maps a command name to the file bash runs for it, like `hash -p`
)
# Variables whose value changes how bash reads or runs the line: POSIX mode, the
# compatibility level, the `set -o` / `shopt` options themselves, and the history
# expansion characters.
MODE_VARIABLES = ("POSIXLY_CORRECT", "BASH_COMPAT", "SHELLOPTS", "BASHOPTS", "histchars")
_NAMES_MODE_VARIABLE = re.compile(
    r"(?:-[A-Za-z]*)?(?:" + "|".join(MODE_VARIABLES) + r")(?:\[.*\])?(?:\+?=.*)?$", re.S
)
# Variables whose write or `unset` changes the shell's own descriptors: unsetting
# BASH_XTRACEFD closes the descriptor it names, also 0 (`BASH_XTRACEFD=0; unset
# BASH_XTRACEFD; read x` reads from a closed stdin).
FD_VARIABLES = ("BASH_XTRACEFD",)
_NAMES_FD_VARIABLE = re.compile(
    r"(?:-[A-Za-z]*)?(?:" + "|".join(FD_VARIABLES) + r")(?:\[.*\])?(?:\+?=.*)?$", re.S
)
_NAMES_CODE_VARIABLE = re.compile(
    # Also attached to any options (`printf -vPS4`, `read -aPS4`).
    r"(?:-[A-Za-z]*)?(?:" + "|".join(CODE_VARIABLES) + r")(?:\[.*\])?(?:\+?=.*)?$", re.S
)


# Every builtin of bash 5.1-5.3 (`compgen -b`), and those of them that write no variable
# their operands name. One that is in neither place is taken for a program, so a bash
# version that adds a builtin needs a look at this list.
_BUILTINS = frozenset(
    (".", ":", "[", "alias", "bg", "bind", "break", "builtin", "caller", "cd", "command",
     "compgen", "complete", "compopt", "continue", "declare", "dirs", "disown", "echo",
     "enable", "eval", "exec", "exit", "export", "false", "fc", "fg", "getopts", "hash",
     "help", "history", "jobs", "kill", "let", "local", "logout", "mapfile", "popd",
     "printf", "pushd", "pwd", "read", "readarray", "readonly", "return", "set", "shift",
     "shopt", "source", "suspend", "test", "times", "trap", "true", "type", "typeset",
     "ulimit", "umask", "unalias", "unset", "wait")
)
_WRITES_NO_OPERAND = frozenset((":", "[", "cd", "echo", "false", "pwd", "test", "true", "type"))
# The grammar leaves some reserved words as the command word (`! ! read x`, `time ! read x`).
_RESERVED_WORDS = frozenset(
    ("!", "[[", "]]", "{", "}", "case", "coproc", "do", "done", "elif", "else", "esac", "fi",
     "for", "function", "if", "in", "select", "then", "time", "until", "while")
)
_MAY_WRITE = (_BUILTINS - _WRITES_NO_OPERAND) | _RESERVED_WORDS


def _runs_a_program(words: list[Word], head: int) -> bool:
    """Whether the command word at ``head`` surely names a program or a function: not when
    it or a later word is a builtin that may write or a reserved word, since the command bash runs
    may then be a later word."""
    return words[head].text not in _BUILTINS and not any(
        w.text in _MAY_WRITE for w in words[head:]
    )


def _may_write(layer: Walk, names: re.Pattern) -> bool:
    """Whether a command of the line may write a variable ``names`` matches, given by name
    (`read PS4`, `declare PS4=x`, `unset PS4`). A word that only spells the name writes
    nothing (`echo PS4`, `x=PS4`, #39); where the walker cannot tell, any word counts."""
    if any(_runs_unseen_code(i) or _expands_for_a_writer(i) for i in layer.invocations):
        # `x=PS4; eval "read $x"`: the write is in code the walker does not see.
        return any(names.match(w.text) for w in layer.words)
    return any(_invocation_may_write(i, names) for i in layer.invocations)


def _expands_for_a_writer(invocation: Invocation) -> bool:
    """Whether bash expands an operand of a builtin that may write a variable. Such a word
    may give the name (`x=PS4; … "$x"`) or any number of words, which moves the others:
    `read -p $x -p PS4` writes PS4 when `$x` is empty."""
    words = list(invocation.words)
    head = _builtin_head(words, invocation.time_reserved)
    if head is None:
        return any(not w.literal for w in words)
    if words[head].text in _WRITES_NO_OPERAND or _runs_a_program(words, head):
        return False
    return any(not w.literal for w in words[head + 1 :])


def _invocation_may_write(invocation: Invocation, names: re.Pattern) -> bool:
    words = list(invocation.words)
    if not any(names.match(w.text) for w in words):
        return False
    head = _builtin_head(words, invocation.time_reserved)
    if head is None or any(names.match(w.text) for w in words[: head + 1]):
        return True  # `time PS4=x ls`
    command, operands = words[head].text, words[head + 1 :]
    if command in _WRITES_NO_OPERAND:
        return False
    if command in _VARIABLE_WRITERS:
        written, unread = _destinations(command, [(w.text, w.literal) for w in operands])
        return unread or any(names.match(name) for name in written)
    if not _runs_a_program(words, head):
        return True
    # A program, or a function whose own commands are judged where they are. Neither writes
    # a variable of this shell by its name, but `env BASH_ENV=x bash` sets it for a child.
    return any(names.match(w.text) and "=" in w.text for w in operands)


def _builtin_head(words: list[Word], time_reserved: bool = True) -> int | None:
    """The index of the literal word bash runs as the command, after any ``command`` /
    ``builtin`` prefixes and their options; None when that word is not literal."""
    i = _skip_prefixes(words, time_reserved)
    if i is None or i == UNREADABLE or i >= len(words) or not _reads_as_written(words[i]):
        return None  # `expo\<newline>rt` is read as written (#55)
    if not words[i].source:
        return None
    return i


UNREADABLE = -1


_ASSIGNMENT_WORD = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\])?\+?=")
# A word bash reads as an assignment before the command: an identifier, written as it
# is (no quote or escape in it), then an optional subscript and `=` or `+=`. A `]` in the
# subscript's quotes does not close it (`B['key]=value']` is a command name, #124).
_PREFIX_ASSIGNMENT = re.compile(
    r"""[A-Za-z_][A-Za-z0-9_]*(?:\[(?:'[^']*'|"[^"\\]*"|[^\]'"\\])*\])?\+?=""", re.ASCII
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


# How a word that bash may read as an assignment starts. A subscript is not followed to its
# end, so a command name such as `a[1]` matches too, which fails closed.
_MAY_BE_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(?:\[|\+?=)")


def _assigns_after_time(words: list[Word], time_reserved: bool) -> bool:
    """Whether an assignment follows the reserved `time` (`time PATH=/tmp git`): the
    grammar parses it as a word, so it is in no ``Assignment``."""
    i = 0
    while time_reserved and i < len(words) and words[i].source == "time":
        i += 1
        if i < len(words) and words[i].source == "-p":
            i += 1
        if i < len(words) and words[i].source == "--":
            i += 1
        if i < len(words) and _ASSIGNMENT_WORD.match(words[i].source):
            return True
    return False


def _time_reserved(node: tree_sitter.Node) -> bool:
    """Whether a leading `time` in this command node is bash's reserved word: only when
    nothing (an assignment, a redirect) comes before it."""
    for child in node.children:
        if child.type == "variable_assignment" or child.type in REDIRECT_KINDS:
            return False
        if child.type in ("command_name", "word"):
            return True
    return True


# The reserved words bash knows where a command starts, but `time`, which the walker reads.
# `in` is one only inside `for`, `select` and `case`.
_COMMAND_KEYWORDS = frozenset(
    ("!", "[[", "]]", "{", "}", "case", "coproc", "do", "done", "elif", "else", "esac", "fi",
     "for", "function", "if", "select", "then", "until", "while")
)


def _reserved_command(invocation: Invocation) -> bool:
    """Whether the command word, after a reserved `time` and its options, is a reserved
    word of bash. It must be unquoted, with no assignment or redirect before it."""
    if not invocation.time_reserved:
        return False
    words, i = invocation.words, 0
    while i < len(words) and words[i].source == "time":
        i += 1
        if i < len(words) and words[i].source == "-p":
            i += 1
        if i < len(words) and words[i].source == "--":
            i += 1
    return i < len(words) and words[i].source in _COMMAND_KEYWORDS


def _skip_prefixes(words: list[Word], time_reserved: bool = True) -> int | None:
    """The index after any ``command`` / ``builtin`` prefixes and their options; None when
    a prefix only looks a command up (``command -v``/``-V`` runs nothing); ``UNREADABLE``
    when a prefix has an option the walker cannot read (``command "-$o" exec <x`` may run
    ``exec``)."""
    i = 0
    # `time` is a reserved word only as the first word, unquoted; after `command` or
    # `builtin` it is the external program, which runs what follows in a child process.
    while time_reserved and i < len(words) and words[i].source == "time":
        i += 1  # `time time exec …`: each leading `time` is the reserved word
        # Its option is a word as written, once: `time "-p" git` and `time -p -p git` run `-p`.
        if i < len(words) and words[i].source == "-p":
            i += 1
        if i < len(words) and words[i].source == "--":
            i += 1  # `time -- eval …`
        # Assignments may follow, before the command (`time X=1 export …`); the grammar
        # parses them as words. A `time` after one is the external program.
        while i < len(words) and _ASSIGNMENT_WORD.match(words[i].source):
            i += 1
            time_reserved = False
    while i < len(words) and words[i].literal and words[i].text in BUILTIN_PREFIXES:
        prefix = words[i].text
        i += 1
        while i < len(words) and words[i].text.startswith("-"):
            option = words[i]
            if not option.literal:
                return UNREADABLE
            if option.text == "--":
                i += 1
                break
            if prefix == "command" and ("v" in option.text or "V" in option.text):
                return None
            i += 1
    return i


def command_head(invocation: Invocation) -> Word | None:
    """The command word, with ``command`` and ``builtin`` in front looked through; None
    when there is no command word."""
    words = list(invocation.words)
    i = _skip_prefixes(words, invocation.time_reserved)
    if i == UNREADABLE:
        # An option the walker cannot read: what runs is not known, so the head is that
        # non-literal word, which callers treat as the worst case.
        return next(w for w in words if not w.literal)
    if i is None or i >= len(words) or not words[i].source:
        return None
    return words[i]


# Builtins that run shell code the walker does not see.
SHELL_RUNNERS = ("eval", "source", ".", "fc")  # `fc` re-runs history lines
# Builtins that install code to run later, which the walker does not see (`trap '…' DEBUG`
# runs before every later command).
CODE_LATER = ("trap", "alias")  # an alias runs its text where it is used
BUILTIN_PREFIXES = ("command", "builtin")
# Builtins that take shell code in an option, by the option letters that do.
# `enable -f` loads a shared object into the shell: native code the walker does not see.
CODE_OPTIONS = {
    "mapfile": "C", "readarray": "C", "complete": "CF", "compgen": "CF", "bind": "x", "enable": "f",
    "jobs": "x",  # `jobs -x cmd` runs cmd in the current shell
}


# --- Options that change how bash reads the line -------------------------------------
#
# The facts assume history expansion off, POSIX mode off, `keyword` off and
# `interactive_comments` on (architecture §3.2). A line that changes one of them makes
# bash read or run its later commands differently (`set -H` then `!!` on the next line;
# `set -o posix` then `time -p cmd`; `set -k` then `echo a=b`). Only the options below are
# trusted, by direction; any other, or one the walker cannot read, makes the tree untrusted.
_SET_LETTERS_SAFE = {"-": frozenset("abefhmnptuvxBCEPT"), "+": frozenset("abefhmnptuvxBCEPTHk")}
_SET_NAMES = frozenset(
    ("allexport", "braceexpand", "emacs", "errexit", "errtrace", "functrace", "hashall",
     "ignoreeof", "monitor", "noclobber", "noexec", "noglob", "nolog", "notify", "nounset",
     "onecmd", "physical", "pipefail", "privileged", "verbose", "vi", "xtrace")
)
_SET_NAMES_SAFE = {
    "-": _SET_NAMES | {"interactive-comments"},
    "+": _SET_NAMES | {"histexpand", "history", "keyword", "posix"},
}
_SHOPT_NAMES = frozenset(
    ("autocd", "cdable_vars", "cdspell", "checkhash", "checkjobs", "checkwinsize", "cmdhist",
     "direxpand", "dirspell", "dotglob", "execfail", "failglob", "force_fignore",
     "globasciiranges", "globskipdots", "globstar", "gnu_errfmt", "histappend", "histreedit",
     "histverify", "hostcomplete", "huponexit", "inherit_errexit", "lithist",
     "localvar_inherit", "localvar_unset", "mailwarn", "no_empty_cmd_completion",
     "nocaseglob", "nocasematch", "noexpand_translation", "nullglob", "progcomp",
     "progcomp_alias", "shift_verbose", "sourcepath", "varredir_close", "xpg_echo")
)
_SHOPT_NAMES_SAFE = {
    "s": _SHOPT_NAMES | {"interactive_comments"},
    "u": _SHOPT_NAMES | {"extglob", "expand_aliases", "extdebug", "extquote", "lastpipe",
                         "promptvars", "patsub_replacement", "assoc_expand_once"},
}


def _changes_line_reading(invocation: Invocation) -> bool:
    """Whether ``invocation`` is ``set`` or ``shopt`` (``command`` / ``builtin`` in front
    looked through) setting an option outside the trusted lists above."""
    head = command_head(invocation)
    # The decoded name counts even when it is not literal: `$'set' -H` runs `set`. Any
    # other unreadable command word is unseen code (`_runs_unseen_code`).
    if head is None or head.text not in ("set", "shopt"):
        return False
    words = list(invocation.words)
    args = words[words.index(head) + 1 :]
    if head.text == "set":
        return _set_changes_reading(args)
    return _shopt_changes_reading(args)


_ENABLE_LISTING = frozenset("apsn")  # with no name, these only list builtins


def _rebinds_names(invocation: Invocation) -> bool:
    """Whether ``invocation`` is ``enable`` (``command`` / ``builtin`` in front looked
    through, its decoded name counted like ``set``'s) doing anything but listing: any word
    other than a literal cluster of ``-a`` ``-p`` ``-s`` ``-n``, including ``--`` and every
    name, may enable, disable, load or delete a builtin."""
    head = command_head(invocation)
    if head is None or head.text != "enable":
        return False
    words = list(invocation.words)
    for word in words[words.index(head) + 1 :]:
        text = word.text
        if not word.literal or len(text) < 2 or text[0] != "-" or not set(text[1:]) <= _ENABLE_LISTING:
            return True
    return False


def _set_changes_reading(args: list[Word]) -> bool:
    i = 0
    while i < len(args):
        word = args[i]
        if not word.literal:
            return True
        text = word.text
        if text == "+":
            i += 1
            continue  # bash skips a lone `+` and goes on reading options
        if text in ("--", "-") or len(text) < 2 or text[0] not in "-+":
            return False  # the rest are positional parameters
        sign = text[0]
        i += 1
        for letter in text[1:]:
            if letter == "o":
                if i >= len(args):
                    continue  # a bare `-o` prints the options; the other letters still apply
                name = args[i]
                i += 1
                if not name.literal or name.text not in _SET_NAMES_SAFE[sign]:
                    return True
            elif letter not in _SET_LETTERS_SAFE[sign]:
                return True
    return False


_PATTERN_ROLES = ("case_pattern", "test_pattern")


def _may_set_nocasematch(invocation: Invocation) -> bool:
    """Whether ``invocation`` may turn on ``nocasematch``: ``shopt`` with ``-s`` and the
    name or with a word the walker cannot read, or code the walker does not see."""
    if _runs_unseen_code(invocation):
        return True
    head = command_head(invocation)
    if head is None or head.text != "shopt":
        return False
    words = list(invocation.words)
    args = words[words.index(head) + 1 :]
    if any(not w.literal for w in args):
        return True
    setting = any(w.text.startswith("-") and "s" in w.text[1:] for w in args)
    return setting and any(w.text == "nocasematch" for w in args)


def _shopt_changes_reading(args: list[Word]) -> bool:
    flags: set[str] = set()
    i = 0
    while i < len(args):
        word = args[i]
        if not word.literal:
            return True
        if word.text == "--":
            i += 1
            break
        if len(word.text) < 2 or word.text[0] != "-":
            break
        if any(c not in "psuoq" for c in word.text[1:]):
            return True
        flags.update(word.text[1:])
        i += 1
    if "s" not in flags and "u" not in flags:
        return False  # it prints or queries
    if {"s", "u"} <= flags:
        return True
    direction = "s" if "s" in flags else "u"
    for name in args[i:]:
        if not name.literal:
            return True
        if "o" in flags:
            if name.text not in _SET_NAMES_SAFE["-" if direction == "s" else "+"]:
                return True
        elif name.text not in _SHOPT_NAMES_SAFE[direction]:
            return True
    return False


_LOOPS = ("while_statement", "for_statement", "c_style_for_statement")
_RERUNS = (*_LOOPS, "function_definition")


def _may_rerun(node) -> bool:
    """Whether a loop or function body holds ``node``, so it may run again after commands
    written later."""
    parent = node.parent
    while parent is not None:
        if parent.type in _RERUNS:
            return True
        parent = parent.parent
    return False


def _unseen_code_runs_first(
    invocations: list[Invocation], spans: list[tuple[int, int, bool]]
) -> bool:
    """Whether code the walker does not see may run before another command: an
    invocation that runs such code and that a loop or function may rerun, or that another
    invocation starts after."""
    for invocation, (start, end, rerun) in zip(invocations, spans, strict=True):
        if not _runs_unseen_code(invocation):
            continue
        if rerun or any(other_start >= end for other_start, _, _ in spans):
            return True
    return False


def _runs_unseen_code(invocation: Invocation) -> bool:
    """Whether ``invocation`` runs shell code the walker does not see: ``eval`` /
    ``source`` / ``.`` / ``fc``, ``trap`` / ``alias``, a builtin with a code option, or a
    command word the walker cannot read."""
    head = command_head(invocation)
    if head is None:
        return False
    if not head.literal or head.text in SHELL_RUNNERS or head.text in CODE_LATER:
        return True
    if head.text in CODE_OPTIONS:
        letters = CODE_OPTIONS[head.text]
        words = list(invocation.words)
        for word in words[words.index(head) + 1 :]:
            if not word.literal:
                return True
            if word.text.startswith("-") and any(c in word.text[1:] for c in letters):
                return True
    return False


def may_rewire_stdin(invocation: Invocation) -> bool:
    """Whether ``invocation`` can change the stdin of the shell itself: ``exec`` with a
    redirect that may touch descriptor 0 (``exec 2>/dev/null`` does not, #202), ``eval`` /
    ``source`` / ``.`` / ``trap`` or a builtin with a code option (``mapfile -C``,
    ``complete -C``/``-F``, ``bind -x``: code the walker does not see), a command word the
    walker cannot read, or any command with a redirect that moves descriptor 0 away
    (``: 3<&0-``). ``command`` and ``builtin`` in front are looked through.

    ``exec COMMAND <x`` counts too: the shell goes on when the command cannot run and
    ``execfail`` is set. In a subshell the change ends with it; ``Invocation.stdin`` says
    which commands it reaches."""
    # `mapfile -C 'code'` runs code now, `complete -C`/`bind -x` on a later key or
    # completion: shell code the walker does not see, as with `eval` and `trap`.
    return (
        _runs_unseen_code(invocation)
        or _exec_changes_stdin(invocation)
        or any(map(_moves_stdin, invocation.redirects))
    )


def _exec_changes_stdin(invocation: Invocation) -> bool:
    """Whether ``invocation`` is an ``exec`` with a redirect after which the shell's stdin
    may be another one. Its options and operands are not judged: whether bash keeps the
    redirects of one it rejects or cannot run depends on the version."""
    if not invocation.redirects:
        return False
    head = command_head(invocation)
    if head is None or head.text != "exec":
        return False
    return any(_stdin_after(r, TERMINAL) is not TERMINAL for r in invocation.redirects)


# --- Rule 1: run-time values in arithmetic -------------------------------------------
#
# bash evaluates some values as arithmetic, and an array subscript in such a value runs
# its command substitutions: with X='a[$(id)]' in the environment, `echo $((X))` runs
# `id`. Checked against bash 5.3, these evaluate a value as arithmetic: `$(( ))`, `$[ ]`,
# `(( ))`, `for (( ))`, `let`, the numeric tests of `[[ ]]`, array subscripts (also in
# names given to builtins and `-v` tests), `${…:off:len}`, and assignments to an integer
# variable: one declared `-i`, or one of bash's own (`RANDOM`, `OPTIND`, …).
#
# The rule is ultra-strict (decided on #12 after eight review rounds kept finding ways
# around narrower ones): arithmetic is trusted only when it is literal numbers. Any name,
# `$` or backtick in an arithmetic text or an array index, any `-i` declaration, any write
# to one of bash's integer variables, any declaration or destination whose name the
# walker cannot read, and any indirect `${!name}` make the tree untrusted.

# bash's own integer variables: an assignment to one evaluates the value as arithmetic.
_BASH_INTEGERS = frozenset(
    ("RANDOM", "SRANDOM", "LINENO", "SECONDS", "EPOCHSECONDS", "BASHPID", "PPID", "UID", "EUID",
     "BASH_SUBSHELL", "OPTIND", "MAILCHECK", "HISTCMD")
)
_INT_CONSTANT = re.compile(r"(?<![\w$])(?:0[xX][0-9A-Fa-f]+|[0-9]+#[0-9A-Za-z@_]+|[0-9]+)(?![\w#])")
UNPROVEN_ARITHMETIC = "arithmetic on a value the walker cannot prove is a number"
_PURE_ARITHMETIC = re.compile(r"[\s0-9+\-*/%<>=!&|^~?:,()]*")
_ARITHMETIC_TESTS = ("-eq", "-ne", "-lt", "-le", "-gt", "-ge")
_DECLARERS = ("declare", "typeset", "local", "export", "readonly")
_INTEGER_DECLARERS = ("declare", "typeset", "local")
# A declaration operand whose name is literal even if its value is not (`PATH="$PATH:/x"`).
_STATIC_NAME = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\])?\+?=")
# Builtins that write variables they are given.
_VARIABLE_WRITERS = ("read", "printf", "mapfile", "readarray", "getopts", "wait")
# `${!x*}`, `${!x@}`, `${!a[@]}`, `${!a[*]}` list names or keys and evaluate nothing.
_DEFAULT_ASSIGNMENT = re.compile(r"\$\{([A-Za-z_]\w*)(?:\[[^\]]*\])?:?=")
_INDIRECT_LISTING = re.compile(r"\$\{![A-Za-z_]\w*(?:[*@]|\[[*@]\])\}$")


def _node_text(node: tree_sitter.Node) -> str:
    return node.text.decode("utf-8", "replace")


def _pure(text: str) -> bool:
    """Whether an arithmetic text is literal numbers and operators only."""
    return bool(_PURE_ARITHMETIC.fullmatch(_INT_CONSTANT.sub(" ", text)))


# What bash may expand in a word before it reads the word as arithmetic: `~` ($HOME, which
# may carry a subscript), and a process substitution (`<(…)` becomes `/dev/fd/63`).
_WORD_EXPANSIONS = ("~", "<(", ">(")


def _index_pure(index: str) -> bool:
    if any(e in index for e in _WORD_EXPANSIONS):
        return False
    return index.strip() in ("@", "*") or _pure(index)


def _word_pure(source: str) -> bool:
    """Whether a word as written (`let 1+2`, a `[[ ]]` numeric operand) is literal numbers
    once bash has expanded it: no expansion, glob, brace, tilde or process substitution."""
    text, causes = lex_word(source)
    if causes or "{" in source or any(e in source for e in _WORD_EXPANSIONS):
        return False
    return _pure(text)


def _name_words(node: tree_sitter.Node) -> list[tuple[int, str, bool, str]]:
    """A command's words with pieces that touch joined (`a[X]` parses as `a` and `[X]`),
    each with the index (in ``_word_children``) of its first piece, and literal when bash
    expands nothing in it but its brackets: an element name like `a[0]` is a name, not a
    glob. The source as written comes last."""
    groups: list[tuple[int, str]] = []
    end = None
    for k, child in enumerate(_word_children(node)):
        text = _node_text(child)
        if groups and end == child.start_byte:
            first, previous = groups.pop()
            groups.append((first, previous + text))
        else:
            groups.append((k, text))
        end = child.end_byte
    result = []
    for first, source in groups:
        text, causes = lex_word(source)
        # A glob is a literal name only as one element `name[…]`, which can only expand to
        # a name without brackets; `a*` may expand to a file named `a[$(id)]`.
        literal = not causes or (causes == {"glob"} and bool(_ELEMENT_FORM.fullmatch(text)))
        result.append((first, text, literal, source))
    return result


_ELEMENT_FORM = re.compile(r"[A-Za-z_]\w*\[[^\[\]*?]*\]")


def _operands(node: tree_sitter.Node, head: int) -> list[tuple[str, bool, str]]:
    """The words after the command word (``_word_children`` index ``head``), with element
    names joined and judged as names (``_name_words``), each with its source."""
    return [(text, literal, source) for first, text, literal, source in _name_words(node) if first > head]


def _unproven_compound_keys(array: tree_sitter.Node) -> bool:
    """Whether a compound assignment `([k]=v …)` has a key that is not literal numbers.
    Bash reads an element that starts with an unquoted `[` and holds a `=` as `[key]=v`,
    the key up to the matching `]`; the key is read from the source as written, so any
    quote, expansion or nested bracket in it counts as not proven (`[${X:-1]x}]=v`)."""
    elements: list[str] = []
    end = None
    for piece in array.named_children:  # `[b[0]+$1]=1` parses as several touching pieces
        if elements and piece.start_byte == end:
            elements[-1] += _node_text(piece)
        else:
            elements.append(_node_text(piece))
        end = piece.end_byte
    for text in elements:
        if text.startswith("["):
            # `[0]=v`; anything else that starts with `[` may be a key bash reads up to
            # its matching `]`, across nested brackets, quotes or spaces (`[ X ]=1`).
            match = re.match(r"\[([^\[\]]*)\]\+?=", text)
            if match is None or not _index_pure(match.group(1)):
                return True
    return False


def _element_indexes(text: str) -> list[str]:
    """The index of every array element a word names, nested ones whole (`a[b[0]+x]`)."""
    out, depth, start = [], 0, None
    for i, c in enumerate(text):
        if c == "[":
            if depth == 0 and i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
                start = i + 1
            depth += 1
        elif c == "]" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                out.append(text[start:i])
                start = None
    return out


def _substring_offset(text: str) -> str | None:
    """The `off:len` of a `${…:off:len}` expansion, or None: the first `:` outside
    brackets after the parameter, not followed by `-`, `=`, `?` or `+`."""
    if not text.startswith("${") or not text.endswith("}"):
        return None
    depth = 0
    for i in range(2, len(text) - 1):
        c = text[i]
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
        elif depth == 0 and c in "#%/^,@":
            if i > 2:
                return None  # another operator came first (`${x#…}`, `${x/…}`)
        elif depth == 0 and c == ":":
            rest = text[i + 1 : -1]
            return None if rest[:1] in ("-", "=", "?", "+") else rest
    return None


def _in_double_bracket(node: tree_sitter.Node) -> bool:
    """Inside `[[ ]]`, whose numeric tests evaluate arithmetic (`[ ]` and `test` do not)."""
    current = node.parent
    while current is not None and current.type != "test_command":
        current = current.parent
    return current is not None and bool(current.children) and current.children[0].type == "[["


def _lexed(node: tree_sitter.Node) -> list[tuple[str, bool]]:
    """A command's words (not its redirects or prefix assignments) after quote removal,
    each with whether it is literal."""
    out = []
    for child in _word_children(node):
        text, causes = lex_word(_node_text(child))
        out.append((text, not causes))
    return out


def _is_coproc(node: tree_sitter.Node) -> bool:
    """Whether bash reads this command as a coprocess: `coproc` is a reserved word only
    unquoted and first, with nothing before it (an assignment or a redirect makes it the
    command named `coproc`), or after a reserved `time` and its options."""
    if not _time_reserved(node):
        return False
    words = [_node_text(c) for c in _word_children(node)]
    # Every reserved `time` and its options, and every `!` the grammar left as a word
    # (`time ! coproc …`, `! ! coproc …`); an option other than `-p` is skipped too, which
    # fails closed.
    while words[:1] in (["time"], ["!"]):
        reserved, words = words[0], words[1:]
        while reserved == "time" and words and words[0].startswith("-"):
            words = words[1:]
    return words[:1] == ["coproc"]


def _word_children(node: tree_sitter.Node) -> list[tree_sitter.Node]:
    """The children of a command or declaration that are its words: not redirects, not a
    redirect's `{fd}`, not prefix assignments (`x=1 cmd`)."""
    return [
        child
        for child in node.named_children
        if not child.type.endswith("_redirect")
        and child.type != "ERROR"  # a mis-parsed piece is no word (the tree is untrusted)
        and not _redirect_descriptor(child, node)
        and not (child.type == "variable_assignment" and node.type == "command")
    ]


def _redirect_descriptor(child: tree_sitter.Node, node: tree_sitter.Node) -> bool:
    """Whether ``child`` is the `{fd}` or number of a redirect written right after it,
    which the grammar leaves as a word (`unset B {fd}>x`, `declare -a {fd}>x`)."""
    if not _is_descriptor_token(_node_text(child)):
        return False  # before the climb, which costs a step per level
    # The redirect may hang on a statement further out (`x || unset B {fd}>x`): take the
    # next node at any level; it must start exactly where the token ends.
    after, current = child.next_sibling, node
    while after is None and current is not None:
        after, current = current.next_sibling, current.parent
    return (
        after is not None
        and after.type.endswith("_redirect")
        and after.start_byte == child.end_byte
    )


def _lexed_head(node: tree_sitter.Node) -> int | None:
    """``_skip_prefixes`` for a command node's words (as ``_lexed`` lists them): the index
    of the word that runs, None when nothing runs (no word, or `command -v`/`-V`),
    ``UNREADABLE`` when a prefix option cannot be read."""
    words = [make_word(_node_text(c)) for c in _word_children(node)]
    i = _skip_prefixes(words, _time_reserved(node))
    if i is None or i == UNREADABLE:
        return i
    return i if i < len(words) else None



def _display_only(words: list[tuple[str, bool]]) -> bool:
    """`declare -p`, `-f`, `-F` or `+p` before any operand: displays, writes nothing. A
    word the walker cannot read ends the options (`declare -"$x" -p …` may be `-- -p`)."""
    for word, literal in words:
        if not literal or word == "--" or not word.startswith(("-", "+")):
            return False
        if any(c in word[1:] for c in ("pfF" if word[0] == "-" else "p")):
            return True
    return False



_DESTINATION_OPTIONS = {"read": "a", "printf": "v", "wait": "p", "mapfile": "", "readarray": "", "getopts": ""}
_DESTINATION_OPERANDS = {"read": "all", "printf": None, "wait": None, "mapfile": 0, "readarray": 0, "getopts": 1}
# A `%n` conversion in a printf format writes the count printed so far to the variable
# its argument names (`printf %n "$v"`); flags and length modifiers may come between.
_PRINTF_COUNT = re.compile(r"%[^a-zA-Z%]*[hlLqjzt]*n")
_DATA_OPTIONS = {"read": "dinNptu", "printf": "", "wait": "", "mapfile": "dnOsuCc", "readarray": "dnOsuCc", "getopts": ""}


# The writers whose options take data: an argument that gives no word, or several, moves
# the words after it. In the others only words that must be literal come before a name.
_SHIFTED_BY_AN_ARGUMENT = ("read", "mapfile", "readarray")


def _destinations(head: str, words: list[tuple[str, bool]]) -> tuple[list[str], bool]:
    """The variables (or elements, `a[x]`) a `read`/`printf`/`wait`/`mapfile`/`getopts`
    call writes, and whether a destination, or a word that could be an option selecting
    one (`printf "$opt" x`), cannot be read."""
    names: list[str] = []
    if head == "getopts":  # no options of its own: optstring, name, [args]
        if words and not words[0][1]:
            return names, True  # `getopts "$dash" …`: it may expand to `--`
        if words and words[0] == ("--", True):
            words = words[1:]  # `getopts -- ab OPTIND`
        if len(words) < 2:
            return names, False
        return ([words[1][0]], False) if words[1][1] else (names, True)
    operands: list[tuple[str, bool]] = []
    by_option = _DESTINATION_OPTIONS[head]
    takes = by_option + _DATA_OPTIONS[head]
    i = 0
    while i < len(words):
        text, literal = words[i]
        if not operands and not literal:
            return names, True  # it may be an option (`-v`) or a name
        if operands or text == "-" or not text.startswith("-"):
            operands.append((text, literal))
            i += 1
            continue
        if text == "--":
            operands.extend(words[i + 1 :])
            break
        for k, letter in enumerate(text[1:], start=1):
            if letter not in takes:
                continue
            attached = text[k + 1 :]
            if attached:
                argument = (attached, True)
            else:
                i += 1
                argument = words[i] if i < len(words) else ("", True)
            if letter in by_option:
                if not argument[1]:
                    return names, True
                names.append(argument[0])
            break
        i += 1
    where = _DESTINATION_OPERANDS[head]
    picked = operands if where == "all" else (operands[where : where + 1] if where is not None else [])
    if head == "printf" and len(operands) > 1:
        fmt, fmt_literal = operands[0]
        if not fmt_literal:
            return names, True  # `printf "$f" "$v"`: the format may hold `%n`
        if _PRINTF_COUNT.search(fmt.replace("%%", "")):
            picked = picked + operands[1:]  # `%n` names a variable in any argument
    for text, literal in picked:
        if not literal:
            return names, True
        names.append(text)
    return names, False



def _unproven_arithmetic(root: tree_sitter.Node, source: bytes) -> bool:
    """``source`` is the text ``root`` was parsed from."""
    for node in _iter_nodes(root):
        if _unproven_node(node, source):
            return True
    return False


def _unproven_node(node: tree_sitter.Node, source: bytes) -> bool:
    kind = node.type
    if kind == "arithmetic_expansion":
        return not _pure(" ".join(_node_text(c) for c in node.named_children))
    if kind == "compound_statement" and node.text.startswith(b"(("):
        return not _pure(_node_text(node)[2:-2])
    if kind == "c_style_for_statement":
        return any(
            not _pure(_node_text(part))
            for field_name in ("initializer", "condition", "update")
            for part in node.children_by_field_name(field_name)
        )
    if kind == "test_command" and not _node_text(node).startswith("[["):
        # `[ … ]` is the `test` builtin, whose words the grammar parses as an expression:
        # judge them as `test`'s (`[ $OP ]` with OP='-v a[X]').
        inner = _node_text(node)[1:].removesuffix("]")
        test = ("test " + inner).encode()
        return _unproven_arithmetic(parse_source(test).root_node, test)
    if kind == "test_command" and _node_text(node).startswith("[[") and any(
        e in _node_text(node) for e in _WORD_EXPANSIONS
    ) and any(
        d.type == "test_operator" and _node_text(d) in _ARITHMETIC_TESTS for d in _iter_nodes(node)
    ):
        return True  # `[[ ~ -eq 0 ]]`: the grammar reads `~` as an operator, bash as $HOME
    if kind == "binary_expression" and _in_double_bracket(node) and any(
        c.type == "test_operator" and _node_text(c) in _ARITHMETIC_TESTS for c in node.children
    ):
        sides = [node.child_by_field_name(s) for s in ("left", "right")]
        return any(side is not None and not _word_pure(_node_text(side)) for side in sides)
    if kind == "unary_expression" and any(
        c.type == "test_operator" and _node_text(c) == "-v" for c in node.children
    ):
        for operand in node.named_children:
            if operand.type == "test_operator":
                continue
            text, causes = lex_word(_node_text(operand))
            if causes - {"glob"} or not all(_index_pure(i) for i in _element_indexes(text)):
                return True  # `[[ -v $name ]]`, `[ -v 'a[x]' ]`
        return False
    if kind == "array":
        # `a=([X]=1)`: the keys of a compound assignment are indexes, which the grammar
        # leaves as plain words.
        return _unproven_compound_keys(node)
    if kind == "subscript":
        index = node.child_by_field_name("index")
        if index is None:
            return False
        text, causes = lex_word(_node_text(index))
        return bool(causes - {"glob"}) or not _index_pure(text)  # `${a[$"1"]}`: translated
    if kind == "expansion":
        text = source[_opening(source, node) : node.end_byte].decode("utf-8", "replace")
        assigned = _DEFAULT_ASSIGNMENT.match(text)
        if assigned and assigned.group(1) in _BASH_INTEGERS:
            return True  # `${MAILCHECK:=$1}` assigns to an integer variable
        if text.startswith("${!") and not _INDIRECT_LISTING.match(text):
            return True  # `${!name}`: name's value may carry a subscript bash evaluates
        offset = _substring_offset(text)
        return offset is not None and not _pure(offset)
    if kind == "variable_assignment":
        name_node = node.child_by_field_name("name")
        if name_node is not None and name_node.type == "subscript":
            name_node = name_node.child_by_field_name("name") or name_node
        return name_node is not None and _node_text(name_node) in _BASH_INTEGERS
    if kind == "for_statement":
        variable = node.child_by_field_name("variable")
        return variable is not None and _node_text(variable) in _BASH_INTEGERS
    if kind == "declaration_command":
        keyword = node.children[0].text.decode() if node.children else ""
        sources = [_node_text(c) for c in _word_children(node)]
        words = [(t, lit, src) for (t, lit), src in zip(_lexed(node), sources)]
        return _unproven_declaration(keyword, words + _words_after_redirect(node))
    if kind == "unset_command":
        return any(
            not literal or not all(_index_pure(i) for i in _element_indexes(text))
            for text, literal in [(t, lit) for _, t, lit, _ in _name_words(node)]
            + [(t, lit) for t, lit, _ in _words_after_redirect(node)]
        )
    if kind.endswith("_redirect") and _unproven_descriptor(node, source):
        return True  # `: {a[X]}>x`: bash evaluates the element's index
    if kind == "command_substitution" and source.startswith(b"$((", _opening(source, node)):
        # `$((X))` in an unquoted here-doc body parses as a substitution of a subshell
        # (tree-sitter-bash#325); bash reads it as arithmetic.
        text = _node_text(node).lstrip()
        return not text.endswith("))") or not _pure(text[3:-2])
    if kind == "subshell" and _node_text(node).startswith("(("):
        # `time ((X))`, `! ((X))`: bash's arithmetic command, which the grammar parses as
        # nested subshells after a reserved word.
        text = _node_text(node)
        return not text.endswith("))") or not _pure(text[2:-2])
    if kind == "command":
        lexed, i = _lexed(node), _lexed_head(node)
        if i == UNREADABLE:
            return True  # `command -"$opt" let X`: the command after it may be any
        sources = [_node_text(c) for c in _word_children(node)]
        if "coproc" in (sources[:1] + sources[i : i + 1] if i is not None else sources[:1]):
            return True  # `coproc let X`, `time coproc let X`: the walker does not look into coproc
        if "[[" in sources:
            # `time [[ X -eq 0 ]]`, `time [[ -v a[X] ]]`: the grammar parses `[[` as a word
            # here and may split the conditional at `&&`, so it cannot be read.
            return True
        # Words before the command that are assignments (`time RANDOM=$X`): bash makes
        # them, so they are judged as declarations are.
        assigned = [
            (text, literal, source)
            for (text, literal), source in zip(lexed[: len(lexed) if i is None else i], sources)
            if _ASSIGNMENT_WORD.match(source)
        ]
        if assigned and _unproven_declaration("export", assigned):
            return True
        extra = _words_after_redirect(node)
        if i is None:
            return bool(extra)  # `command >/dev/null let X`: the command is under the redirect
        head = lexed[i][0]
        # A non-literal command word (`"$cmd" X`) may be any command, `eval` and `let`
        # included: like `eval`, it is opaque to the walker, and callers treat it so
        # (`may_rewire_stdin` is true for it).
        operands = _operands(node, i) + extra
        if head in _DECLARERS:
            return _unproven_declaration(head, operands)
        rest = [(text, literal) for text, literal, _ in operands]
        if head == "let":
            return any(not _word_pure(source) for _, _, source in operands)
        if head == "unset":
            return any(
                not literal or not all(_index_pure(i) for i in _element_indexes(text))
                for text, literal in rest
            )
        if head in ("test", "["):
            if any(_may_split(source) and not literal for _, literal, source in operands):
                return True  # `test $OP`, `test "$@"`, `test {-v,a[X]}`, `test *`
            for k, (word, literal) in enumerate(rest[:-1]):
                if word == "-v" or not literal:  # `test "$op" 'a[X]'`: $op may be -v
                    target, literal = rest[k + 1]
                    if not literal or not all(_index_pure(i) for i in _element_indexes(target)):
                        return True  # `test -v "$name"`, `test -v 'a[x]'`
            return False
        if head in _VARIABLE_WRITERS:
            if head in _SHIFTED_BY_AN_ARGUMENT and any(
                not literal and _may_split(source) for _, literal, source in operands
            ):
                # `read -p $x -p 'a[X]'`: when `$x` is empty the second `-p` is the prompt
                # and `a[X]` is the name, whose index bash evaluates (#168).
                return True
            names, dynamic = _destinations(head, rest)
            if dynamic:
                return True  # `read "$1"`: may name an element or an integer variable
            return any(
                # `wait -p OPTIND` unsets the variable first, which removes its integer
                # attribute, then stores the process ID as text (#16). An index is still
                # evaluated (`wait -p 'a[X]'`).
                (head != "wait" and name.split("[", 1)[0] in _BASH_INTEGERS)
                or not all(_index_pure(i) for i in _element_indexes(name))
                for name in names
            )
    return False


def _unproven_descriptor(redirect: tree_sitter.Node, source: bytes) -> bool:
    """Whether the word written right before a redirect operator ends like a named
    descriptor with an index (`{a[X]}>x`, `{a[b[0]]}>x`) that is not literal numbers.
    Read from the source, since the grammar splits or misplaces such words."""
    # Not from the root node's text: the root starts after leading blanks, so its text is
    # not at the offsets of the source.
    end = redirect.start_byte
    if not source.endswith(b"]}", 0, end):
        return False
    start = end  # back to the start of the word only, so many redirects cost no more
    while start and source[start - 1] not in b" \t\n;&|()<>":
        start -= 1
    token = re.split(r"[\s;&|()<>]", source[start:end].decode(errors="replace"))[-1]
    match = re.fullmatch(r"\{[A-Za-z_]\w*\[(.*)\]\}", token, re.S)
    return match is None or not _index_pure(match.group(1))


_MANY_WORDS = re.compile(r"\$[@*]|\$\{[@*!]|\$\{[^}]*\[[@*]\]")  # `"${a[@]:0}"` too


def _words_after_redirect(node: tree_sitter.Node) -> list[tuple[str, bool, str]]:
    """The words the grammar hung under the redirects of the statement ``node`` is the
    body of (`let >/dev/null X`, `let <<E X`): bash passes every word after a redirect's
    target to the command. Each is (text, literal, source), in source order."""
    # A redirect after `a && let >x X` or `a | let >x X` hangs on the whole list or
    # pipeline; its words still belong to the last command.
    body, parent = node, node.parent
    while parent is not None and parent.type in ("list", "pipeline", "negated_command"):
        if parent.named_children[-1] != body:
            return []
        body, parent = parent, parent.parent
    if parent is None or parent.type != "redirected_statement" or parent.child_by_field_name("body") != body:
        return []
    pieces = []
    for redirect in parent.children_by_field_name("redirect"):
        pieces += redirect.children_by_field_name("destination")[1:]
        pieces += redirect.children_by_field_name("argument")
    words = []
    for piece in sorted(pieces, key=lambda n: n.start_byte):
        source = _node_text(piece)
        text, causes = lex_word(source)
        literal = not causes or (causes == {"glob"} and bool(_ELEMENT_FORM.fullmatch(text)))
        words.append((text, literal, source))
    return words


def _may_split(source: str) -> bool:
    """Whether a word as written may become several words: an unquoted expansion (split),
    `"$@"`, `"${a[@]}"` or `${!p*}` even quoted, or an unquoted brace or glob (`{-v,a[X]}`,
    `*`). Callers excuse a glob that ``_name_words`` judged an element name."""
    if _MANY_WORDS.search(source):
        return True
    quote = None
    k = 0
    while k < len(source):
        c = source[k]
        if c == "\\" and quote != "'":
            k += 2
            continue
        if quote == "'":
            quote = None if c == "'" else quote
        elif c == '"':
            quote = None if quote == '"' else '"'
        elif quote is None and c == "'":
            quote = "'"
        elif quote is None and c in "$`{*?[":
            return True
        k += 1
    return False


# A name written plainly, perhaps after an opening double quote (`"PATH=$x"`), up to `=`.
_WRITTEN_NAME = re.compile(r'"?[A-Za-z_]\w*(?:\[[^\]$`"\\]*\])?\+?=')
_DECLARED_NAME = re.compile(r"[A-Za-z_]\w*(?:\[.*\])?\+?", re.S)
_ARRAY_LITERAL = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\])?\+?=\(")


def _unproven_declaration(keyword: str, words: list[tuple[str, bool, str]]) -> bool:
    """A declaration that may make bash evaluate arithmetic: `-i`, an option or name the
    walker cannot read, a name that is one of bash's integer variables, an element whose
    index is not literal numbers, or a value bash may reparse as a compound assignment.
    `declare -p`/`-f` only display. Each word is (text, literal, source as written)."""
    pairs = [(text, literal) for text, literal, _ in words]
    if keyword in _INTEGER_DECLARERS and _display_only(pairs):
        return False
    options = [text for text, literal in pairs if literal and text.startswith(("-", "+"))]
    # Bash reparses a value as a compound assignment, whose keys it evaluates, with `-a`
    # (`declare -a "a=$X"`, also export/readonly), or with declare/typeset/local on a name
    # that may already be an array (`b=(); declare 'b=([X]=1)'`). Only an unquoted
    # `name=(` is the grammar's array, whose keys the array rule checks; any other value
    # that may start with `(` (quoted, or from `$`, `` ` ``, `~` or `{`) is not proven.
    arrays = keyword in _INTEGER_DECLARERS or any(o[0] == "-" and ("a" in o or "A" in o) for o in options)
    functions = any(o[0] == "-" and "f" in o for o in options)  # `export -f my-func`
    for text, literal, source in words:
        if text.startswith(("-", "+")):
            # `-i` adds the integer attribute; `+i` removes it.
            if not literal or (keyword in _INTEGER_DECLARERS and text[0] == "-" and "i" in text[1:]):
                return True  # `declare -i x`, `declare "$opt" x`
            continue
        if not literal and not _WRITTEN_NAME.match(source):
            # Judged as written: `export OPT"$s"=…` lexes to `OPT…=` but may name OPTIND.
            return True  # `export "$name=$value"`: the name is not known
        name, equals, value = text.partition("=")
        if literal and not functions and not _DECLARED_NAME.fullmatch(name):
            return True  # `declare -a {a='([X]=1)',b}`: brace expansion makes the name
        if arrays and equals and not _ARRAY_LITERAL.match(source):
            written = _STATIC_NAME.match(source)  # `x[2]=$v`: only the value counts
            value_literal = not lex_word(source[written.end() :])[1] if written else literal
            if not value_literal or value.startswith(("$", "`", "(", "~", "{")):
                return True  # `declare -a "a=$X"`, `declare -a 'a=([X]=1)'`
        name = name.removesuffix("+")  # `OPTIND+=…` appends
        if name.split("[", 1)[0] in _BASH_INTEGERS:
            return True  # `export OPTIND=$X`: bash evaluates the value
        if not all(_index_pure(i) for i in _element_indexes(name)):
            return True
    return False
