"""Word parts (#56): the proven literal fragments and the unresolved parts of one word.

A literal part is text bash copies verbatim from the source into what it makes of the
word; everything else (an expansion, a substitution, `$'…'`, a glob, a brace, a tilde)
is an unresolved part, and never contributes literal text. These tests check the parts
the walker gives, their invariants against ``lex_word``, and, when bash is on ``PATH``,
that every literal part does appear, in order, in what bash makes of the word.
"""

from __future__ import annotations

import itertools
import random
import shlex
import shutil
import subprocess

import pytest

import bashwalker
from bashwalker import WordPart, arithmetic, walker, words
from invariants import check_word


def parts(source: str) -> list[tuple[str | None, str, str]]:
    return [(p.text, p.source, p.quoting) for p in bashwalker.word_parts(source)]


def lit(text: str, source: str | None = None, quoting: str = "unquoted"):
    return (text, text if source is None else source, quoting)


def opaque(source: str, quoting: str = "unquoted"):
    return (None, source, quoting)


EXAMPLES = {
    # The forms the issue names.
    "pre${value}post": [lit("pre"), opaque("${value}"), lit("post")],
    "pre$(printf x)post": [lit("pre"), opaque("$(printf x)"), lit("post")],
    "pre{a,b}post": [lit("pre"), opaque("{a,b}"), lit("post")],
    "pre$value": [lit("pre"), opaque("$value")],
    "$1x": [opaque("$1"), lit("x")],
    "$@x": [opaque("$@"), lit("x")],
    # Quoting: one part per quoting, quote marks kept in the part they open or close.
    '"pre$x"': [lit("pre", '"pre', "double"), opaque('$x"', "double")],
    '"$x"': [opaque('"$x"', "double")],
    '"a$x b"': [lit("a", '"a', "double"), opaque("$x", "double"), lit(" b", ' b"', "double")],
    "'a'\"b\"": [lit("a", "'a'", "single"), lit("b", '"b"', "double")],
    "'a''b'": [lit("ab", "'a''b'", "single")],
    "''": [lit("", "''", "single")],
    '""': [lit("", '""', "double")],
    "'$x'": [lit("$x", "'$x'", "single")],
    '"*"x': [lit("*", '"*"', "double"), lit("x")],
    '"\\$x"': [lit("$x", '"\\$x"', "double")],
    '"\\a"': [lit("\\a", '"\\a"', "double")],
    "a\\*b": [lit("a*b", "a\\*b")],
    "a\\ b": [lit("a b", "a\\ b")],
    # Decoded and translated strings are not proven.
    "x$'\\x41'": [lit("x"), opaque("$'\\x41'", "ansi-c")],
    "$'abc'": [opaque("$'abc'", "ansi-c")],
    '$"msg"y': [opaque('$"msg"', "locale"), lit("y")],
    '"$\'x\'"': [opaque('"$', "double"), lit("'x'", "'x'\"", "double")],
    # Globs: the pattern characters, and a bracket expression with everything inside.
    "pre*": [lit("pre"), opaque("*")],
    "a?b": [lit("a"), opaque("?"), lit("b")],
    "x[ab]y": [lit("x"), opaque("[ab]"), lit("y")],
    "x[a\"b\"]y": [lit("x"), opaque('[a"b"]'), lit("y")],
    "a[b": [lit("a"), opaque("["), lit("b")],
    "a]b": [lit("a]b")],
    # An unquoted expansion may give `[` or `]`, so text between two of them may be
    # inside a bracket expression (`a='[' b=']'; echo ${a}mid${b}` prints `m`).
    "pre${a}mid${b}post": [lit("pre"), opaque("${a}mid${b}"), lit("post")],
    "${x}abc]": [opaque("${x}abc]")],
    "[ab$x": [opaque("[ab$x")],
    '"$a"mid"$b"': [opaque('"$a"', "double"), lit("mid"), opaque('"$b"', "double")],
    # Braces.
    "a{b,c}d{e,f}g": [lit("a"), opaque("{b,c}"), lit("d"), opaque("{e,f}"), lit("g")],
    "{a,{b,c}}x": [opaque("{a,{b,c}}"), lit("x")],
    "{1..3}": [opaque("{1..3}")],
    "a}b": [lit("a"), opaque("}"), lit("b")],
    "a{b": [lit("a"), opaque("{b")],
    # bash reads the words brace expansion makes again, so text around a brace may
    # join a name, a tilde-prefix or a quoted string: the rest of the word is unresolved.
    "{a,${x}}y": [opaque("{a,${x}}y")],
    "$y{a,b}c": [opaque("$y{a,b}c")],
    "{a,$}'x'": [opaque("{a,$}'x'")],
    "{x,=}~": [opaque("{x,=}~")],
    "~{a,b}c/x": [opaque("~{a,b}c/x")],
    "\\\\{a,b}x": [lit("\\", "\\\\"), opaque("{a,b}"), lit("x")],
    "\\{a,b}x": [lit("{a,b", "\\{a,b"), opaque("}"), lit("x")],
    "{[,x}d{],y}": [opaque("{[,x}d{],y}")],
    # Tilde: the tilde-prefix is replaced.
    "~/x": [opaque("~"), lit("/x")],
    "~user/x": [opaque("~user"), lit("/x")],
    "~": [opaque("~")],
    "a=~/b": [lit("a="), opaque("~"), lit("/b")],
    "a:~": [lit("a:"), opaque("~")],
    "a~": [lit("a~")],
    "'~'/x": [lit("~", "'~'", "single"), lit("/x")],
    # Substitutions: the inner text is never literal.
    "$((1+2))x": [opaque("$((1+2))"), lit("x")],
    "$[1+2]x": [opaque("$[1+2]"), lit("x")],
    "`printf x`post": [opaque("`printf x`"), lit("post")],
    '$(printf "a)b")post': [opaque('$(printf "a)b")'), lit("post")],
    "$(printf ')')post": [opaque("$(printf ')')"), lit("post")],
    '$(printf "$(printf y)")z': [opaque('$(printf "$(printf y)")'), lit("z")],
    '"pre$(printf x)post"': [
        lit("pre", '"pre', "double"), opaque("$(printf x)", "double"), lit("post", 'post"', "double"),
    ],
    "<(true)x": [opaque("<(true)"), lit("x")],
    "${x:-y}z": [opaque("${x:-y}"), lit("z")],
    "${#x}z": [opaque("${#x}"), lit("z")],
    "${x:-${y}}z": [opaque("${x:-${y}}"), lit("z")],
    # Forms the walker does not follow: the rest of the word is unresolved.
    "$(case x in a) printf a;; esac)post": [opaque("$(case x in a) printf a;; esac)post")],
    "$(printf a # )\n)post": [opaque("$(printf a # )\n)post")],
    "${x:-'}'}post": [opaque("${x:-'}'}post")],
    '`printf "x"`post': [opaque('`printf "x"`post')],
    "pre$(printf x": [lit("pre"), opaque("$(printf x")],
    "pre'x": [lit("pre"), opaque("'x")],
    'pre"x': [lit("pre"), opaque('"x')],
    "pre(x)post": [lit("pre"), opaque("(x)post")],
    "pre@(x)": [lit("pre"), opaque("@(x)")],
    "pre?(x)": [lit("pre"), opaque("?"), opaque("(x)")],
    "pre\\@(x)": [lit("pre"), opaque("\\@(x)")],
    # Lone `$`. bash removes a backslash-newline before it reads the word, so it may join
    # a name (`$HO\<newline>ME` is `$HOME`): the rest of the word is unresolved.
    "a$": [lit("a"), opaque("$")],
    "a\\\nb": [lit("a"), opaque("\\\nb")],
    '"$HO\\\nME"': [opaque('"$HO\\\nME"')],
    'x"a\\\nb"': [lit("x"), opaque('"a\\\nb"')],
    "$(ca\\\nse x in a)b;;esac)": [opaque("$(ca\\\nse x in a)b;;esac)")],
    # A brace may leave a `~` at the start of a word (`{,}~/z` is `~/z ~/z`).
    "{,}~/z": [opaque("{,}"), opaque("~"), lit("/z")],
    "a={,}~user/z": [lit("a="), opaque("{,}"), opaque("~user"), lit("/z")],
    # Under globstar `**/` also matches no directory (`parent/**/leaf` gives
    # `parent/leaf`), so a `/` after what may be `**` is unresolved.
    "parent/**/leaf": [lit("parent/"), opaque("*"), opaque("*"), opaque("/"), lit("leaf")],
    "parent/$x/leaf": [lit("parent/"), opaque("$x"), opaque("/"), lit("leaf")],
    "parent/{**,a}/leaf": [lit("parent/"), opaque("{**,a}"), opaque("/"), lit("leaf")],
    "a*//b": [lit("a"), opaque("*"), opaque("//"), lit("b")],
    '"*"/b': [lit("*", '"*"', "double"), lit("/b")],
    # A quoted `/` and a brace with an empty alternative do not stop `**/` matching no
    # directory (#73), and bash collapses repeated slashes after a directory a glob
    # matched, globstar off too (`p?//leaf` gives `pa/leaf`, `p?/sub//f` gives
    # `pa/sub/f`): every `/` after a part that may glob is unresolved, quoted or not.
    'parent/**"/leaf"': [
        lit("parent/"), opaque("*"), opaque("*"), opaque('"/', "double"), lit("leaf", 'leaf"', "double"),
    ],
    'parent/**"/"leaf': [
        lit("parent/"), opaque("*"), opaque("*"), opaque('"/"', "double"), lit("leaf"),
    ],
    "parent/**'/'leaf": [
        lit("parent/"), opaque("*"), opaque("*"), opaque("'/'", "single"), lit("leaf"),
    ],
    "parent/**\\/leaf": [lit("parent/"), opaque("*"), opaque("*"), opaque("\\/"), lit("leaf")],
    "parent/**{,}/leaf": [lit("parent/"), opaque("*"), opaque("*"), opaque("{,}"), opaque("/"), lit("leaf")],
    "p?//leaf": [lit("p"), opaque("?"), opaque("//"), lit("leaf")],
    "p?/sub//f": [lit("p"), opaque("?"), opaque("/"), lit("sub"), opaque("//"), lit("f")],
    "pa//s*//f": [lit("pa//s"), opaque("*"), opaque("//"), lit("f")],
    "'a/b'*'c/d'": [lit("a/b", "'a/b'", "single"), opaque("*"), lit("c", "'c", "single"),
                    opaque("/", "single"), lit("d", "d'", "single")],
    # The cost: a `/` after an unquoted expansion is unresolved too; a quoted expansion
    # or a tilde-prefix does not glob.
    "$dir/sub/file": [opaque("$dir"), opaque("/"), lit("sub"), opaque("/"), lit("file")],
    "a/b": [lit("a/b")],
    '"$x"/y': [opaque('"$x"', "double"), lit("/y")],
    "src/*.py": [lit("src/"), opaque("*"), lit(".py")],
    "src/*/x.py": [lit("src/"), opaque("*"), opaque("/"), lit("x.py")],
    "~/x/y": [opaque("~"), lit("/x/y")],
    # An unquoted expansion whose value ends in `\` makes the quoted character after it a
    # pattern character (#73: with `x='\'`, `a$x"*b"` matches the file `a\b`): the
    # quoted backslashes and the character after an unquoted expansion are unresolved.
    'a$x"*b"': [lit("a"), opaque("$x"), opaque('"*', "double"), lit("b", 'b"', "double")],
    "a$x'*b'": [lit("a"), opaque("$x"), opaque("'*", "single"), lit("b", "b'", "single")],
    "a$x\\*b": [lit("a"), opaque("$x"), opaque("\\*"), lit("b")],
    "a$x\\\\\\*b": [lit("a"), opaque("$x"), opaque("\\\\"), opaque("\\*"), lit("b")],
    "a$x'\\*b'": [lit("a"), opaque("$x"), opaque("'\\*", "single"), lit("b", "b'", "single")],
    "a$x'*b/c'": [lit("a"), opaque("$x"), opaque("'*", "single"), lit("b", "b", "single"),
                  opaque("/", "single"), lit("c", "c'", "single")],
    'a$x""\'*\'b': [lit("a"), opaque("$x"), lit("", '""', "double"), opaque("'*'", "single"), lit("b")],
    'a$x"$y""*"b': [lit("a"), opaque("$x"), opaque('"$y"', "double"), opaque('"*"', "double"), lit("b")],
    # A `\` leaves any other character alone (`\s` matches `s`).
    '$x"suffix"': [opaque("$x"), lit("suffix", '"suffix"', "double")],
    "$x'['a']'": [opaque("$x"), opaque("'['", "single"), lit("a"), lit("]", "']'", "single")],
    "$x'['a]": [opaque("$x'['a]")],
    "a${x}\\[q]": [lit("a"), opaque("${x}\\[q]")],
    'a"$x""*b"': [lit("a"), opaque('"$x"', "double"), lit("*b", '"*b"', "double")],
    "a$xb": [lit("a"), opaque("$xb")],
    "$x/y": [opaque("$x"), opaque("/"), lit("y")],
    # A subscript in `${…}` may hold a `}` (`${a[foo}bar]}` reads the key `foo}bar`).
    '"${a[foo}bar]}post"': [opaque('"${a[foo}bar]}post"')],
    "${a[0]}post": [opaque("${a[0]}post")],
    # bash 5.3 `${ cmd; }` and `${| cmd; }` hold a command, which may hold `}` (#73).
    '"${ printf %s foo}bar; }tail"': [opaque('"${ printf %s foo}bar; }tail"')],
    "pre${ printf x; }post": [lit("pre"), opaque("${ printf x; }post")],
    "pre${| REPLY=x; }post": [lit("pre"), opaque("${| REPLY=x; }post")],
    "a\\": [lit("a\\")],
    "": [],
}


