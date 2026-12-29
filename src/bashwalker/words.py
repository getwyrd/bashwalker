"""Words as text: quote removal, the literal flag and a word's parts (Rule 3), and the
other scanners that read a word character by character. Nothing here knows the grammar."""

from __future__ import annotations

import re

from bashwalker.bash_data import _BRACE_SUBSTITUTION_STARTS, _MAX_DESCRIPTOR
from bashwalker.facts import Word, WordPart


def _ansi_end(s: str, j: int) -> int | None:
    """The index of the ``'`` that closes a ``$'…'`` whose text starts at ``j``, which a
    ``\\'`` does not; None when it is not closed."""
    n = len(s)
    while j < n:
        if s[j] == "'":
            return j
        j += 2 if s[j] == "\\" else 1
    return None


def _piece_at(s: str, i: int, in_double: bool = False) -> tuple[str, int, str]:
    """Read the piece of a word at ``s[i]``: its kind, the index after it and its text.

    The one place that knows bash's quoting (#193). Every scanner reads its pieces here
    and keeps its own rules for what they mean and for when to give up. The kinds:
    - ``escape``: a ``\\`` and the character it quotes, which is the text (the ``\\``
      itself at the end of the source). In double quotes only ``$``, a backtick, ``"``
      and ``\\`` can be quoted; before anything else the ``\\`` is ``plain``;
    - ``continuation``: a ``\\`` and a newline;
    - ``single`` and ``ansi-c``: a whole ``'…'`` or ``$'…'``, the text as written in it;
    - ``unclosed``: either of them with no closing quote, up to the end of the source;
    - ``double``: one ``"``. The caller keeps track of whether it opens or closes, and
      passes ``in_double``;
    - ``plain``: any other character, by itself. A ``$`` or a backtick is one too: where
      an expansion ends is for ``_expansion_end``."""
    c = s[i]
    if c == "\\":
        after = s[i + 1 : i + 2]
        if after == "\n":
            return "continuation", i + 2, ""
        if not in_double:
            return "escape", i + 1 + len(after), after or c
        if after and after in '$`"\\':
            return "escape", i + 2, after
    elif c == '"':
        return "double", i + 1, ""
    elif not in_double and c == "'":
        end = s.find("'", i + 1)
        if end < 0:
            return "unclosed", len(s), s[i + 1 :]
        return "single", end + 1, s[i + 1 : end]
    elif not in_double and c == "$" and s[i + 1 : i + 2] == "'":
        close = _ansi_end(s, i + 2)
        if close is None:
            return "unclosed", len(s), s[i + 2 :]
        return "ansi-c", close + 1, s[i + 2 : close]
    return "plain", i + 1, c


def lex_word(source: str) -> tuple[str, frozenset[str]]:
    """Quote-remove ``source`` as bash would and say what bash would expand in it.

    Returns the text and the set of causes that make it non-literal (empty means
    literal). ``tilde`` alone, at the very start and followed by ``/`` or nothing, is
    reported as ``leading-tilde``, so a caller may allow it in a redirect target.
    """
    out: list[str] = []
    causes: set[str] = set()
    i, n = 0, len(source)
    in_double = False
    while i < n:
        start = i
        kind, i, text = _piece_at(source, start, in_double)
        if kind == "plain" and text == "$" and not in_double:
            # bash removes a line continuation before it reads the quote after a `$`
            # (`$\<newline>'\x41'` is `$'\x41'`, #55).
            k = i
            while source[k : k + 2] == "\\\n":
                k += 2
            quote = source[k : k + 1]
            if k > i and quote in ("'", '"'):
                causes.add("line continuation")
            if quote == '"':
                # `$"…"`: a translated string, which in the C locale is the double-quoted
                # text. The translation is not known, so the word is not literal.
                causes.add("locale translation")
                i = k
                continue
            if quote == "'":
                close = _ansi_end(source, k + 1)
                kind = "unclosed" if close is None else "ansi-c"
                text = source[k + 1 : close]
                i = n if close is None else close + 1
        if kind == "continuation":
            causes.add("line continuation")
        elif kind == "double":
            in_double = not in_double
        elif kind == "unclosed":
            causes.add("unclosed quote")
            out.append(text)
        elif kind == "ansi-c":
            # The text is what bash decodes (`$'PS\064'` is `PS4`). bash expands it, so the
            # word is not literal, but every check reads the decoded text.
            causes.add("expansion")
            out.append(_ansi_c(text))
        else:
            if kind == "plain":
                if text in "$`":
                    causes.add("expansion")
                elif not in_double:
                    cause = _unquoted_cause(source, start)
                    if cause:
                        causes.add(cause)
            out.append(text)
    if in_double:
        causes.add("unclosed quote")
    return "".join(out), frozenset(causes)


