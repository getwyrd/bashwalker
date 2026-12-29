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
from collections.abc import Iterable

import tree_sitter

from bashwalker.bash_data import (
    DECLARATION_BUILTINS,
    NAMEREF_BUILTINS,
    _ARITHMETIC_TESTS,
    _BASH_INTEGERS,
    _SHIFTED_BY_AN_ARGUMENT,
    _VARIABLE_WRITERS,
)
from bashwalker.checks import (
    UNREADABLE,
    _ASSIGNMENT_WORD,
    _destinations,
    _displays_only,
    _skip_prefixes,
)
from bashwalker.facts import Invocation, Word
from bashwalker.grammar import (
    _Scan,
    _ancestors,
    _iter_nodes,
    _join_touching,
    _lenient,
    _node_text,
    _opening,
)
from bashwalker.words import _NAME, lex_word, make_word

_INT_CONSTANT = re.compile(r"(?<![\w$])(?:0[xX][0-9A-Fa-f]+|[0-9]+#[0-9A-Za-z@_]+|[0-9]+)(?![\w#])")
_PURE_ARITHMETIC = re.compile(r"[\s0-9+\-*/%<>=!&|^~?:,()]*")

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


_ELEMENT_FORM = re.compile(_NAME + r"\[[^\[\]*?]*\]")


def _names(words: Iterable[Word]) -> list[tuple[str, bool, str]]:
    """Each word as (text, literal, source), literal when bash expands nothing in it but its
    brackets: an element name like `a[0]` is a name, not a glob. Only one element `name[…]`
    can expand to nothing but a name without brackets; `a*` may expand to a file named
    `a[$(id)]`."""
    return [
        (w.text, w.literal or (
            bool(_ELEMENT_FORM.fullmatch(w.text)) and lex_word(w.source)[1] == {"glob"}
        ), w.source)
        for w in words
    ]


def _unproven_compound_keys(array: tree_sitter.Node) -> bool:
    """Whether a compound assignment `([k]=v …)` has a key that is not literal numbers.
    Bash reads an element that starts with an unquoted `[` and holds a `=` as `[key]=v`,
    the key up to the matching `]`; the key is read from the source as written, so any
    quote, expansion or nested bracket in it counts as not proven (`[${X:-1]x}]=v`)."""
    # `[b[0]+$1]=1` parses as several touching pieces.
    for element in _join_touching(array.named_children):
        text = "".join(map(_node_text, element))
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


def _in_double_bracket(node: tree_sitter.Node, scan: _Scan) -> bool:
    """Inside `[[ ]]`, whose numeric tests evaluate arithmetic (`[ ]` and `test` do not)."""
    for above in _ancestors(node, scan):
        if above.type == "test_command":
            return bool(above.children) and above.children[0].type == "[["
    return False


def _unproven_arithmetic(
    root: tree_sitter.Node, source: bytes, invocations: Iterable[Invocation], scan: _Scan
) -> bool:
    """``source`` is the text ``root`` was parsed from, ``invocations`` the commands the
    walk read from it. What a command's words mean is judged on those, so that no check
    reads another command than the walk reports (#190); the rest is judged on the tree."""
    return any(_unproven_node(node, source, scan) for node in _iter_nodes(root, scan)) or any(
        map(_unproven_command, invocations)
    )


def _unproven_node(node: tree_sitter.Node, source: bytes, scan: _Scan) -> bool:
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
    if kind == "test_command" and _node_text(node).startswith("[[") and any(
        e in _node_text(node) for e in _WORD_EXPANSIONS
    ) and any(
        d.type == "test_operator" and _node_text(d) in _ARITHMETIC_TESTS
        for d in _iter_nodes(node, scan)
    ):
        return True  # `[[ ~ -eq 0 ]]`: the grammar reads `~` as an operator, bash as $HOME
    if kind == "binary_expression" and any(
        c.type == "test_operator" and _node_text(c) in _ARITHMETIC_TESTS for c in node.children
    ) and _in_double_bracket(node, scan):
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
    return False


def _indexes_unproven(names: Iterable[tuple[str, bool, str]]) -> bool:
    """Whether a name, whose array index bash evaluates, cannot be read or has an index that
    is not literal numbers."""
    return any(
        not literal or not all(map(_index_pure, _element_indexes(text)))
        for text, literal, _ in names
    )


