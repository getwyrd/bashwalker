"""The differential parser test (#7): the walker against `bash -n`, shfmt and bash's own
reprint, on generated command lines.

For each line bash accepts and the walker reports as a trusted tree, every simple command
an oracle sees must be among the walker's invocations, and every word the walker calls
literal must have the oracle's literal text. Anything else is a failure: a command the
walker does not report, or a word it calls literal that bash expands. A line whose
reprint loses its markers escaped the wrapper and fails too. Differences that are not
security-relevant are listed with a reason in ``differential/known.toml``.

The test runs only with ``BASHWALKER_DIFFERENTIAL=1`` (CI's ``differential`` job), and then
a missing tool or a sandbox that cannot be set up is a failure, never a skip.
``BASHWALKER_DIFFERENTIAL_LINES`` and ``BASHWALKER_DIFFERENTIAL_SEED`` change how many
lines are generated and from which seed.
"""

from __future__ import annotations

import os
import random
import re
import subprocess
import tomllib
from collections import Counter
from pathlib import Path

import pytest

import bashwalker
import oracle
from bashwalker import bash_data

ENABLED = os.environ.get("BASHWALKER_DIFFERENTIAL") == "1"
LINES = int(os.environ.get("BASHWALKER_DIFFERENTIAL_LINES", "1500"))
SEED = int(os.environ.get("BASHWALKER_DIFFERENTIAL_SEED", "7"))
KNOWN = tomllib.loads((Path(__file__).parent / "differential" / "known.toml").read_text())

pytestmark = pytest.mark.skipif(not ENABLED, reason="set BASHWALKER_DIFFERENTIAL=1")


# --- generator -----------------------------------------------------------------------

NAMES = ["echo", "cat", "ls", "rm", "git", "printf", "sudo", "x", "a-b", "./run", "/bin/ls"]
PLAIN = ["a", "b", "file.txt", "-rf", "--x", "/tmp/y", "a=b", "x:y", "1", "a~b", "@", "%"]


def word(rng: random.Random, depth: int) -> str:
    pick = rng.randrange(18)
    if pick < 5:
        return rng.choice(PLAIN)
    return [
        lambda: f"'{rng.choice(PLAIN)} {rng.choice(PLAIN)}'",
        lambda: f'"{rng.choice(PLAIN)} $v"',
        lambda: f'"{rng.choice(PLAIN)}"',
        lambda: "$v",
        lambda: "${v:-d}",
        lambda: f"$({line(rng, depth + 1)})" if depth < 2 else "$(id)",
        lambda: f"`{rng.choice(NAMES)} {rng.choice(PLAIN)}`",
        lambda: "*.c",
        lambda: "~/x",
        lambda: "\\$x",
        lambda: "$'a\\tb'",
        lambda: rng.choice(PLAIN) + rng.choice(["'q'", '"q"', "\\ q"]),
        lambda: "{a,b}",
    ][pick - 5]()


def redirect(rng: random.Random) -> str:
    return rng.choice([">f", "2>&1", "<f", ">>/tmp/o", "2>/dev/null", "<<<w", "&>log", ">|f"])


def simple(rng: random.Random, depth: int) -> str:
    parts = []
    if rng.random() < 0.15:
        parts.append(f"V={word(rng, depth)}")
    parts.append(rng.choice(NAMES))
    for _ in range(rng.randrange(4)):
        parts.append(word(rng, depth))
    if rng.random() < 0.3:
        parts.insert(rng.randrange(1, len(parts) + 1), redirect(rng))
    return " ".join(parts)


def line(rng: random.Random, depth: int = 0) -> str:
    kind = rng.randrange(10)
    if kind < 4 or depth >= 2:
        return simple(rng, depth)
    inner = line(rng, depth + 1)
    return [
        lambda: f"{inner} {rng.choice(['&&', '||', ';', '|', '|&'])} {simple(rng, depth)}",
        lambda: f"{{ {inner}; }}",
        lambda: f"( {inner} )",
        lambda: f"if {simple(rng, depth)}; then {inner}; fi",
        lambda: f"for i in a b; do {inner}; done",
        lambda: f"{simple(rng, depth)} <<E\n{word(rng, depth)} $(id)\nE",
    ][kind - 4]()


