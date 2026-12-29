"""Rule 1 for run-time values in arithmetic.

bash evaluates some values as arithmetic, and an array subscript in such a value runs
its command substitutions: with X='a[$(id)]' in the environment, `echo $((X))` runs
`id`. Checked against bash 5.3, these evaluate a value as arithmetic: `$(( ))`, `$[ ]`,
`(( ))`, `for (( ))`, `let`, the numeric tests of `[[ ]]`, array subscripts (also in
names given to builtins and `-v` tests), `${…:off:len}`, and assignments to an integer
variable: one declared `-i`, or one of bash's own (`RANDOM`, `OPTIND`, …).

The rule is ultra-strict (decided on #12 after eight review rounds kept finding ways
around narrower ones): arithmetic is trusted only when it is literal numbers. Any name,
`$` or backtick in an arithmetic text or an array index, any `-i` declaration, any write
to one of bash's integer variables, any declaration or destination whose name the
walker cannot read, and any indirect `${!name}` make the tree untrusted.
"""

from __future__ import annotations

import re

import tree_sitter

from bashwalker.checks import (
    DECLARATION_BUILTINS,
    NAMEREF_BUILTINS,
    UNREADABLE,
    _ASSIGNMENT_WORD,
    _VARIABLE_WRITERS,
    _destinations,
    _skip_prefixes,
    _time_reserved,
)
from bashwalker.grammar import _iter_nodes, _lenient, _node_text, _opening, parse_source
from bashwalker.words import _NAME, _is_descriptor_token, lex_word, make_word

# bash's own integer variables: an assignment to one evaluates the value as arithmetic.
_BASH_INTEGERS = frozenset(
    ("RANDOM", "SRANDOM", "LINENO", "SECONDS", "EPOCHSECONDS", "BASHPID", "PPID", "UID", "EUID",
     "BASH_SUBSHELL", "OPTIND", "MAILCHECK", "HISTCMD")
)
_INT_CONSTANT = re.compile(r"(?<![\w$])(?:0[xX][0-9A-Fa-f]+|[0-9]+#[0-9A-Za-z@_]+|[0-9]+)(?![\w#])")
UNPROVEN_ARITHMETIC = "arithmetic on a value the walker cannot prove is a number"
_PURE_ARITHMETIC = re.compile(r"[\s0-9+\-*/%<>=!&|^~?:,()]*")
_ARITHMETIC_TESTS = ("-eq", "-ne", "-lt", "-le", "-gt", "-ge")

# `${!x*}`, `${!x@}`, `${!a[@]}`, `${!a[*]}` list names or keys and evaluate nothing.
_DEFAULT_ASSIGNMENT = re.compile(r"\$\{(" + _NAME + r")(?:\[[^\]]*\])?:?=")
_INDIRECT_LISTING = re.compile(r"\$\{!" + _NAME + r"(?:[*@]|\[[*@]\])\}$")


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


_ELEMENT_FORM = re.compile(_NAME + r"\[[^\[\]*?]*\]")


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


# The writers whose options take data: an argument that gives no word, or several, moves
# the words after it. In the others only words that must be literal come before a name.
_SHIFTED_BY_AN_ARGUMENT = ("read", "mapfile", "readarray")


def _unproven_arithmetic(
    root: tree_sitter.Node, source: bytes, max_parse_seconds: float
) -> bool:
    """``source`` is the text ``root`` was parsed from."""
    for node in _iter_nodes(root):
        if _unproven_node(node, source, max_parse_seconds):
            return True
    return False


def _unproven_node(node: tree_sitter.Node, source: bytes, max_parse_seconds: float) -> bool:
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
        root = parse_source(test, max_parse_seconds).root_node
        return _unproven_arithmetic(root, test, max_parse_seconds)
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
        text = _lenient(source[_opening(source, node) : node.end_byte])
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
        keyword = _node_text(node.children[0]) if node.children else ""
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
        if head in DECLARATION_BUILTINS:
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
    token = re.split(r"[\s;&|()<>]", _lenient(source[start:end]))[-1]
    match = re.fullmatch(r"\{" + _NAME + r"\[(.*)\]\}", token, re.S)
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
_WRITTEN_NAME = re.compile(r'"?' + _NAME + r'(?:\[[^\]$`"\\]*\])?\+?=')
_DECLARED_NAME = re.compile(_NAME + r"(?:\[.*\])?\+?", re.S)
_ARRAY_LITERAL = re.compile(_NAME + r"(?:\[[^\]]*\])?\+?=\(")


def _unproven_declaration(keyword: str, words: list[tuple[str, bool, str]]) -> bool:
    """A declaration that may make bash evaluate arithmetic: `-i`, an option or name the
    walker cannot read, a name that is one of bash's integer variables, an element whose
    index is not literal numbers, or a value bash may reparse as a compound assignment.
    `declare -p`/`-f` only display. Each word is (text, literal, source as written)."""
    pairs = [(text, literal) for text, literal, _ in words]
    if keyword in NAMEREF_BUILTINS and _display_only(pairs):
        return False
    options = [text for text, literal in pairs if literal and text.startswith(("-", "+"))]
    # Bash reparses a value as a compound assignment, whose keys it evaluates, with `-a`
    # (`declare -a "a=$X"`, also export/readonly), or with declare/typeset/local on a name
    # that may already be an array (`b=(); declare 'b=([X]=1)'`). Only an unquoted
    # `name=(` is the grammar's array, whose keys the array rule checks; any other value
    # that may start with `(` (quoted, or from `$`, `` ` ``, `~` or `{`) is not proven.
    arrays = keyword in NAMEREF_BUILTINS or any(o[0] == "-" and ("a" in o or "A" in o) for o in options)
    functions = any(o[0] == "-" and "f" in o for o in options)  # `export -f my-func`
    for text, literal, source in words:
        if text.startswith(("-", "+")):
            # `-i` adds the integer attribute; `+i` removes it.
            if not literal or (keyword in NAMEREF_BUILTINS and text[0] == "-" and "i" in text[1:]):
                return True  # `declare -i x`, `declare "$opt" x`
            continue
        if not literal and not _WRITTEN_NAME.match(source):
            # Judged as written: `export OPT"$s"=…` lexes to `OPT…=` but may name OPTIND.
            return True  # `export "$name=$value"`: the name is not known
        name, equals, value = text.partition("=")
        if literal and not functions and not _DECLARED_NAME.fullmatch(name):
            return True  # `declare -a {a='([X]=1)',b}`: brace expansion makes the name
        if arrays and equals and not _ARRAY_LITERAL.match(source):
            written = _ASSIGNMENT_WORD.match(source)  # `x[2]=$v`: only the value counts
            value_literal = not lex_word(source[written.end() :])[1] if written else literal
            if not value_literal or value.startswith(("$", "`", "(", "~", "{")):
                return True  # `declare -a "a=$X"`, `declare -a 'a=([X]=1)'`
        name = name.removesuffix("+")  # `OPTIND+=…` appends
        if name.split("[", 1)[0] in _BASH_INTEGERS:
            return True  # `export OPTIND=$X`: bash evaluates the value
        if not all(_index_pure(i) for i in _element_indexes(name)):
            return True
    return False
