"""The facts a walk reports, its limits and its refusal. No behaviour: what each field
means is the API (architecture sections 3.2 and 8)."""

from __future__ import annotations

from dataclasses import dataclass, field

# Rule 5 defaults. tree-sitter-bash's parse time grows with the square of the input, which
# is why the size cap is checked before parsing.
MAX_INPUT_BYTES = 8 * 1024
MAX_WORK = 4096
MAX_DEPTH = 100
# CPU time for one parse_source(). The slowest line at the size cap we found needs 0.08 s on
# a developer machine; some lines of 200 bytes take the parser exponential time (#226).
MAX_PARSE_SECONDS = 0.5


@dataclass(frozen=True)
class Limits:
    """Rule 5: the bounds one ``walk`` runs under."""

    max_input_bytes: int = MAX_INPUT_BYTES
    max_work: int = MAX_WORK
    max_depth: int = MAX_DEPTH
    max_parse_seconds: float = MAX_PARSE_SECONDS


DEFAULT_LIMITS = Limits()


class ParseRefused(Exception):
    """The walker could not prove its facts about the command (Rule 2 or Rule 5). The
    message is fixed text: it never quotes the input. Callers treat the command as the
    worst case."""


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
