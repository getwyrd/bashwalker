"""Rule 1, the parse-level part: the forms the grammar reads differently from bash."""

from __future__ import annotations

import re

import tree_sitter

from bashwalker.arithmetic import UNPROVEN_ARITHMETIC, _pure, _word_children
from bashwalker.checks import _time_reserved
from bashwalker.grammar import (
    ERROR_KIND,
    REDIRECT_OPERATORS,
    SIMPLE_KINDS,
    _IDENTIFIER,
    _PLAIN_DELIMITER,
    _QUOTED_DELIMITER,
    _TEST_EXPRESSIONS,
    _TEXT_KINDS,
    _escaped,
    _exact,
    _heredoc_runs,
    _is_arithmetic,
    _is_bracket_test,
    _iter_nodes,
    _joined_across_lines,
    _lenient,
    _metachar_or_edge,
    _node_text,
    _opening,
    _quoted_heredoc,
    _unescaped_metachar,
)
from bashwalker.words import _NAME_BYTES, _SUBSTITUTION_TEXT, _ansi_c, _hides_subscript, lex_word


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


def _bracket_redirects(node: tree_sitter.Node) -> list[tree_sitter.Node]:
    """The redirect-operator tokens inside a single-bracket test (``[ x > y ]``).
    tree-sitter-bash reads them as test operators; bash runs ``[`` as a command, so for
    bash they are redirections. ``[[ … ]]`` compares strings and is not affected."""
    if node.type != "test_command" or not node.children or node.children[0].type != "[":
        return []
    return [n for n in _iter_nodes(node) if not n.is_named and n.type in REDIRECT_OPERATORS]


def _decoded(node: tree_sitter.Node) -> str:
    """A text node as bash reads it after quote removal, ``$'…'`` escapes decoded. The
    patterns checked on it are ASCII, and a node may split an invalid UTF-8 sequence, so
    it decodes leniently."""
    if node.type == "ansi_c_string":
        return _ansi_c(_lenient(node.text)[2:-1])
    if node.type == "concatenation":
        return "".join(_decoded(child) for child in node.children)
    return lex_word(_lenient(node.text))[0]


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
    delimiter = lex_word(_exact(parts["heredoc_start"].text))[0]
    lines = _exact(source[start : end.start_byte]).split("\n")
    if (
        end.start_byte != start and source[end.start_byte - 1 : end.start_byte] != b"\n"
        or source[end.end_byte : end.end_byte + 1] not in (b"", b"\n")
        or _exact(end.text) != delimiter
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
            text = _exact(node.text)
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
                and not _pure(_lenient(offset.group(1)))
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


# `<` and `>` inside `[ … ]` are redirections, handled by `_bracket_redirects`.
_REDIRECT_BYTES = frozenset(b"<>")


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


UNREAD_EXPANSION = "expansion in text the parser did not read"
# A `${…}` that evaluates nothing itself: a name or a special parameter, an index that is a
# number, `@` or `*`, then the end or an operator that takes a word or a pattern. What that
# word holds is scanned on its own.
_PLAIN_EXPANSION = re.compile(
    rb"\$\{#?(?:" + _NAME_BYTES + rb"(?:\[(?:[0-9]+|[@*])\])?|[0-9]+|[@*#?$!-])"
    rb"(?:[}#%/^,]|:?[-+?])"
)

# Text the grammar did not parse as an expansion that may write a variable: `${`, an
# optional `!`, a parameter, then a subscript or `=` / `:=` (#90, #119).
_UNPARSED_WRITE = re.compile(rb"\$\{!?(?:" + _NAME_BYTES + rb"|[0-9]+|[@*#?$!-])(?:\[|:?=)")
# A substring of `$#` or `$!`, up to the first `}`. `:-`, `:=`, `:?` and `:+` are other
# operators.
_SPECIAL_SUBSTRING = re.compile(rb"\$\{[#!]:(?![-=?+])([^}]*)")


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