def _unquoted_cause(source: str, i: int) -> str | None:
    """What an unquoted character other than ``$`` and a backtick makes bash do."""
    c = source[i]
    if c in "*?[":
        return "glob"
    if c in "{}":
        return "brace"
    if c in "()":
        return "pattern or substitution"
    if c in " \t\n;&|<>":
        return "metacharacter"
    if c == "~":
        if i == 0:
            return "leading-tilde" if source[1:2] in ("", "/") else "tilde"
        if source[i - 1] in "=:":
            return "tilde"
    return None


def make_word(source: str) -> Word:
    text, causes = lex_word(source)
    return Word(text=text, literal=not causes, source=source, parts=word_parts(source))


# A bash name. ASCII only: bash takes no other letter in the C locale (#57), and `\w` in a
# `str` pattern does. A pattern that excuses a word uses this one.
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_NAME_BYTES = _NAME.encode()
# What the grammar takes for a name (`Aé`), which a single-byte locale may make one: only
# for a pattern that flags a word or skips over it, never for one that excuses it.
_WIDE_NAME = r"[A-Za-z_]\w*"

_PARAMETER = re.compile(_NAME + r"|[0-9@*#?$!-]")
# Characters that end a tilde-prefix the scanner reads as one part (bash ends it at `/`,
# or `:` in an assignment; anything else special is read on its own).
_TILDE_STOP = frozenset("/:\\'\"$`*?[]{}()<>;&| \t\n~=")
_MAX_NESTING = 50
_BRACKET_OPENS = frozenset("[$`~<>")
_BRACKET_CLOSES = frozenset("]$`~<>")
_BRACE_JOINS = frozenset("$`~=:\\")
_NAME_EXPANSION = re.compile(r"\$" + _NAME)
# Characters a `\` changes in a pattern: the glob and bracket characters, extglob's, and
# the backslash itself.
_PATTERN_CHARS = frozenset("*?[]\\+@!()|")


def _quoted_end(s: str, j: int, depth: int) -> int | None:
    """The index after the ``"`` that closes a double-quoted string whose text starts at
    ``j``, skipping nested expansions; None when the scanner does not follow it."""
    n = len(s)
    while j < n:
        kind, after, c = _piece_at(s, j, in_double=True)
        if kind == "continuation":
            return None  # it may join what is on either side
        if kind == "double":
            return after
        if kind == "plain" and c in "$`":
            end = _expansion_end(s, j, depth + 1)
            if end is None and c == "$" and s[j + 1 : j + 2] not in ("(", "{", "["):
                end = j + 1  # a lone `$`
            if end is None:
                return None
            j = end
        else:
            j = after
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
        kind, after, c = _piece_at(s, j)
        if kind in ("continuation", "unclosed", "ansi-c"):
            return None  # a continuation may join what is on either side
        if kind == "escape":
            j = after
            continue
        if kind == "plain" and c == closer and level == 0:
            if command and re.search(r"\bcase\b", s[start:j]):
                return None
            return j + 1
        if kind in ("single", "double"):
            if not command:
                return None
            end = after if kind == "single" else _quoted_end(s, after, depth)
            if end is None:
                return None
            j = end
            continue
        if c in "$`" or (command and c in "<>" and s[j + 1 : j + 2] == "("):
            if command and s.startswith("<<", j):
                return None
            end = _expansion_end(s, j, depth + 1)
            if end is None:
                if c == "$" and s[j + 1 : j + 2] not in ("(", "{", "[", '"'):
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
        if s[i + 2 : i + 3] in _BRACE_SUBSTITUTION_STARTS:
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
        kind, after, c = _piece_at(source, i)
        nxt = source[i + 1 : i + 2]
        if kind == "unclosed":
            break
        if kind == "continuation":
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
        if kind in ("escape", "single", "ansi-c"):
            add(i, after, None if kind == "ansi-c" else c, "unquoted" if kind == "escape" else kind)
            i = after
            continue
        if kind == "double":
            first = len(segs)
            j = after
            while j < n:
                kind, after, d = _piece_at(source, j, in_double=True)
                if kind in ("double", "continuation"):
                    break  # the end, or a string that is not followed
                if kind == "plain" and d in "$`":
                    end = _expansion_end(source, j)
                    if end is None and d == "$" and source[j + 1 : j + 2] not in ("(", "{", "["):
                        end = j + 1  # a lone `$`, which lex_word counts as an expansion
                    if end is None:
                        break
                    add(j, end, None, "double")
                    j = end
                else:
                    add(j, after, d, "double")
                    j = after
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
        kind, after, c = _piece_at(s, j)
        if kind in ("continuation", "unclosed", "ansi-c"):
            return None  # a continuation may join what is on either side
        if kind in ("escape", "single"):
            j = after
            continue
        if kind == "double":
            end = _quoted_end(s, after, 0)
            if end is None:
                return None
            j = end
            continue
        if c in "$`" or (c in "<>" and s[j + 1 : j + 2] == "("):
            end = _expansion_end(s, j)
            if end is None:
                if c == "$" and s[j + 1 : j + 2] not in ("(", "{", "[", '"'):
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