@pytest.mark.parametrize("source", EXAMPLES)
def test_word_parts_examples(source):
    assert parts(source) == EXAMPLES[source]


def test_word_parts_on_walked_words():
    word = bashwalker.walk("echo pre${value}post").invocations[0].words[1]
    assert word.parts == (
        WordPart(text="pre", literal=True, source="pre", quoting="unquoted"),
        WordPart(text=None, literal=False, source="${value}", quoting="unquoted"),
        WordPart(text="post", literal=True, source="post", quoting="unquoted"),
    )
    walked = bashwalker.walk("A=pre{a,b}post echo 'x'\"y\" $(printf in)")
    assert [p.text for p in walked.assignments[0].value.parts] == ["pre", None, "post"]
    words = {w.source: w for w in walked.words}
    assert [p.text for p in words["'x'\"y\""].parts] == ["x", "y"]
    assert [p.text for p in words["$(printf in)"].parts] == [None]
    # The command inside the substitution is walked as an invocation of its own.
    assert [p.text for p in words["in"].parts] == ["in"]
    # A word the walker builds itself, not from its source, has no parts.
    assert bashwalker.Word(text="x", literal=True, source="x").parts is None


# Pieces for generated words: each is valid on its own, and together they reach every
# branch of the scanner.
PIECES = (
    "{a,$}", "{x,=}", "{~,a}", "a", "pre", "=", ":", "/", "~", "*", "?", "[", "]", "{", "}", ",", "..", "$x", "${x}",
    "${x:-y}", "$(printf x)", "`printf x`", "$((1+2))", "'q'", '"d"', '"$x"', '"a$x"',
    "$'\\x41'", '$"t"', "\\*", "\\$", "\\\n", "{a,b}", "$", "#", "!", "%", "é", "<(true)",
    "'/'", '"/"', "\\/", "{,}", "**", "'*'", "\\\\", '"\\\\"', '"${ printf %s x}y; }"',
    "${| REPLY=x; }",
)
# Generated paths (#73), over names the bash check creates (`PATH_FILES`): a component
# is a name, a glob or an unquoted expansion, maybe followed by a quoted pattern
# character (which an expansion's trailing `\` may turn into a pattern), a quoted name or
# an empty brace alternative; a separator is a `/` written any way.
NAMES = ("d", "e", "", "")
COMPONENT_HEADS = ("d", "e", "?", "*", "**", "$x", "${x}", '"$x"')
COMPONENT_TAILS = (
    "", "", "", "", "", '"*"', "'*'", "\\*", '"?"', "'['", '"]"', "\\\\", '"\\\\"', '""', "'e'", "{,}",
)
SEPARATORS = ("/", "//", "'/'", '"/"', "\\/", '"/"/', "'//'", "{,}/", "/{,}")