TEST_OPERATORS = ["-n", "-z", "-f", "-d", "!"]
COMPARISONS = ["=", "!=", "==", "-eq", "-lt"]


def bracket_test(rng: random.Random) -> str:
    """A `[ … ]` test, which bash runs as the command `[` (#30); a redirect, if any,
    goes after the `]` (inside, `<`/`>` is a redirection the walker flags)."""
    shape = rng.randrange(4)
    if shape == 0:
        body = f"{rng.choice(TEST_OPERATORS)} {word(rng, 2)}"
    elif shape == 1:
        body = f"{word(rng, 2)} {rng.choice(COMPARISONS)} {word(rng, 2)}"
    elif shape == 2:
        body = f"{word(rng, 2)} {rng.choice(COMPARISONS)} {word(rng, 2)} -a -n {word(rng, 2)}"
    else:
        body = word(rng, 2)
    test = f"[ {body} ]"
    if rng.random() < 0.3:
        test += f" {redirect(rng)}"
    return rng.choice([test, f"{test} && {simple(rng, 2)}", f"if {test}; then {simple(rng, 2)}; fi"])


def operator_argument(rng: random.Random) -> str:
    """A command with a test's operator among its arguments: the grammar may read what
    follows the operator as a regex, up to a later `)`, `]` or `}`."""
    parts = [rng.choice(NAMES)] + [word(rng, 2) for _ in range(rng.randrange(3))]
    parts.insert(rng.randrange(1, len(parts) + 1), rng.choice(["==", "=~", "=", "!="]))
    body = " ".join(parts)
    if rng.random() < 0.7:
        body += f"{rng.choice(['; ', ' && ', ' || ', ' | ', chr(10)])}{simple(rng, 2)}"
    return rng.choice([body, f"{body} ]", f"{body} }}", f"({body})", f"x=$({body})", f'echo "$({body})"', f"cat <({body})"])


def dash_before_heredoc(rng: random.Random) -> str:
    """A `-` before a here-doc, which the grammar leaves out of the tree (#254)."""
    after = f" {rng.choice(['2>f', '<f'])}" if rng.random() < 0.2 else ""
    return f"{simple(rng, 2)} -{after}{rng.choice([' ', ''])}<<E\n{rng.choice(PLAIN)}\nE"


def escaped_blank(rng: random.Random) -> str:
    """A word with an escaped blank at its start or after a quoted part, which the grammar
    may leave out of the tree (#255)."""
    words = [rng.choice(NAMES)] + [word(rng, 2) for _ in range(rng.randrange(3))]
    escaped = rng.choice(["", "", "'q'", '"q"', "$v", "q"]) + rng.choice(["\\ ", "\\\t"])
    words.insert(rng.randrange(len(words) + 1), escaped + rng.choice(PLAIN))
    return " ".join(words)


def braces_command(rng: random.Random) -> str:
    """`{}` as a command or an argument, alone or next to others (#256)."""
    braces = rng.choice(["{}", "{}", f"{rng.choice(NAMES)} {{}}", "{} >f"])
    parts = [braces] + [simple(rng, 2) for _ in range(rng.randrange(3))]
    rng.shuffle(parts)
    return rng.choice([" && ", "; ", " | "]).join(parts)


def joined_bang(rng: random.Random) -> str:
    """`!` before a command, joined to it or not (#257)."""
    name = rng.choice(NAMES)
    command = f"!{rng.choice(['', '', ' '])}{rng.choice([name, repr(name), f'$v{name}', '$v'])}"
    return rng.choice(["{0} {1}", "{0} {1}; {2}", "{2} && {0} {1}", "( {0} {1} )"]).format(
        command, word(rng, 2), simple(rng, 2))