def _unproven_command(invocation: Invocation) -> bool:
    """Whether bash may evaluate arithmetic the walker cannot prove in a command's words."""
    words = invocation.words
    if invocation.kind != "command":
        # The keyword, and any piece the grammar ran on into it (`export"$x"`).
        keywords = (*DECLARATION_BUILTINS, *_UNSET)
        keyword = next(k for k in keywords if words[0].source.startswith(k))
        joined = words[0].source[len(keyword) :]
        operands = ([make_word(joined)] if joined else []) + list(words[1:])
        if invocation.kind == "unset":
            return _indexes_unproven(_names(operands))
        return _unproven_declaration(keyword, operands)
    i = _skip_prefixes(list(words), invocation.time_reserved)
    if i == UNREADABLE:
        return True  # `command -"$opt" let X`: the command after it may be any
    if i is None or i >= len(words):
        i = None  # nothing runs: no word, or `command -v`/`-V`
    sources = [w.source for w in words]
    if "coproc" in sources[:1] + (sources[i : i + 1] if i is not None else []):
        return True  # `coproc let X`, `time coproc let X`: the walker does not look into coproc
    if "[[" in sources:
        # `time [[ X -eq 0 ]]`, `time [[ -v a[X] ]]`: the grammar parses `[[` as a word
        # here and may split the conditional at `&&`, so it cannot be read.
        return True
    # Words before the command that are assignments (`time RANDOM=$X`): bash makes them, so
    # they are judged as declarations are.
    assigned = [w for w in words[:i] if _ASSIGNMENT_WORD.match(w.source)]
    if assigned and _unproven_declaration("export", assigned):
        return True
    if i is None:
        return False
    # A non-literal command word (`"$cmd" X`) may be any command, `eval` and `let`
    # included: like `eval`, it is opaque to the walker, and callers treat it so
    # (`may_rewire_stdin` is true for it).
    head = words[i].text
    if head in DECLARATION_BUILTINS:
        return _unproven_declaration(head, list(words[i + 1 :]))
    operands = _names(words[i + 1 :])
    if head == "let":
        return any(not _word_pure(source) for _, _, source in operands)
    if head == "unset":
        return _indexes_unproven(operands)
    if head in ("test", "["):
        if any(_may_split(source) and not literal for _, literal, source in operands):
            return True  # `test $OP`, `test "$@"`, `test {-v,a[X]}`, `test *`
        # `test -v "$name"`, `test -v 'a[x]'`, `test "$op" 'a[X]'`: $op may be -v
        return any(
            (word == "-v" or not literal) and _indexes_unproven([target])
            for (word, literal, _), target in zip(operands, operands[1:])
        )
    if head in _VARIABLE_WRITERS:
        if head in _SHIFTED_BY_AN_ARGUMENT and any(
            not literal and _may_split(source) for _, literal, source in operands
        ):
            # `read -p $x -p 'a[X]'`: when `$x` is empty the second `-p` is the prompt
            # and `a[X]` is the name, whose index bash evaluates (#168).
            return True
        names, dynamic = _destinations(head, [(text, literal) for text, literal, _ in operands])
        if dynamic:
            return True  # `read "$1"`: may name an element or an integer variable
        return any(
            # `wait -p OPTIND` unsets the variable first, which removes its integer
            # attribute, then stores the process ID as text (#16). An index is still
            # evaluated (`wait -p 'a[X]'`).
            (head != "wait" and name.split("[", 1)[0] in _BASH_INTEGERS)
            or not all(map(_index_pure, _element_indexes(name)))
            for name in names
        )
    return False


# The keywords of the grammar's `unset_command`.
_UNSET = ("unsetenv", "unset")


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


def _may_split(source: str) -> bool:
    """Whether a word as written may become several words: an unquoted expansion (split),
    `"$@"`, `"${a[@]}"` or `${!p*}` even quoted, or an unquoted brace or glob (`{-v,a[X]}`,
    `*`). Callers excuse a glob that ``_names`` judged an element name."""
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


def _unproven_declaration(keyword: str, operands: list[Word]) -> bool:
    """A declaration that may make bash evaluate arithmetic: `-i`, an option or name the
    walker cannot read, a name that is one of bash's integer variables, an element whose
    index is not literal numbers, or a value bash may reparse as a compound assignment.
    `declare -p`/`-f` only display."""
    if _displays_only(keyword, operands):
        return False
    words = _names(operands)
    options = [text for text, literal, _ in words if literal and text.startswith(("-", "+"))]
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