def _generated_paths(count: int, seed: int) -> list[str]:
    rng = random.Random(seed)

    def component() -> str:
        return rng.choice(NAMES) + rng.choice(COMPONENT_HEADS) + rng.choice(COMPONENT_TAILS)

    words = []
    for _ in range(count):
        word = component()
        for _ in range(rng.randint(1, 3)):
            word += rng.choice(SEPARATORS) + component()
        words.append(word)
    return words


def _generated(count: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    return ["".join(rng.choice(PIECES) for _ in range(rng.randint(1, 6))) for _ in range(count)]


@pytest.mark.parametrize("source", list(EXAMPLES) + _generated(3000, 56) + _generated_paths(500, 73))
def test_word_parts_invariants(source):
    word = bashwalker.make_word(source)
    assert word.source == source
    assert word.parts == bashwalker.word_parts(source)
    check_word(word)


def test_word_parts_nesting_is_bounded():
    source = "$(" * 3000 + "x" + ")" * 3000 + "post"
    assert [p.literal for p in bashwalker.word_parts(source)] == [False]


# Values each variable takes in the bash check: splitting, glob and brace characters.
VALUES = ("", "a b", "[", "]", "*", "?", "{a,b}", "~", "'", '"', "\\", "PRE")
FILES = ("m", "a", "abc", "preApost", "x", "q", "parent/leaf", "pa/leaf", "pa/sub/f", "a\\b")
# Files the generated paths match (`_generated_paths`), some under names that end in `\`.
PATH_FILES = tuple("/".join(names) for names in itertools.product("de", repeat=3)) + (
    "d\\e/e", "e\\e/d", "d/d\\e/e", "e/e\\e/d",
)
# Options a trusted line may set (ADR-0010) that change what pathname expansion makes.
OPTIONS = ("", "shopt -s globstar; ")


def _bash_fields(
    tmp_path, source: str, values: dict[str, str], options: str = ""
) -> list[str] | None:
    script = options
    script += "".join(f"{name}={shlex.quote(value)}; " for name, value in values.items())
    script += f"printf '%s\\0' {source}"
    run = subprocess.run(
        [shutil.which("bash"), "--norc", "--noprofile", "-c", script],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": "/home/h"},
        timeout=10,
    )
    if run.returncode != 0:
        return None
    return run.stdout.split("\0")[:-1]


def _may_start_at_root(source: str) -> bool:
    """Whether bash may read the word as an absolute path: its first literal text starts
    with `/`, or a part before it that may give nothing or a `/` holds one or is one."""
    for part in bashwalker.word_parts(source):
        if part.literal:
            if part.text:
                return part.text.startswith("/")
        elif "/" in part.source or part.source[0] in "~<>":
            return True
        elif part.source[0] not in "$`{\"":
            return False  # a glob, which gives at least one character
    return False


# A word never starts with an unquoted `#`, which starts a comment; one that starts with
# `/` would glob the whole file system.
BASH_WORDS = [
    s
    for s in list(EXAMPLES) + _generated(150, 191) + _generated_paths(400, 73)
    if s and "\n" not in s and s[0] != "#" and not _may_start_at_root(s)
]


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash on PATH")
def test_literal_parts_appear_in_what_bash_makes(tmp_path):
    """Against the real bash: whatever the variables hold, every literal part's text
    appears, in order, in the fields bash makes of the word (joined), and a word with only
    literal parts is exactly their text."""
    for name in FILES + PATH_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
    failures = []
    for source, options in itertools.product(BASH_WORDS, OPTIONS):
        literals = [p.text for p in bashwalker.word_parts(source) if p.literal]
        for x, y in zip(VALUES + ("**",), VALUES[3:] + VALUES[:3] + ("**",)):
            values = {"x": x, "y": y, "value": x, "a": x, "b": y}
            fields = _bash_fields(tmp_path, source, values, options)
            if fields is None:
                continue  # bash refused the word (`${x:?}`-like errors, bad substitution)
            half = len(fields) // 2
            if source.count("{") == 1 and "{,}" in source and fields[:half] == fields[half:]:
                # `{,}` makes two words alike, which bash expands alike: each half of the
                # fields holds the literal parts (`parent/**{,}/leaf`, #73). A quoted
                # `{,}` makes no two halves alike to drop (`$x'{,}'` with `x='a b'`).
                fields = fields[:half]
            joined = "".join(fields)
            at = 0
            for text in literals:
                found = joined.find(text, at)
                if found < 0:
                    failures.append((options, source, values["x"], fields, literals))
                    break
                at = found + len(text)
            if bashwalker.make_word(source).literal and fields != ["".join(literals)]:
                failures.append((options, source, values["x"], fields, literals))
    # One failure per word and option is enough to show it.
    shown = {(f[0], f[1]): f for f in failures}
    assert not shown, "\n".join(map(repr, shown.values()))


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash on PATH")
def test_literal_parts_do_not_prove_the_word_survives(tmp_path):
    """A literal part says what bash puts in the word, not that a word is left: under
    nullglob a pattern that matches nothing is removed, literal text and all."""
    assert [p.text for p in bashwalker.word_parts("missing*")] == ["missing", None]
    assert _bash_fields(tmp_path, "missing* end", {}, "shopt -s nullglob; ") == ["end"]
    assert _bash_fields(tmp_path, "missing* end", {}) == ["missing*", "end"]


@pytest.mark.parametrize("source, literal", [
    ("@\\\n(foo)", []),  # with extglob on, bash 5.3.9 gives the file `foo`
    ("+\\\n\\\n(foo)", []),
    ("a!\\\n(foo)", ["a"]),
    ("a@\\\nb", ["a@"]),  # no `(` after it: ordinary text
])
def test_a_continued_extglob_operator_is_not_literal(source, literal):
    """#108: bash joins the operator to its `(` before it reads the pattern."""
    parts = bashwalker.word_parts(source)
    assert [p.text for p in parts if p.literal] == literal
    assert "".join(p.source for p in parts) == source


@pytest.mark.parametrize(
    ("source", "in_double", "piece"),
    [
        ("ab", False, ("plain", 1, "a")),
        ("$x", False, ("plain", 1, "$")),
        (r"\ab", False, ("escape", 2, "a")),
        ("\\", False, ("escape", 1, "\\")),
        ("\\\nb", False, ("continuation", 2, "")),
        (r"'a\'b", False, ("single", 4, "a\\")),
        (r"$'a\'b'c", False, ("ansi-c", 7, r"a\'b")),
        ("'ab", False, ("unclosed", 3, "ab")),
        (r"$'ab\'", False, ("unclosed", 6, r"ab\'")),
        ('"a"', False, ("double", 1, "")),
        ('"', True, ("double", 1, "")),
        # In double quotes only these are escaped, and `'` is text.
        (r"\ab", True, ("plain", 1, "\\")),
        (r"\$b", True, ("escape", 2, "$")),
        ("\\\nb", True, ("continuation", 2, "")),
        ("\\", True, ("plain", 1, "\\")),
        ("'a'", True, ("plain", 1, "'")),
        ("$'a'", True, ("plain", 1, "$")),
    ],
)
def test_the_shared_reader_knows_bash_quoting(source, in_double, piece):
    assert words._piece_at(source, 0, in_double) == piece


def test_the_scanners_stay_as_coarse_as_they_were():
    """The shared reader must not make a scanner excuse more (#193)."""
    assert arithmetic._may_split("$'a")  # not closed: still an unquoted `$`
    assert words._text_specials(r"$'\x24")
    # `$$` is the process ID, so the quote after it is an ordinary one, which `\'` ends.
    assert walker._regex_unproven(r"$$'a\'<b")
    assert not walker._regex_unproven(r"$'a\'<b'")
    assert words._unquoted_any(r"$'a\'<b'", "<")