def generated() -> list[str]:
    rng = random.Random(SEED)
    lines = [line(rng) for _ in range(LINES)]
    # From their own stream, so adding them leaves the lines above unchanged.
    tests = random.Random(SEED + 1)
    lines += [bracket_test(tests) for _ in range(max(LINES // 10, 20))]
    operators = random.Random(SEED + 2)
    lines += [operator_argument(operators) for _ in range(max(LINES // 10, 20))]
    dashes = random.Random(SEED + 3)
    lines += [dash_before_heredoc(dashes) for _ in range(max(LINES // 10, 20))]
    blanks = random.Random(SEED + 4)
    lines += [escaped_blank(blanks) for _ in range(max(LINES // 10, 20))]
    braces = random.Random(SEED + 5)
    lines += [braces_command(braces) for _ in range(max(LINES // 10, 20))]
    bangs = random.Random(SEED + 6)
    lines += [joined_bang(bangs) for _ in range(max(LINES // 10, 20))]
    return list(dict.fromkeys(lines))


# --- comparison ----------------------------------------------------------------------


def walker_commands(walked: bashwalker.Walk) -> list[tuple]:
    out = []
    for invocation in walked.invocations:
        words = invocation.words
        if not words or not words[0].source:
            continue  # no command word: an assignment or redirect alone
        if invocation.kind == "declaration" or (words[0].literal and words[0].text == "let"):
            out.append((words[0].text,))
            continue
        texts = tuple(w.text if w.literal else None for w in words)
        # `time` is a reserved word to bash and a command word to the grammar.
        while texts[:1] == ("time",) and len(texts) > 1:
            texts = texts[1:]
            if texts[:1] == ("-p",):
                texts = texts[1:]
        out.append(texts)
    return out


def compatible(walker: tuple, other: tuple) -> bool:
    """The walker's command can be the oracle's: same length, and every word the walker
    calls literal is literal with the same text in the oracle."""
    if len(walker) != len(other):
        return False
    return all(w is None or w == o for w, o in zip(walker, other))


@pytest.mark.parametrize("text", [
    "! ! echo ran", "time ! echo ran", "time -p ! echo ran", "! ! { echo ran; }",
    "time if echo ran; then :; fi", "time for i in 1; do echo ran; done",
])
def test_bash_runs_the_command_after_a_reserved_word(tmp_path, text):
    """#167: the grammar takes the reserved word for the command."""
    import subprocess

    ran = subprocess.run(
        [oracle._tool("bash"), "--norc", "--noprofile", "-c", text],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, input="",
        capture_output=True, text=True, timeout=10,
    )
    assert ran.stdout == "ran\n", (text, ran)
    assert bashwalker.walk(text).untrusted, text


def differences(walker: list[tuple], other: list[tuple]) -> list[str]:
    if len(walker) < len(other):
        return [f"walker reports {len(walker)} commands, oracle {len(other)}: {other}"]
    # A one-to-one matching (augmenting paths): first-fit would give a walker command to
    # the wrong oracle command when two are compatible.
    owner: dict[int, int] = {}  # walker index -> oracle index

    def assign(i: int, seen: set[int]) -> bool:
        for j, mine in enumerate(walker):
            if j in seen or not compatible(mine, other[i]):
                continue
            seen.add(j)
            if j not in owner or assign(owner[j], seen):
                owner[j] = i
                return True
        return False

    unmatched = [other[i] for i in range(len(other)) if not assign(i, set())]
    return [f"oracle command {c} not among the walker's {walker}" for c in unmatched]


@pytest.mark.parametrize("text", [
    "x=; read -p $x -p 'a[X]'", "x=; read -d $x -d 'a[X]'", "read -p $(true) -p 'a[X]'",
    "set --; read -p \"$@\" -p 'a[X]'", "shopt -s nullglob; read -p zz* -p 'a[X]'",
])
def test_bash_evaluates_a_name_an_empty_argument_moved(tmp_path, text):
    """#168: the argument gives no word, so the next option is it and `a[X]` is the name."""
    import subprocess

    ran = subprocess.run(
        [oracle._tool("bash"), "--norc", "--noprofile", "-c", text],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin", "X": "b[$(echo ran >&2)0]"}, input="line\n",
        capture_output=True, text=True, timeout=10,
    )
    assert "ran" in ran.stderr, (text, ran)
    assert bashwalker.walk(text).untrusted, text


def check(text: str) -> list[str]:
    if text in KNOWN.get("lines", {}):
        return []
    try:
        walked = bashwalker.walk(text)
    except bashwalker.ParseRefused:
        return []  # refused is the worst case already
    if walked.untrusted or not oracle.bash_accepts(text):
        return []
    mine = walker_commands(walked)
    problems = []
    shfmt = oracle.shfmt_commands(text)
    if shfmt is not None:
        problems += [f"shfmt: {p}" for p in differences(mine, shfmt)]
    try:
        reprint = oracle.reprint_commands(text)
    except oracle.Escaped as escaped:
        return problems + [f"reprint: escaped the wrapper ({escaped})"]
    if reprint is not None:
        problems += [f"bash reprint: {p}" for p in differences(mine, reprint)]
    return problems


# Lines whose commands are all `p N`, a probe that notes where its stdin comes from, or
# `q N`, one that then fails. bash runs every probe of every line.
STDIN_LINES = [
    "p 1; p 2 | p 3",
    "p 1 | p 2 | p 3 && p 4",
    "p 1 | p 2 | q 3 || p 4 | p 5; p 6",
    "p 1 | p 2 | { p 3 && p 4; }",
    "{ p 1 | p 2 | p 3 && p 4; } <f",
    "p 1 <<E | p 2 && p 3\nx\nE",
    "p 1 <<E | p 2 | p 3 && p 4 | p 5\nx\nE",
    "q 1 <<E || p 2 | p 3\nx\nE",
    "p 1 <<E | p 2 | p 3 | p 4 && p 5\nx\nE",
    "p 1 | p 2 | p 3 && p 4 | p 5 | p 6 && p 7",
    "p 1 <<<x <<E && p 2\ny\nE",
    "p 1 | p 2 <<E && p 3\nx\nE",
    # What `exec` changes (#202).
    "p 1 | exec p 2 2>/dev/null",
    "p 1 | { exec -a n </dev/null; p 2; }; p 3",
    "exec <f; p 1; p 2 | p 3",
    "exec 2>/dev/null; p 1; p 2 | p 3",
    "exec 3<&0 4<f; p 1; exec 0<&4; p 2; exec 0<&3; p 3",
    "exec 3<&0-; p 1",
    "exec -z <f; p 1",
    "shopt -s execfail; exec nosuch <f; p 1",
    "(exec <f; p 1); p 2; exec <f & p 3; exec <f | p 4; p 5 \"$(exec <f; p 6)\"; p 7",
    "p 1 | p 2 | p 3 && exec <f\np 4",
    "p 1 <<E | p 2 && exec <f\nx\nE\np 3",
    "p 1 | p 2 <<E && exec <f\nx\nE\np 3",
    "p 1 | p 2 <<E | q 3 || exec <f\nx\nE\np 4",
    "exec <<E && p 1\nx\nE\np 2",
    "{ exec <f; } 3<<E && p 1\nx\nE",
    "for i in 1 2; do p 1; exec <f; done; p 2",
    "p 1; f() { exec <f; }; f; p 2",
    "exec <f; p 1 <<<x",
    # Moving descriptor 0 away: bash does not put it back.
    ": 3<&0-; p 1",
    "{ p 1; } 3<&0-; p 2",
    "(: 3<&0-); p 1; : 3<&0; p 2",
    "f() { :; } 3<&0-; f; p 1",
]


def stdin_seen_by_bash(tmp_path, text: str) -> list[tuple[str, str]]:
    """Each probe bash ran for ``text`` and what its descriptor 0 is, `outer` for the stdin
    the shell was given. The lines are this file's own, so no sandbox."""
    import subprocess

    probe = tmp_path / "p"
    probe.write_text(
        '#!/bin/sh\nprintf "%s %s\\n" "$1" "$(readlink /proc/$$/fd/0)" >>"$PROBE_LOG"\n'
        'case $0 in */q) exit 1 ;; esac\n'
    )
    probe.chmod(0o755)
    (tmp_path / "q").symlink_to(probe)
    log = tmp_path / "log"
    log.write_text("")
    (tmp_path / "f").write_text("f\n")
    (tmp_path / "outer").write_text("outer\n")
    with open(tmp_path / "outer") as outer:
        subprocess.run(
            [oracle._tool("bash"), "--norc", "--noprofile", "-c", text + "\nwait"],
            env={"PATH": f"{tmp_path}:/usr/bin:/bin", "PROBE_LOG": str(log)}, stdin=outer,
            cwd=tmp_path, capture_output=True, timeout=10,
        )
    seen = [entry.split(" ", 1) for entry in log.read_text().splitlines()]
    return [(n, "outer" if at == str(tmp_path / "outer") else at) for n, at in seen]


@pytest.mark.parametrize("text", STDIN_LINES)
def test_stdin_is_where_bash_reads_from(tmp_path, text):
    walked = bashwalker.walk(text)
    assert walked.untrusted == ()
    kinds = {}
    for invocation in walked.invocations:
        words = [w.text for w in invocation.words]
        at = next((i for i, word in enumerate(words[:-1]) if word in ("p", "q")), None)
        if at is not None:
            kinds[words[at + 1]] = invocation.stdin.kind
    seen = stdin_seen_by_bash(tmp_path, text)
    assert {name for name, _ in seen} == set(kinds)
    for name, at in seen:
        if kinds[name] == "terminal":
            assert at == "outer", (text, name)
        elif kinds[name] == "pipe":
            assert at.startswith("pipe:"), (text, name)
        elif kinds[name] == "literal":
            assert at != "outer", (text, name)


def test_tools_are_available():
    for name in ("bash", "shfmt", "bwrap"):
        oracle._tool(name)
    assert oracle.bash_reprint("echo hi") is not None, "the sandbox could not be set up"


def test_escape_is_detected():
    with pytest.raises(oracle.Escaped):
        oracle.bash_reprint(":; }; g() { :")
    with pytest.raises(oracle.Escaped):
        oracle.bash_reprint(":; }; f() { :;")


# Lines that change how bash reads or runs the commands after them
# (GHSA-hc72-48v8-pvg7), with the output that shows the change in this bash, and the
# output bash gives without the option line. The walker must report each as untrusted.
MODE_PROBES = [
    # (line, flags, with the change, without it)
    ("set -o history\nset -H\necho hi\necho !!", [], "hi\necho hi\n", "hi\n!!\n"),
    ("set -o posix\ntime -p echo x", [], "EXTERNAL -p echo x\n", "x\n"),
    ("set -k\necho a=b c", [], "c\n", "a=b c\n"),
    ("eval 'set -k'\necho a=b c", [], "c\n", "a=b c\n"),
    ("shopt -u interactive_comments\necho a #b", ["-i"], "a #b\n", "a\n"),
    ("enable -n command\ncommand echo x", [], "EXTERNAL echo x\n", "x\n"),
]


@pytest.mark.parametrize("line,flags,changed,plain", MODE_PROBES)
def test_option_changes_are_real_and_untrusted(tmp_path, line, flags, changed, plain):
    import subprocess

    # External `time` and `command` programs that show when bash runs them instead of
    # the reserved word (POSIX mode) or the builtin (`enable -n`).
    for name in ("time", "command"):
        fake = tmp_path / name
        fake.write_text('#!/bin/sh\necho EXTERNAL "$@"\n')
        fake.chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "HOME": str(tmp_path)}

    def run(text: str) -> str:
        return subprocess.run(
            ["bash", "--norc", "--noprofile", *flags, "-c", text], env=env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        ).stdout

    assert run(line) == changed
    assert run(line.split("\n", 1)[1]) == plain
    assert bashwalker.walk(line).untrusted, line


@pytest.mark.parametrize("name", ["PS4", "POSIXLY_CORRECT", "BASH_XTRACEFD"])
@pytest.mark.parametrize("command", [
    "echo @", "echo @=x", ": @", "type @", "cd @", "x=@", "a=(@)", "[ -v @ ]", "test -n @",
    "printf %s @", "printf -v line %s @", "printf 'x%d%%n' @", "read -p @ line <<<x",
    "read -d @ line <<<x", "mapfile -d @ line <<<x", "getopts @ line -a", "ls @",
    "command echo @", "cat <<<@", "export NAME=@",
])
def test_a_trusted_line_that_names_a_variable_leaves_it_alone(tmp_path, command, name):
    """#39: these lines were untrusted for spelling the name. bash writes nothing to it."""
    text = command.replace("@", name)
    assert not bashwalker.walk(text).untrusted, text
    show = f"declare -p {name} 2>&1"
    script = f"before=$({show}); {text} >/dev/null 2>&1; after=$({show}); " \
        '[ "$before" = "$after" ] && builtin echo same'
    import subprocess

    ran = subprocess.run(
        [oracle._tool("bash"), "--norc", "--noprofile", "-c", script],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=10,
    )
    assert ran.stdout == "same\n", (text, ran)


@pytest.mark.parametrize("text", [
    "x=; read -p $x -p POSIXLY_CORRECT <<<hello",
    "x=; read -d $x -d POSIXLY_CORRECT <<<hello",
    "x=; mapfile -d $x -d POSIXLY_CORRECT <<<hello",
    'set --; read -p "$@" -p POSIXLY_CORRECT <<<hello',
    'x=POSIXLY_CORRECT; e=; read -p $e -p "$x" <<<hello',
    "! ! read POSIXLY_CORRECT <<<hello",
    "time ! read POSIXLY_CORRECT <<<hello",
])
def test_a_write_the_words_do_not_show_is_untrusted(tmp_path, text):
    """#39: the expansion gives no word, so the option after it is its argument and the
    name is a destination; or the grammar takes a reserved word for the command."""
    import subprocess

    ran = subprocess.run(
        [oracle._tool("bash"), "--norc", "--noprofile", "-c",
         f'{text}\n[ -n "${{POSIXLY_CORRECT+x}}" ] && echo written'],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=10,
    )
    assert ran.stdout == "written\n", (text, ran)
    assert "a shell option that changes how bash reads the line is set" in (
        bashwalker.walk(text).untrusted
    ), text


def test_bash_xtracefd_closes_a_terminal_stdin_and_is_untrusted():
    # Unsetting BASH_XTRACEFD closes the descriptor it names. On a terminal (read and
    # write) bash accepts 0, so the shell's stdin is closed while the walk would say
    # `terminal` (#35). A pipe is read-only, and bash refuses it as a trace file.
    import pty
    import subprocess

    line = "BASH_XTRACEFD=0; unset BASH_XTRACEFD; read -t 1 x; echo status=$?"

    def run(text: str) -> str:
        primary, secondary = pty.openpty()
        try:
            return subprocess.run(
                ["bash", "--norc", "--noprofile", "-c", text], stdin=secondary,
                capture_output=True, text=True, timeout=10,
            ).stdout
        finally:
            os.close(primary)
            os.close(secondary)

    assert run(line) == "status=1\n"  # read fails: stdin is closed
    assert run("read -t 1 x; echo status=$?") != "status=1\n"  # timeout, not EBADF
    assert bashwalker.walk(line).untrusted, line


@pytest.mark.parametrize("name", ["OPTIND", "MAILCHECK", "RANDOM", "SECONDS"])
def test_wait_p_removes_the_integer_attribute(tmp_path, name):
    """#16: `wait -p` unsets the variable before it writes, so a later write to it is text:
    with the attribute, bash would evaluate the value and run the substitution in it."""
    text = f"sleep 0 & wait -n -p {name}"
    assert not bashwalker.walk(text).untrusted, text
    script = f"{text}; {name}=$X; builtin echo \"${name}\""
    import subprocess

    ran = subprocess.run(
        [oracle._tool("bash"), "--norc", "--noprofile", "-c", script],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin", "X": "a[$(echo ran >&2)0]"}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=10,
    )
    assert (ran.stdout, ran.stderr) == ("a[$(echo ran >&2)0]\n", ""), ran


@pytest.mark.parametrize("name", ["сurl", "aс", "éa", "1a"])
def test_assignment_to_a_non_identifier_is_a_command_and_untrusted(name):
    # #57: bash runs `NAME=1 echo x` as the command `NAME=1` when NAME is not an
    # identifier; the grammar reads it as a prefix assignment to `echo`.
    import subprocess

    def run(text: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            # The bash first on the caller's PATH (CI's matrix bash), not the system one
            # the restricted PATH would find.
            [oracle._tool("bash"), "--norc", "--noprofile", "-c", text],
            env={"PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
        )

    line = f"{name}=1 echo ran"
    ran = run(line)
    assert (ran.returncode, ran.stdout) == (127, "")  # command not found: `NAME=1`
    assert run("v=1 echo ran").stdout == "ran\n"
    assert any("not a bash identifier" in f for f in bashwalker.walk(line).untrusted), line


@pytest.mark.parametrize("text, commands", [
    ("0<<<w B=2 echo ran", [("echo", "ran")]),
    ("A=1 0<<<w B=2 echo ran", [("echo", "ran")]),
    ("0<<<w echo ran", [("echo", "ran")]),
])
def test_a_here_string_descriptor_hides_no_command(text, commands):
    assert oracle.reprint_commands(text) == commands
    walked = bashwalker.walk(text)
    assert walked.untrusted or walker_commands(walked) == commands, text


def test_generated_lines_agree_with_the_oracles():
    failures = {}
    for text in generated():
        problems = check(text)
        if problems:
            failures[text] = problems
    summary = Counter(p.split(":")[0] for ps in failures.values() for p in ps)
    shown = "\n".join(f"{t!r}\n    " + "\n    ".join(ps) for t, ps in list(failures.items())[:15])
    assert not failures, f"{len(failures)} lines disagree {dict(summary)}:\n{shown}"


# A lone `$` before a blank, which the grammar joins to the next word (#143): in a
# here-string and a file redirect, before the command and after it. Each has the commands
# bash's reprint must show; the walker reports the same, or an untrusted tree.
LONE_DOLLAR = [
    ("<<<$ echo ran", [("echo", "ran")]),
    ("<<< $ echo ran", [("echo", "ran")]),
    ("<<<$\techo ran", [("echo", "ran")]),
    (">$ echo ran", [("echo", "ran")]),
    ("<$ echo ran", [("echo", "ran")]),
    ("cat <<<$ echo", [("cat", "echo")]),
    ("cat >$ echo", [("cat", "echo")]),
    ("<<<a$ echo ran", [("echo", "ran")]),
    ('<<<"$" echo ran', [("echo", "ran")]),
    ("<<<\\$ echo ran", [("echo", "ran")]),
    ("cat >a$ echo", [("cat", "echo")]),
]


@pytest.mark.parametrize("text, commands", LONE_DOLLAR)
def test_a_lone_dollar_hides_no_command(text, commands):
    assert oracle.reprint_commands(text) == commands
    walked = bashwalker.walk(text)
    assert walked.untrusted or walker_commands(walked) == commands, text
    assert check(text) == []


@pytest.mark.parametrize("text", [
    'echo "$x $(date)"', 'echo " $(date)"', 'echo "$(date) $(ls -l)"', 'echo "$x `date`"',
    'git commit -m "$x $(date)"', 'echo "$x\t${y:-$(date)}"', 'printf %s "${x} $((1 + 2))"',
])
def test_a_blank_before_an_expansion_in_double_quotes_hides_no_command(text):
    """#203: trusted, and every command is reported."""
    walked = bashwalker.walk(text)
    assert walked.untrusted == ()
    assert len(walked.invocations) == len(oracle.reprint_commands(text))
    assert check(text) == []


# Lines with line continuations, which the walker removes before parsing (#118, proposal
# 0002). They are untrusted, so the generated-lines test skips them; here each simple
# command's words, as the walker reads them, must be bash's, one for one. No word here
# expands, so bash's reprint gives every word's text.
CONTINUED = [
    "printf '%s\\n' al\\\npha",
    "ec\\\nho a\\\nb c",
    "A=x\\\ny printenv A",
    "A=x\\\ny B=z\\\np printenv A B",
    "export A=x\\\ny B=1",
    "expo\\\nrt A=1",
    "cat 1\\\n2>/dev/null </dev/null",
    "cat <<<al\\\npha x",
    "echo al\\\n'pha' \"x\\\ny\"",
    "for i in al\\\npha; do echo i; done",
    "echo a \\\n b",
    "printf ok\\\n",  # at the very end of the line
]


@pytest.mark.parametrize("text", CONTINUED)
def test_words_across_line_continuations_are_bash_s(text):
    walked = bashwalker.walk(text)
    assert "backslash-newline" in walked.untrusted
    assert UNREMOVED_REASON not in walked.untrusted, text  # normalized, not walked as written
    mine = sorted(
        tuple(w.text for w in i.words) for i in walked.invocations if i.kind != "declaration"
    )
    bash = sorted(c for c in oracle.reprint_commands(text) if c[:1] != ("export",))
    assert mine == bash, text


def test_a_trailing_line_continuation_is_removed_by_bash_c():
    """#136: `bash -c` ends the text after a trailing backslash-newline, removes the pair and
    runs the rest, as the walker reads it (proposal 0002). The reprint above cannot show
    this: there the line has more text after it."""
    import subprocess

    text = "printf '<%s>' ok\\\n"
    ran = subprocess.run(
        [oracle._tool("bash"), "--norc", "--noprofile", "-c", text],
        env={"PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=10,
    )
    assert (ran.returncode, ran.stdout) == (0, "<ok>")
    walked = bashwalker.walk(text)
    assert [w.text for w in walked.invocations[0].words] == ["printf", "<%s>", "ok"]


@pytest.mark.parametrize("text", [
    "printf x >o\\\nut",
    "printf x >\\\nout",
    "printf x 1\\\n>out",
    "printf x >\"o\\\nut\"",
    "printf x >'o'\\\nut",
    "cat </dev/nu\\\nll >o\\\nut",
])
def test_a_redirect_target_across_a_line_continuation_is_bash_s(text, tmp_path):
    """#171: the reprint above gives a command's words, not its redirects. bash creates the
    file the walker names."""
    subprocess.run(
        ["bash", "--norc", "--noprofile", "-c", text], cwd=tmp_path, check=True,
        env={"PATH": os.environ["PATH"]}, stdin=subprocess.DEVNULL, timeout=10,
    )
    walked = bashwalker.walk(text)
    assert UNREMOVED_REASON not in walked.untrusted
    targets = {r.operator: r.target.text for r in walked.redirects}
    assert [targets.pop(">")] == [f.name for f in tmp_path.iterdir()] == ["out"]
    # bash fails on an input it cannot open, so the one it opened is `/dev/null`.
    assert targets == ({"<": "/dev/null"} if "<" in text else {})


UNREMOVED_REASON = "backslash-newline the walker could not remove"


# `shopt` options the walker does not know, on purpose: setting one makes the tree untrusted.
UNLISTED_SHOPT = {
    "array_expand_once", "bash_source_fullpath", "complete_fullquote", "login_shell",
    "restricted_shell",
}
# `shopt` options the walker knows that bash 5.1 does not have; 5.2 and 5.3 have them all.
NEW_SHOPT = {"globskipdots", "noexpand_translation", "patsub_replacement", "varredir_close"}


def test_bash_data_matches_the_bash_that_runs():
    """#187: what `bash_data` says about builtins, reserved words, options, `[[ ]]` operators,
    integer variables and the largest descriptor. A new bash release shows here what to
    look at."""
    def run(script: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "--norc", "--noprofile", "-c", script],
            capture_output=True, text=True, env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
        )

    def first_words(script: str) -> set[str]:
        return {line.split()[0] for line in run(script).stdout.splitlines()}

    assert first_words("compgen -b") == bash_data._BUILTINS
    assert first_words("compgen -k") == bash_data._RESERVED_WORDS
    assert first_words("set -o") == set().union(*bash_data._SET_NAMES_SAFE.values())
    options, listed = first_words("shopt"), set().union(*bash_data._SHOPT_NAMES_SAFE.values())
    assert listed - options in (set(), NEW_SHOPT)
    unlisted = options - listed
    assert {n for n in unlisted if not re.fullmatch(r"compat\d+", n)} <= UNLISTED_SHOPT
    letters = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    unary = {f"-{c}" for c in letters if "syntax error" not in run(f"[[ -{c} x ]]").stderr}
    assert unary == bash_data._TEST_UNARY
    integers = first_words(
        'for n in $(compgen -v); do case ${!n@a} in *i*) echo $n ;; esac; done'
    )
    assert integers and integers <= bash_data._BASH_INTEGERS
    most = int(bash_data._MAX_DESCRIPTOR)
    assert run(f"echo y {most + 1}>&1").stdout == f"y {most + 1}\n"
    assert run(f"echo y {most}>&1").stdout != f"y {most}\n"