def _reads_as_written(word: Word) -> bool:
    """Whether bash reads ``word`` as its text: it is literal, or only a removed line
    continuation keeps it from being so (`ec\\<newline>ho`, #55). The word itself stays
    non-literal; this is for checks that only need to know what it says."""
    return word.literal or lex_word(word.source)[1] == {"line continuation"}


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
    i, in_double = 0, False
    while i < len(source):
        start = i
        kind, i, text = _piece_at(source, start, in_double)
        if kind == "double":
            in_double = not in_double
        elif kind != "plain":
            if source[start] == "$":
                text = _ansi_c(text)
            if "$" in text or "`" in text:
                return True
        elif text == "$":
            after = source[i : i + 1]
            if not after or after not in _EXPANSION_START or (in_double and after in "'\""):
                return True
    return False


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


def _hides_subscript(text: str) -> bool:
    """Whether a `[` has a substitution anywhere after it, not only up to the next `]`:
    subscripts nest (`a[b[0]+$(id)]`). Only the first `[` counts, so this is one pass: a
    pattern that tries every `[` takes quadratic time on `[[[[…` (#173)."""
    bracket = text.find("[")
    return bracket >= 0 and _SUBSTITUTION_TEXT.search(text, bracket + 1) is not None


def _unquoted_any(text: str, chars: str) -> bool:
    """Whether ``text`` holds one of ``chars`` outside quotes and not escaped. A ``$``
    is skipped, so ``$'…'`` is read as ``'…'``: a ``\\'`` ends it, which finds more."""
    i, in_double = 0, False
    while i < len(text):
        if text[i] == "$":
            i += 1
            continue
        kind, i, piece = _piece_at(text, i, in_double)
        if kind == "double":
            in_double = not in_double
        elif kind == "plain" and not in_double and piece in chars:
            return True
    return False


_NUMBER_DESCRIPTOR = re.compile(r"[0-9]+")
# bash's `{varname}` redirect: an identifier, optionally with one non-empty subscript.
_NAMED_DESCRIPTOR = re.compile(r"\{" + _NAME + r"(?:\[[^\]]+\])?\}")


def _is_descriptor_token(text: str) -> bool:
    """Whether a token written right before a redirect operator is its descriptor, as
    bash reads it: ASCII digits (``0>&-``) or ``{name}`` / ``{name[subscript]}``
    (``{fd}>x``, ``{a[0]}>&-``). Anything else is an ordinary word, as in bash:
    ``echo secret>out`` keeps ``secret``, ``rm ١>x`` keeps ``١`` (not an ASCII digit) and
    ``rm {a,b}>x`` keeps ``{a,b}`` (brace expansion), all as arguments."""
    if _NUMBER_DESCRIPTOR.fullmatch(text):
        # bash reads a number past INT_MAX as a word (`echo y 2147483648>&2` prints
        # `y 2147483648`), #82.
        digits, most = text.lstrip("0") or "0", _MAX_DESCRIPTOR
        return len(digits) < len(most) or (len(digits) == len(most) and digits <= most)
    return bool(_NAMED_DESCRIPTOR.fullmatch(text))
