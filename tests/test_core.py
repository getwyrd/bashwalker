"""The walker's facts, rule by rule (numbered as in nl-shell's ``policy-gate/v1``).

These tests check what the walker proves about a command, never whether the command is
allowed: that is the caller's policy. Each fact that is not proven must come back as the
worst case (``unknown`` stdin, a non-literal word, an untrusted tree, ``ParseRefused``).
"""

from __future__ import annotations

import ast
import dataclasses
import itertools
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import tree_sitter
import tree_sitter_bash

import bashwalker
from bashwalker import arithmetic, continuations, core, grammar, reasons, walker

# Rule 1: one input per feature tree-sitter-bash reads differently from bash.
UNTRUSTED = {
    "if true; then": "missing token",
    "case x in": "syntax error",
    "echo a\\\nb": "backslash-newline",
    "cat <<\\E\nx\nE": "here-doc delimiter",
    'cat <<E"F"\nx\nEF': "here-doc delimiter",
    "cat <<$'E'\nx\nE": "here-doc delimiter",
    "cat <<-E\n\tx\nE": "<<-",
    "cat <<A <<B\na\nA\nb\nB": "more than one here-doc",
    "ls ?(a)": "extglob",
    "ls *(a)": "extglob",
    "ls +(a)": "extglob",
    "ls @(a)": "extglob",
    "ls !(a)": "extglob",
    "echo ${ echo x; }": "${ }",
    "echo ${| REPLY=x; }": "${ }",
    "[ x > y ]": "inside [ ]",
    # Forms bash runs that the grammar does not parse (checked against bash 5.3).
    "echo `echo \\`sudo id >&3\\``": "backtick substitution nested",
    "cat <<E\n`sudo id >&3`\nE": "backtick in an unquoted here-doc body",
    "a `id` `rm -rf ~`": "backtick substitutions the parser merged",
    "a `b`  `c` d": "backtick substitutions the parser merged",
    # In backticks bash drops the backslash of `\$`, `\\` and `\<newline>` before it parses
    # the command there, also in single quotes; the grammar reads the text as written
    # (#122, bash 5.3.9: the first passes `ab`, the third `a\b`, the fourth `a$b`).
    "printf %s `printf %s 'a\\\nb'`": "backslash bash removes in a backtick",
    "printf %s `printf %s 'a\\\\\nb'`": "backslash bash removes in a backtick",
    "printf %s `printf %s 'a\\\\b'`": "backslash bash removes in a backtick",
    "printf %s `printf %s 'a\\$b'`": "backslash bash removes in a backtick",
    'echo `echo "\\$HOME"`': "backslash bash removes in a backtick",
    # In double quotes `\"` loses its backslash too (bash 5.3.9 passes `a"b`).
    """printf %s "`printf %s 'a\\"b'`\"""": "backslash bash removes in a backtick",
    """printf %s " `printf %s 'a\\"b'`\"""": "backslash bash removes in a backtick",  # blank first
    "inside [ ]": "word the parser read across whitespace",
    "HOME=/dev <<<$x\nif git push origin main; then :; fi": "continued across a line break",
    "declare -a 'x[$(touch m)]=1'": "subscript bash evaluates",
    "export \"x[$i]=1\"": "subscript bash evaluates",
    "declare -a >/dev/null 'x[$(touch m)]=1'": "subscript bash evaluates",
    "unset 'a[$(touch m)0]'": "unset operand with a subscript",
    "unset >/dev/null 'm[$(touch m)]'": "unset operand with a subscript",
    "unset -v a[$i]": "unset operand with a subscript",
    # Quoted text bash later reads as a variable reference evaluates its subscript
    # (checked against bash 5.3; each runs `touch`).
    "printf -v 'a[$(touch m)0]' x": "subscript with a substitution",
    "read 'a[$(touch m)0]' <<<x": "subscript with a substitution",
    "test -v 'a[$(touch m)0]'": "subscript with a substitution",
    "[[ -v 'a[$(touch m)0]' ]]": "subscript with a substitution",
    "let \"a[\\$(touch m)0]\"": "subscript with a substitution",
    "declare -n r='a[$(touch m)0]'; r=1": "subscript with a substitution",
    "i='a[$(touch m)]'; echo $((i))": "subscript with a substitution",
    "printf -v 'a[b[0]+$(touch m)0]' x": "subscript with a substitution",
    # Here-doc bodies the grammar reads elsewhere than bash (#58, #70; bash 5.3): bash
    # reads the body from the line after the operator's line, and ends it only on a line
    # that is exactly the delimiter.
    "cat <<E |\nabc\nE\nwc -c": "here-doc body the parser did not place",
    "cat <<E &&\nabc\nE\ntrue": "here-doc body the parser did not place",
    "cat <<E\nhi\nE \nE": "here-doc delimiter line",
    "cat <<E\nhi\n E\nE": "here-doc delimiter line",
    # bash reads a carriage return as body text, which the grammar's body node skips like
    # a blank; the feed is built from that node, so it would lose the CR (#74).
    "cat <<E\n\rhello\nE": "here-doc body the parser did not place",
    "cat <<E\n\rE\nE": "here-doc body the parser did not place",  # bash: `\rE` is a body line
    # Inside a substitution too: the newlines that end the command line are the ones
    # after the operator, not the substitution's own (#74).
    "x=$(cat <<E |\nabc\nE\nwc -c\n)": "here-doc body the parser did not place",
    # A test token's role is where bash reads it (#74; bash 5.3 rejects each of these):
    # a unary operator takes the next word whatever it is, and a word in operator position
    # that bash does not know as one is a syntax error.
    "[[ -a -a -a ]]": "[[ ]] test bash does not parse",
    "[[ -a -nt -b ]]": "[[ ]] test bash does not parse",
    "[[ -f x -nt y ]]": "[[ ]] test bash does not parse",
    "[[ -q x ]]": "[[ ]] test bash does not parse",
    "[[ a -a b ]]": "[[ ]] test bash does not parse",
    "[[ -f == x ]]": "[[ ]] test bash does not parse",
    "[[ -x == -y ]]": "[[ ]] test bash does not parse",  # `-x` takes `==` as its file
    # bash skips a line break only before or after a whole term.
    "[[ -n\nx ]]": "[[ ]] test bash does not parse",
    "[[ a\n-nt b ]]": "[[ ]] test bash does not parse",
    "[[ x =~ a<b ]]": "[[ ]] comparison side the walker cannot split",
    "[[ == =~ < ]]": "[[ ]] comparison side the walker cannot split",
    "[[ x =~ (a)<b ]]": "[[ ]] comparison side the walker cannot split",
    "[[ x =~ \\(< ]]": "[[ ]] comparison side the walker cannot split",
    "[[ x =~ '('<) ]]": "[[ ]] comparison side the walker cannot split",
    "[[ x =~ a(('(' ]]": "[[ ]] comparison side the walker cannot split",  # bash: no `)`
    "[[ x =~ $${v:-<} ]]": "[[ ]] comparison side the walker cannot split",  # `$$`, then `<`
    "[[ x =~ $[ ]]": "[[ ]] comparison side the walker cannot split",
    # bash 5.3 runs `id` and evaluates `foo` and `X` as arithmetic (#74, Codex round 6).
    "[[ x =~ (`id`) ]]": "[[ ]] comparison side the walker cannot split",
    "[[ x =~ ${v:-`id`} ]]": "[[ ]] comparison side the walker cannot split",
    "[[ -foo -eq +X ]]": "arithmetic on a value",
    "printf '[%s]' <<E a\rb\nhello\nE": "here-doc argument the parser split",
    "cat | ! :": "`!` after a pipe",  # bash 5.3: syntax error near `!`
    "cat <<E | ! : \"a\nb\"\nhello\nE": "`!` after a pipe",
    # Construct words the grammar splits where bash does not (#58; bash 5.3 reads one word).
    "case 'a|b' in a\\|b) :;; esac": "construct word the parser split",
    "[[ x == a\\|b ]]": "[[ ]] test the walker cannot split into words",
    "for f in x\ry; do :; done": "construct word the parser split",
    "[[ a == ( b ) ]]": "[[ ]] comparison with no word on its right",
    # The right side of a comparison must be one bash word between blanks (bash 5.3:
    # `"b"|c` is one regex, `b&&c` is `b`, `&&`, `c`; a newline there is an error).
    "[[ c =~ \"b\"|c ]]": "[[ ]] test the walker cannot split into words",
    "[[ b = b&&c ]]": "[[ ]] comparison side the walker cannot split",
    "[[ b = b||c ]]": "[[ ]] comparison side the walker cannot split",
    "[[ a ==\n a ]]": "[[ ]] comparison side the walker cannot split",
    "[[ a == # c\n a ]]": "[[ ]] comparison side the walker cannot split",
    "[[ a =~\n a ]]": "[[ ]] comparison side the walker cannot split",
    # bash 5.3 reads `]]#x` as one word (`#` starts a comment only at a word's start), so
    # the test has no end; and `#x` where an operand belongs is a comment (#82).
    "[[ -1 ]]#x": "]] that does not end a word",
    "[[ x == y ]]#c": "]] that does not end a word",
    "[[ -1 =~ #comment\n]]": "[[ ]] comparison side the walker cannot split",
    "[[ ]] ]]": "]] that does not end a word",
    "[[ x || ]] ]]": "]] that does not end a word",
    "true && ]]": "]] as a command name",
    "]] x": "]] as a command name",
    # A word after a redirect target that bash does not split where the grammar does.
    "cat </dev/null y\rz": "redirect operand the parser split",
    # `$$'` inside a regex's `${…}` is the PID and a plain quote; bash 5.3 rejects the
    # unmatched quote (#82).
    "[[ x =~ ${v:-$$'a\\'b'} ]]": "[[ ]] comparison side the walker cannot split",
    # `>&2>f`: the `2` is the target of `>&`, so the last redirect is stdout's (#82).
    "cat >&2>/dev/null": "target of the one before",
    "cat 2>&2>/dev/null": "target of the one before",
    "cat >& 2>/dev/null": "target of the one before",
    # A carriage return after a target is part of bash's filename (#82).
    "cat </dev/null\r y": "redirect target the parser ends",
    # bash 5.3 reads a number past INT_MAX as a word: `echo y 2147483648>&2` prints it.
    "echo y 2147483648>&2": "redirect descriptor bash reads as a word",
    "[[ a == #x ]]": "syntax error",  # the grammar fails here itself
    "declare -a 'x[b[0]+$(touch m)0]=1'": "subscript with a substitution",
    "a['$(touch m)0']=1": "subscript with a substitution",
    "v='x'; printf '%s' \"${v@P}\"": "@P",
    ": \"${a[@]@P}\" ${!p@P}": "@P",
    "command unset 'a[$(touch m)0]'": "unset operand with a subscript",
    ": $(( '$(touch m)0' ))": "arithmetic context",
    "\"unset\" 'a[$(touch m)0]'": "unset operand with a subscript",
    "printf -v $'a[\\444(touch m)0]' x": "subscript with a substitution",
    "PS4='$(touch m)'; set -x; :": "bash runs as code",
    "printf -v PS4 '%s' x; set -x; :": "bash runs as code",
    "printf -vPS4 x": "bash runs as code",
    "read PS4 <<<x": "bash runs as code",
    "declare PROMPT_COMMAND=x": "bash runs as code",
    "BASH_ENV=./e bash -c :": "bash runs as code",
    "command declare -n r=PS4; r=x; set -x; :": "nameref",
    "f() { local -n r=PS4; r=x; }": "nameref",
    "declare -gn r=PS4": "nameref",
    "printf -v $'a[$\\0ignored''(touch m)0]' x": "subscript with a substitution",
    "printf -v $'a[$\\c@x''(touch m)0]' x": "subscript with a substitution",
    "MAILPATH='/tmp/m?$(touch m)'": "bash runs as code",
    "FCEDIT=x fc": "bash runs as code",
    "printf -v $'PS\\064' x; set -x; :": "bash runs as code",
    "read $'P\\x534' <<<x": "bash runs as code",
    "for PS4 in x; do set -x; :; done": "bash runs as code",
    "select PS1 in a; do :; done": "bash runs as code",
    "read -aPS4 <<<x; set -x; :": "bash runs as code",
    "x='a['; x+='$(touch m)]'; : $((x))": "assigned text holding a substitution",
    "x=$'\\x24(touch m)'": "assigned text holding a substitution",
    "x='a[$'; x+='(touch m)0]'; : $((x))": "assigned text holding a substitution",
    'x="a[$"; x+="(touch m)0]"; : $((x))': "assigned text holding a substitution",
    'x="a[\\$"; x+="(touch m)0]"; : $((x))': "assigned text holding a substitution",
    'x=a\\$; y=$x"(touch m)0]"; : $((y))': "assigned text holding a substitution",
    "o=p; command \"-$o\" exec </tmp/payload; bash": "prefix with an option",
    "shopt -s expand_aliases\nalias x='exec <<<payload'\nx\nbash": "alias definition",
    "command alias x=y": "alias definition",
    "BASH_ALIASES[bash]='exec <<<x; bash'": "bash runs as code",
    "BASH_CMDS[ls]=/tmp/evil; ls": "bash runs as code",
    ": \"${PS4:=$X}\"; set -x; :": "bash runs as code",
    "for PS4 in x; do :; done": "bash runs as code",
    "hash -p /tmp/evil ls; ls": "hash -p",
    "enable -n command; command echo x": "enable with a builtin name",
    "enable -n builtin; builtin echo x": "enable with a builtin name",
    "enable echo": "enable with a builtin name",
    "enable -- echo": "enable with a builtin name",
    "enable $x": "enable with a builtin name",
    "command enable -n test": "enable with a builtin name",
    "BASH_XTRACEFD=0; unset BASH_XTRACEFD; read x": "BASH_XTRACEFD",
    "unset BASH_XTRACEFD": "BASH_XTRACEFD",
    "unset -v 'BASH_XTRACEFD'": "BASH_XTRACEFD",
    "read BASH_XTRACEFD": "BASH_XTRACEFD",
    "printf -v BASH_XTRACEFD 0": "BASH_XTRACEFD",
    "export BASH_XTRACEFD=0": "BASH_XTRACEFD",
    "for BASH_XTRACEFD in 0; do :; done": "BASH_XTRACEFD",
    ": ${BASH_XTRACEFD:=0}": "BASH_XTRACEFD",
    ": {BASH_XTRACEFD}>/dev/null": "BASH_XTRACEFD",
    'printf %n "$v"': "cannot prove is a number",
    'printf "%-5ln|" x "$v"': "cannot prove is a number",
    "printf %n BASH_XTRACEFD": "BASH_XTRACEFD",
    "command $'enable' -n command; command echo x": "enable with a builtin name",
    "enable -- -x; -x": "enable with a builtin name",
    "enable -n -- -x": "enable with a builtin name",
    "enable -p echo": "enable with a builtin name",
    "enable -d x": "enable with a builtin name",
    "printf -v $\"PS4\" x; set -x; :": "bash runs as code",
    "declare a['$(touch m)0']=1": "subscript with a substitution",
    "a[$'\\x24(touch m)0']=1": "subscript with a substitution",
    "printf -v $'a[\\x24(touch m)0]' x": "subscript with a substitution",
    "printf -v a$'\\x5b\\044(touch m)0]' x": "subscript with a substitution",
}

# Inputs that, together, hold every named node kind of the pinned grammar.
KIND_COVERAGE = [
    "for ((i=0; i<3; i++)); do echo $i; done",
    "echo $(( a ? b : c )) $(( (1+2) )) $(( -x )) $(( x++ ))",
    "[[ $x =~ ^a ]] && [[ -n x ]] && [ -f x ]",
    'echo $"x" ${a[0]} ${x:-y} $? {a,b}',
    "case x in @(a|b)) :;; esac",
    "a=(1 2); b=1 c=2; ! true",
    "echo x 2>&1 # comment",
    "cat <<E\n$x y\nE",
    "cat <<<x",
    "echo 'a' \"b $c\"",
    "unset a; export b=1",
    "echo {1..3}; a=$\"x\"",
    "a | b; c && (d) || { e; }; if f; then g; elif h; then i; else j; fi; "
    "while k; do l; done; for x in 1; do m; done; case x in y) n;; esac; "
    "fn() { o; }; echo $(p) `q`; export R=1; unset S",
    "until a; do b; done; select x in 1; do c; done; coproc d; function g { :; }",
    "echo ${x/a/b} ${x#a} ${#x} ${!x} $'a\\n' a[1]=2 <(ls) >(cat)",
    "cat <<'E'\nx\nE",
    "echo $((1 << 2)) $[1+1]; declare -a x=(); local y; readonly z",
    "x+=1; echo ~ ~/x a*b [ab] \\$x; echo \"${x}\"; time ls",
    "echo \"$(echo \"x\")\"; ((x = 1)); [[ ( a == b ) ]]; [ ! -f x ]",
    "cat 3<x 4>&- {fd}>y &>z &>>w >|v <>u",
]

R4_OPERATORS = ("<", ">", ">>", ">|", "&>", "&>>", "<>", ">&", "<&")
R4_DESCRIPTORS = ("", "0", "1", "2", "3", "{fd}")
R4_TARGETS = ("0", "1", "-", "3", "$x", "out.txt", "~/f", "/dev/null", "../x", '"$f"', "fd/3")


def corpus() -> list[str]:
    redirects = [
        f"echo x {fd}{op}{target}"
        for op, fd, target in itertools.product(R4_OPERATORS, R4_DESCRIPTORS, R4_TARGETS)
    ]
    return list(UNTRUSTED) + KIND_COVERAGE + redirects


def tree_counts(command: str) -> tuple[int, set[str]]:
    tree = core.parse_source(command.encode("utf-8", "surrogatepass"))
    count, kinds, stack = 0, set(), [tree.root_node]
    while stack:
        node = stack.pop()
        if node.is_named:
            kinds.add("ERROR" if node.is_error else node.type)
            if node.type in core.SIMPLE_KINDS or grammar._is_bracket_test(node):
                count += 1  # `[ … ]` runs the command `[` (#30)
        stack.extend(node.children)
    return count, kinds


def grammar_kinds() -> set[str]:
    language = tree_sitter.Language(tree_sitter_bash.language())
    return {
        language.node_kind_for_id(i)
        for i in range(language.node_kind_count)
        if language.node_kind_is_named(i) and language.node_kind_is_visible(i)
    }


# --- Rule 1 --------------------------------------------------------------------------


@pytest.mark.parametrize("command", list(UNTRUSTED))
def test_rule1_names_each_feature(command):
    found = bashwalker.walk(command).untrusted
    assert any(UNTRUSTED[command] in f for f in found), (command, found)


LONE_DOLLAR = "lone `$` the parser joined to the word after it"


@pytest.mark.parametrize("command", [
    "<<<$ echo ran",  # bash runs `echo ran`
    "<<< $ echo ran",
    "<<<$\techo ran",
    "<<<$\necho ran",
    "<<<$\recho ran",  # bash: one word, `$<CR>echo`
    "<<<$ $ echo ran",
    "cat <<<$ echo",  # bash passes `echo`
    ">$ echo ran",
    "<$ cat x",
    ">$ $x echo",
    '>$ "x" echo',  # read as a translated string
    "echo a >$ 2>x",
    "echo $(<$ cat)",
    "for i in $ a; do :; done",  # bash: two words
    "a=($ b)",
    "x=$ echo hi",
])
def test_rule1_a_lone_dollar_joined_to_the_next_word_is_untrusted(command):
    """#143: bash ends a word at a `$` before a blank; the grammar reads on to the next
    word, so the command after a redirect to `$` was missing from a trusted walk."""
    assert LONE_DOLLAR in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command, words", [
    ("<<<a$ echo ran", ["echo", "ran"]),
    ('<<<"$" echo ran', ["echo", "ran"]),
    ("<<<\\$ echo ran", ["echo", "ran"]),
    (">a$ echo ran", ["echo", "ran"]),
    ("echo $ x", ["echo", "$", "x"]),
    ('echo "$ a" b', ["echo", "$ a", "b"]),
    ('echo "costs $ 5"', ["echo", "costs $ 5"]),
    ("<<<$x echo ran", ["echo", "ran"]),
])
def test_a_dollar_the_grammar_reads_as_bash_does_stays_trusted(command, words):
    walked = bashwalker.walk(command)
    assert not walked.untrusted, (command, walked.untrusted)
    assert [w.text for w in walked.invocations[0].words] == words


COPROC = "coproc, whose command runs in a subshell the walker does not model"


@pytest.mark.parametrize("command", [
    "coproc cat",
    "coproc NAME { cat; }",  # the grammar misparses the named form
    "coproc { cat; }",
    "time coproc cat",
    "time -p coproc cat",
    "time time coproc cat",
    "time -p time -- coproc cat",
    "time ! coproc cat",  # the grammar leaves the inner `!` as a word
    "! ! coproc cat",
    "time ! time -p ! coproc cat",
    "! coproc cat",
    "a | coproc b",
    "f() { coproc cat; }",
    "echo $(coproc cat)",
    "{ coproc cat; }",
])
def test_rule1_coproc_is_untrusted(command):
    """#26: a coprocess runs its command in a subshell with pipes to the shell; the walker
    reports `coproc` as the command word and the wrong stdin, so no fact about it holds."""
    assert COPROC in bashwalker.walk(command).untrusted


@pytest.mark.parametrize("command", [
    "x=1 coproc cat",  # after an assignment, `coproc` is a command name, not reserved
    ">f coproc cat",  # after a redirect too
    "\\coproc cat",  # quoted, it is a command name
    '"coproc" cat',
    "echo coproc",
    "command coproc cat",  # `command` runs the command named `coproc`
])
def test_rule1_coproc_only_where_bash_reserves_it(command):
    walked = bashwalker.walk(command)
    assert COPROC not in walked.untrusted
    assert any(w.text == "coproc" for i in walked.invocations for w in i.words)


NOT_IDENTIFIER = "assignment to a name that is not a bash identifier"


@pytest.mark.parametrize("command", [
    "сurl=1 ls",  # Cyrillic `с`: bash runs `сurl=1` as the command (#57)
    "сurl=1",  # alone, too: bash runs it as a command, it assigns nothing
    "aс=1 ls",  # a non-ASCII letter after the first
    "éa=1 ls",
    "1a=1 ls",  # an ASCII name starting with a digit
    "x=1 сurl=1 ls",
    "сurl[0]=1 ls",
    "сurl+=1 ls",
    "echo $(сurl=1 ls)",
    "export сurl=1",  # bash refuses the operand and assigns nothing
    "declare 1a=1",
])
def test_rule1_assignment_to_a_non_identifier_is_untrusted(command):
    """#57: bash makes `NAME=value` an assignment only when NAME is an identifier. The
    grammar takes any word characters (`сurl`, `1a`), so it reports an assignment where
    bash runs the word as the command. For a non-ASCII name bash's reading depends on the
    locale (a single-byte locale such as CP1251 makes the bytes of `сurl` letters), so
    it cannot be proven either way."""
    assert NOT_IDENTIFIER in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "a_1=1 ls", "_x=1 ls", "A9=1 ls", "a[1]=2 ls", "x+=1 ls", "x=1", "export A=1",
    "a-b=1 ls",  # the grammar already reads these as a command word, as bash does
    "a.b=1 ls",
])
def test_rule1_assignment_to_an_identifier_is_trusted(command):
    assert NOT_IDENTIFIER not in bashwalker.walk(command).untrusted, command


def test_a_word_split_from_a_prefix_value_is_read_whole_before_it_is_a_prefix():
    """#113: the grammar splits `A=(x)y` and files the words after it as arguments. One
    with a name that is no bash identifier is the command bash runs (`Aé=1`, bash 5.3.9
    in the C locale: "command not found"), never a dropped prefix; and since a
    single-byte locale may read it as a name, the tree is untrusted."""
    walked = bashwalker.walk("A=(x)y Aé=1 printf ok")
    assert [w.text for w in walked.invocations[0].words] == ["Aé=1", "printf", "ok"]
    assert [(a.name, a.role) for a in walked.assignments] == [("A", "prefix")]
    assert "assignment to a name that is not a bash identifier" in walked.untrusted
    # Touching pieces with no continuation still recover, but the tree's command name is
    # the value's `y`, so the tree is untrusted (#114).
    walked = bashwalker.walk("A=(x)y B=1 printf ok")
    assert [w.text for w in walked.invocations[0].words] == ["printf", "ok"]
    assert [(a.name, a.value.text, a.role) for a in walked.assignments] == [
        ("A", "(x)y", "prefix"), ("B", "1", "prefix")
    ]
    assert walked.untrusted == (NAME_TAKEN,)


NAME_TAKEN = "command name the parser took from the word before it"


@pytest.mark.parametrize("command, words, writes", [
    ("A=(x)y > /dev/null printf ok", ["printf", "ok"], [("A", "prefix")]),
    ("A=(x)y 2>&1 printf ok", ["printf", "ok"], [("A", "prefix")]),
    ("A=(x)y >/dev/null </x printf ok", ["printf", "ok"], [("A", "prefix")]),
    ("A=(x)y <<E printf ok\nb\nE\n", ["printf", "ok"], [("A", "prefix")]),
    ("A=(x)y > /dev/null B=1 printf ok", ["printf", "ok"], [("A", "prefix"), ("B", "prefix")]),
    ("A=(x)y B=1 > /dev/null printf ok", ["printf", "ok"], [("A", "prefix"), ("B", "prefix")]),
    # No command: bash keeps the assignments in the shell.
    ("A=(x)y > /dev/null", [""], [("A", "standalone")]),
    ("A=(x)y > /dev/null B=1", [""], [("A", "standalone"), ("B", "standalone")]),
    # A word that may expand to nothing proves no command, as without the redirect.
    ("A=(x)y > /dev/null $c", ["$c"], [("A", "standalone")]),
])
def test_a_command_filed_under_a_redirect_after_a_split_prefix_is_found(command, words, writes):
    """#114: the grammar takes the `y` of `A=(x)y` for the command name and files the
    command under the redirect. The walk gave an empty command word, in a trusted tree,
    so no check that depends on the command saw it."""
    walked = bashwalker.walk(command)
    (invocation,) = walked.invocations
    assert [w.text for w in invocation.words] == words
    assert [(a.name, a.role) for a in walked.assignments] == writes
    assert list(invocation.assignments) == walked.assignments
    assert NAME_TAKEN in walked.untrusted


@pytest.mark.parametrize("command", [
    "A=(x)y let X",  # with X='a[$(id)]' bash runs id
    "A=(x)y B=1 let X",
    "A=(x)y > /dev/null let X",
    'A=(x)"y" let X',
    "A=a<(id) let X",
    'A=(x)y read "$v"',
    'A=(x)y test -v "$n"',
    "A=(x)y export OPTIND=$X",
    "A=(x)y coproc ls",
])
def test_no_command_after_a_split_prefix_is_trusted(command):
    """#159: the checks for arithmetic and coproc read the command from the tree, which names
    the value's `y`, so each of these lines was trusted."""
    assert NAME_TAKEN in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "A=(x) > /dev/null printf ok", "A=1 > /dev/null printf ok", "cat <<<a<(echo b)",
    "declare A[1]=(x)y",
])
def test_a_command_name_the_grammar_reads_right_stays_trusted(command):
    assert not bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "A=(x)y B['key]=value'] printf ok",  # no continuation: was a trusted walk
    "A=(x)y B\\\n['key]=value'] printf ok",
    'A=(x)y B["key]=value"] printf ok',
])
def test_a_quoted_bracket_does_not_end_a_prefix_subscript(command):
    """#124: bash finds no `]=` outside the quotes, so the word is the command it runs
    (bash 5.3.9: "B[key]=value]: command not found"), not a prefix assignment."""
    walked = bashwalker.walk(command)
    assert [w.text for w in walked.invocations[0].words] == ["B[key]=value]", "printf", "ok"]
    assert [a.name for a in walked.assignments] == ["A"]
    assert walked.untrusted


@pytest.mark.parametrize("word, name", [
    ("B[1]=2", "B"), ("B[1]+=2", "B"), ("B['k']=2", "B"), ('B["k"]=2', "B"),
    ("B['k]']=2", ""),  # an assignment whose name the walker does not read
])
def test_a_closed_prefix_subscript_is_still_an_assignment(word, name):
    walked = bashwalker.walk(f"A=(x)y {word} printf ok")
    assert [w.text for w in walked.invocations[0].words] == ["printf", "ok"]
    assert [a.name for a in walked.assignments] == ["A", name]


@pytest.mark.parametrize("command, writes", [
    # The lines of #90: bash assigns each name, though no `variable_assignment` node does.
    ("for SUDO_PROMPT in x; do :; done", [("SUDO_PROMPT", "loop")]),
    ("for SUDO_PROMPT; do :; done", [("SUDO_PROMPT", "loop")]),  # the positional params
    ("select SUDO_PROMPT in x; do :; done", [("SUDO_PROMPT", "loop"), ("REPLY", "loop")]),
    ("echo ${SUDO_ASKPASS=/x}", [("SUDO_ASKPASS", "default")]),
    ("echo ${SUDO_ASKPASS:=/x}", [("SUDO_ASKPASS", "default")]),
    # In any word, quoted or not, nested, as an element of an array, in a here-doc body
    # that expands, in a redirect target, a for list, a function, a substitution.
    ('echo "${A:=y}"', [("A", "default")]),
    ("echo ${A:-${B:=z}}", [("B", "default")]),
    ("echo ${A:=${B=z}}", [("A", "default"), ("B", "default")]),
    ("echo ${A[1]:=q}", [("A", "default")]),
    ("cat <<E\n${A:=y}\nE", [("A", "default")]),
    ("echo >${A:=f}", [("A", "default")]),
    ("for i in ${A:=y}; do :; done", [("i", "loop"), ("A", "default")]),
    ("f() { : ${A:=y}; }", [("A", "default")]),
    ("echo $(: ${A=y})", [("A", "default")]),
    ("case ${A:=y} in a) ;; esac", [("A", "default")]),
    ("X=1 cmd ${A:=2}", [("X", "prefix"), ("A", "default")]),
    ("declare -p ${A:=y}", [("A", "default")]),  # displays only, but the word assigns
    # Expansions that assign nothing, and text bash does not expand.
    ("echo ${A-x} ${A:-x} ${A:+x} ${A?} ${A//=/y} ${A/#=/y} ${#A} ${A}", []),
    ("echo '${A:=y}' $'${A:=y}' \\${A:=y} \"\\${A:=y}\" # ${A:=y}", []),
    ("cat <<'E'\n${A:=y}\nE", []),
    ("cat <<'${A:=y}'\nx\n${A:=y}\n", []),  # a delimiter is never expanded
    ("[[ a =~ \"'\"x'${A:=y}' ]]", []),  # no `${name=` the coarse rule reads
    # bash assigns `_` when asked, but never a positional or special parameter
    # (`${1:=x}`: "cannot assign in this way"; `${1a=x}`: a bad substitution, #100).
    ("echo ${_:=u}", [("_", "default")]),
    ("echo ${1:=z} ${@:=z} ${1a=x}", []),
    ('[[ a =~ "${A:=y}" ]]', [("A", "default")]),  # parsed as a string with an expansion
    ("[[ a =~ \"'\"${A:=y} ]]", [("A", "default")]),  # a quoted `'` opens no quote
    ("echo $$${A:=y}", [("A", "default")]),
    # Single quotes that quote: unquoted, a pattern operator, a fresh substitution.
    ("echo ${X:-'${A:=y}'} \"${X#'${A:=y}'}\" \"$(: ${X:-'${A:=y}'})\"", []),
    # A `$'…'` that can decode to no `$` or backtick expands nothing.
    ("echo \"${X:-$'a\\tb'}\"", []),
    ("echo \"${X:-$'C:\\\\Temp'}\"", []),  # `\\\\` gives one backslash, before a letter (#106)
    ("echo \"${X:-$'C:\\\\Temp\\\\new dir'}\"", []),
    # A pattern or replacement word reads quotes afresh, also around a nested default.
    ("echo \"${X/a/'${A:=y}'}\" \"${X/a/${Y:-'${A:=y}'}}\" \"${X:-${Y#'${A:=y}'}}\"", []),
])
def test_writes_through_loops_and_default_expansions_are_reported(command, writes):
    """#90: a variable the line writes through shell syntax is an assignment, so a caller
    that refuses writes to a protected name sees it."""
    walked = bashwalker.walk(command)
    assert [(a.name, a.role) for a in walked.assignments] == writes, command
    assert all(a.value is None for a in walked.assignments if a.role in ("loop", "default"))
    assert not walked.untrusted, (command, walked.untrusted)


@pytest.mark.parametrize("command", [
    # The grammar keeps a `=~` regex as one text node. The scan of such text does not
    # copy bash's quoting (#119): a `${name` with a subscript or `=` / `:=` after it makes
    # the tree untrusted, even where bash assigns nothing. A false positive on unusual
    # input fails closed (a P3, AGENTS.md).
    "[[ a =~ '${A:=y}' ]]",
    "[[ a =~ x$'${A:=y}' ]]",
    "[[ a =~ ${A[1]} ]]",
    "[[ a =~ ${A[\"1\"]} ]]",
    "[[ a =~ x${A['2']} ]]",
    "[[ a =~ ${a[\"1\"+1]} ]]",
    "[[ a =~ ${1:=v} ]]",
    "[[ y =~ [$${A:=y}] ]]",
    "[[ a =~ x\"${X#'${A:=y}'}\" ]]",
    "[[ a =~ x\"${a^^'${A:=y}'}\" ]]",
    "[[ a =~ ${X:-'${A:=y}'} ]]",
    # `$$` outside a regex: the grammar does not read `${A:=y}` after it as an expansion.
    "echo $${A:=y}",
])
def test_unusual_text_that_may_write_in_an_unparsed_word_fails_closed(command):
    walked = bashwalker.walk(command)
    assert "${name:=word} the parser did not read as an expansion" in walked.untrusted
    assert walked.assignments == []


def test_double_quoted_backticks_are_found_in_one_pass():
    """#122: the backtick substitutions in double quotes, up to the nearest substitution."""
    from bashwalker.grammar import _iter_nodes, parse_source
    from bashwalker.trust import _double_quoted_backticks

    # (A bare `${x:+`d`}` is a plain word to the grammar; a quoted word inside makes it a
    # substitution.)
    tree = parse_source(b'echo "`a`" `b` "$(echo `c`)" "${x:+`d "e"`}"')
    marked = {
        n.text for n in _iter_nodes(tree.root_node, grammar._Scan(1000))
        if n.id in _double_quoted_backticks(tree.root_node, grammar._Scan(1000))
    }
    assert marked == {b"`a`", b'`d "e"`'}


@pytest.mark.parametrize("command", [
    "echo `date`",
    "x=`id -u`",
    "printf %s `printf %s 'a\\xb'`",  # bash keeps a backslash before other characters
    "echo `echo a\\ b`",
    "printf %s `printf %s 'a\\\"b'`",  # unquoted, bash keeps the backslash of `\"`
])
def test_backticks_without_a_removed_backslash_stay_trusted(command):
    """#122: only `\\$`, `\\\\` and `\\<newline>` lose their backslash in backticks."""
    assert not bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    # Common regexes stay trusted: a plain `${name}`, also with a `=` after its `}`.
    "[[ $l =~ ^${key}=(.*)$ ]]",
    "[[ $x =~ ^${prefix}[0-9]+$ ]]",
    "[[ $x =~ ${A}:=b ]]",
])
def test_common_regexes_with_expansions_stay_trusted(command):
    assert not bashwalker.walk(command).untrusted, command


KEPT_QUOTES = "single quotes in a double-quoted ${name:-word}, which bash expands"


@pytest.mark.parametrize("command, feature", [
    # The grammar reads a `=~` regex as text; bash expands it and assigns A.
    ("[[ a =~ ${A:=y} ]]", "${name:=word} the parser did not read as an expansion"),
    ("[[ a =~ x${A[1]=y} ]]", "${name:=word} the parser did not read as an expansion"),
    ("[[ a =~ '${B}'${A:=y} ]]", "${name:=word} the parser did not read as an expansion"),
    ("[[ a =~ $$${A:=y} ]]", "${name:=word} the parser did not read as an expansion"),
    ("[[ a =~ \\$${A:=y} ]]", "${name:=word} the parser did not read as an expansion"),
    # A key whose `]` may be escaped or quoted: where the subscript ends is not proven.
    ("[[ a =~ ${A[\\]]:=y} ]]", "${name:=word} the parser did not read as an expansion"),
    ("[[ a =~ ${A[']']:=y} ]]", "${name:=word} the parser did not read as an expansion"),
    ("[[ a =~ ${A[\"1\"]:=y} ]]", "${name:=word} the parser did not read as an expansion"),
    ("[[ a =~ ${A[\"1\"+1]:=y} ]]", "${name:=word} the parser did not read as an expansion"),
    # A name the walker cannot read.
    ("echo ${!A:=y}", "${!name:=word}, which assigns a variable the walker cannot name"),
    # Through `!`, a positional or special parameter names the variable (`$1`'s value).
    ("echo ${!1:=y}", "${!name:=word}, which assigns a variable the walker cannot name"),
    ("[[ a =~ ${!1:=y} ]]", "${name:=word} the parser did not read as an expansion"),
    ("[[ a =~ x\"${X:-'${A:=y}'}\" ]]", "${name:=word} the parser did not read as an expansion"),
    ("[[ a =~ x\"${X:-${Y:-'${A:=y}'}}\" ]]",
     "${name:=word} the parser did not read as an expansion"),
    ("for 1x in a; do :; done", NOT_IDENTIFIER),  # bash refuses the loop
    # Names whose write changes how bash runs or reads later code, set in these ways too.
    ("for PS4 in x; do :; done", "a variable bash runs as code (PS4, PROMPT_COMMAND, …) is set"),
    ("echo ${PROMPT_COMMAND:=id}", "a variable bash runs as code (PS4, PROMPT_COMMAND, …) is set"),
    # In double quotes the single quotes of a default word are text: bash assigns A and
    # runs `id`, but the grammar reads them as quoting.
    ("echo \"${X:-'${A:=y}'}\"", KEPT_QUOTES),
    ("echo \"${X:+'$(id)'}\"", KEPT_QUOTES),
    ("echo \"${X=$'`id`'}\"", KEPT_QUOTES),
    ("echo \"${X:-$'\\x24(id)'}\"", KEPT_QUOTES),  # decoded to `$(id)`, then run
    ("echo \"${X:-a'${A:=y}'}\"", KEPT_QUOTES),  # in a concatenation
    ("echo \"${X:-${Y:-'$(id)'}}\"", KEPT_QUOTES),  # a default in a default
    ("cat <<E\n${X:-'$(id)'}\nE", KEPT_QUOTES),
])
def test_writes_the_walker_cannot_name_are_untrusted(command, feature):
    assert feature in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("body", [
    "\\\\",  # last: it may escape what follows the string
    "a\\\\",
    "\\\\\\\\",
    "\\\\\\x24(id)",
    "\\\\\\n",  # a backslash and a newline: a continuation
    "\\\\\\\"",
    "\\\\}",
    "\\x24(id)",
    "\\\\T\\x24(id)",
])
def test_a_decoded_backslash_that_may_escape_what_follows_is_untrusted(body):
    """#106: only a `\\` before an ordinary character of the same `$'…'` is harmless.
    When the decoded backslash is the string's last character, it pairs with one written
    after the string, and a `$(id)` behind that one runs (bash 5.1-5.3)."""
    walked = bashwalker.walk("echo \"${X:-$'" + body + "'}\"")
    assert any("single quotes in a double-quoted" in f for f in walked.untrusted)
    assert bashwalker.walk("echo \"${X:-$'" + body + "'\\$(id)}\"").untrusted


def test_a_quoted_bracket_in_a_key_does_not_end_the_name():
    # The subscript node ends the name, so the `:=` after a quoted `]` is found and a
    # quoted `[` hides none. The key is arithmetic on a name, untrusted either way.
    for line, writes in (('echo ${A["]"]:=x}', [("A", "default")]), ('echo ${A["["]}', [])):
        assert [(a.name, a.role) for a in bashwalker.walk(line).assignments] == writes, line


@pytest.mark.parametrize("line", [
    "[[ a =~ " + "${a[" * 2000 + " ]]",
    # Balanced and nested: no key is scanned again for a quote (#99).
    "[[ a =~ " + "${a[" * 20000 + "]}" * 20000 + " ]]",
])
def test_the_unparsed_default_expansion_scan_is_linear(line):
    # Many `${a[`, never closed or nested, in text the grammar does not parse as
    # expansions: each is checked against one bracket map, not by scanning the rest of
    # the line or its own key (Rule 5).
    start = time.perf_counter()
    bashwalker.untrusted_features(
        bashwalker.parse_source(line.encode()), line.encode()
    )
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("command", [
    "echo ${x#$(id)}",
    "echo ${x#b`id`}",
    'echo "${x%%b$(id)}"',
    "echo ${x/b$(id)/c}",
    "echo ${x^^$(id)}",
    "echo ${x#<(id)}",
    "echo ${x#$((X))}",
    "echo ${x#${y:X}}",
    "echo ${x/${!y}/b}",
    "echo ${x#${v@P}}",
    "echo ${y:-$[X]}",
    "echo ${y:-`id`}",
    'echo "${y:+`id`}"',
    "[[ a =~ ${x:X} ]]",
    "[[ a =~ ^(${!x})$ ]]",
    "[[ a =~ ${#:X} ]]",
    "[[ a =~ ${v@P} ]]",
    "[[ a == b$[X]c ]]",
])
def test_an_expansion_in_text_the_parser_did_not_read_is_untrusted(command):
    """#165: the grammar reads a pattern or a regex as text; bash runs what is in it."""
    assert "expansion in text the parser did not read" in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "echo ${x#a*} ${x%%.*} ${x/a/b} ${x##*/}",
    "echo ${x#$y} ${x#${y}} ${x#${y%/}/} ${x#\"$y\"}",
    "echo ${x#\\$(id)}",
    "[[ $x =~ ^${y}$ ]]",
    "[[ $x =~ ${y:-b}|${z%/}|$y ]]",
    "[[ $x =~ $(id) ]]",
    "[[ $x =~ ^\\$\\( ]]",
    "echo $(id) `id` \"$(id)\" $((1 + 2))",
    "echo '${x#$(id)}'",
])
def test_expansions_the_parser_reads_or_that_run_nothing_stay_trusted(command):
    assert bashwalker.walk(command).untrusted == (), command


@pytest.mark.parametrize("opening", ['echo "', 'echo "$a', 'echo "${a}', 'echo "$(ls)', 'echo $"', 'x="$a'])
@pytest.mark.parametrize("blank", [" ", "  ", "\t"])
@pytest.mark.parametrize("expansion, commands", [
    ("$(date)", 1), ("`date`", 1), ("$((1 + 2))", 0), ("$[1]", 0), ("${x:1}", 0),
    ("${x:-$(date)}", 1), ("${#x}", 0), ("${!A[@]}", 0),
])
def test_a_blank_before_an_expansion_in_double_quotes_is_no_finding(
    opening, blank, expansion, commands
):
    """#203: the grammar puts the blank into the expansion's node; the walk reads it all."""
    with_blank = bashwalker.walk(f'{opening}{blank}{expansion}"')
    with_comma = bashwalker.walk(f'{opening},{expansion}"')
    assert with_blank.untrusted == with_comma.untrusted == ()
    assert len(with_blank.invocations) == len(with_comma.invocations)
    assert sum(i.words[:1] and i.words[0].text == "date" for i in with_blank.invocations) == commands


@pytest.mark.parametrize("opening", ['echo "', 'echo "$a', 'echo "$(ls)', '[[ "$a'])
@pytest.mark.parametrize("expansion", [
    "${!x}", "${x:X}", "${x:1:X}", "${A[X]}", "$((X))", "$[X]", "${!x:=y}", "${x@P}",
    "${PS4:=x}", "${POSIXLY_CORRECT:=1}", "${BASH_XTRACEFD:=0}", "${RANDOM:=x}",
    "${x#$(id)}", "${x/a/`id`}", "${x:-${!y}}",
])
def test_a_blank_before_an_expansion_hides_no_finding(opening, expansion):
    """#203: a check that reads the node from its start would miss what follows the blank."""
    closing = '" == b ]]' if opening.startswith("[[") else '"'
    with_blank = bashwalker.walk(f"{opening} {expansion}{closing}").untrusted
    with_comma = bashwalker.walk(f"{opening},{expansion}{closing}").untrusted
    assert with_blank and set(with_blank) == set(with_comma)


def test_a_write_after_a_blank_in_double_quotes_is_recorded():
    walked = bashwalker.walk('echo "$a ${x:=1}"')
    assert walked.untrusted == ()
    assert [(a.name, a.role) for a in walked.assignments] == [("x", "default")]


def test_rule1_quoted_text_is_trusted():
    for command in (
        "echo '?(a)' \"*(b)\" \\@\\(c\\)",
        "echo 'a\\\nb'",
        "cat <<'E'\nx\nE",
        "cat <<'E'\n`id`\nE",  # a quoted delimiter: bash runs nothing in the body
        "echo `id` $(id)",
        'a "`b`" `c`',
        "declare -a 'x[1]=1' x[2]=2",
        "echo ${a[0]} ${a[@]} ${#a[*]}",
        "grep 'a[bc]' f; awk '{c[$1]++}'; sed -n 's/[$]//p' f",
        "[[ $x =~ ^a[0-9]+$ ]]",
        "a[1]=2; printf '%s\\n' $'a[\\t]'",
        "echo $(( 1 + 2 )) $(( 2 * 3 ))",
        "echo \"$PS1\" ${PS4:-x}; MYPS4=1",
        "x=$(date); y=\"$(id -u)\"; z=`pwd`; w=${HOME}",
        "x=$HOME; y=\"$x/b\"; z=\"${a[0]}$1$@$?\"",
    ):
        assert bashwalker.walk(command).untrusted == (), command


NAMED_VARIABLES = ("PS4", "PROMPT_COMMAND", "BASH_ENV", "POSIXLY_CORRECT", "BASH_XTRACEFD")


@pytest.mark.parametrize("name", NAMED_VARIABLES)
@pytest.mark.parametrize("command", [
    "echo @; cat",
    "echo @=x",
    "x=@; cat",
    "a=(@)",
    "grep -r @ src",
    "time grep @ f",
    "! grep @ f",
    'git grep -n "$x" @',
    "git log -S @",
    "printf '%s\\n' @",
    "printf -v line %s @",
    "read -p @ line",
    "[ -v @ ]",
    "test -n @ && ls",
    "cat <<<@",
    "export NAME=@",
    "type @",
])
def test_a_word_that_only_names_a_variable_writes_nothing(command, name):
    """#39: only a write to the variable matters, not a word that spells its name."""
    line = command.replace("@", name)
    assert bashwalker.walk(line).untrusted == (), line


@pytest.mark.parametrize("name", NAMED_VARIABLES)
@pytest.mark.parametrize("command", [
    "@=x",
    "@+=x ls",
    "time @=x ls",
    "export @=x",
    "command export @",
    "declare @",
    "readonly @=x",
    "f() { local @=x; }",
    "unset @",
    "unset -v x @",
    "read @",
    "read -r x @",
    "read -a @",
    "read -ra@",
    "printf -v @ x",
    "printf -v@ x",
    "printf %n @",
    "printf 'x%-5ln' @",
    "mapfile @",
    "readarray -t @",
    "wait -p @",
    "wait -fnp @",
    "getopts ab @",
    "compgen -V @ -W x",  # bash 5.3
    "for @ in x; do :; done",
    ": ${@:=x}",
    ": {@}>/dev/null",
    "env @=x bash",
    "jobs -x read @",
    "x=@; eval \"read $x\"",
    "x=@; compgen -V $x -W a",
    "x=@; trap \"read $x\" EXIT",
    "f() { \"$@\"; }; f unset @",
    "x=; read -p $x -p @",  # an empty `$x` makes `-p` the prompt
    "x=; read -d $x -d @",
    "x=; read -p $x -r @",
    "x=; mapfile -d $x -d @",
    'set --; read -p "$@" -p @',
    "x=; printf $x -v @ y",
    "printf -v line %s $x @",
    "! ! read @",  # the grammar takes the second `!` for the command
    "time ! read @",
    "time -p ! unset @",
    "! ! ! printf -v @ x",
    'x=@; e=; time ! read -p $e -p "$x"',
    'x=@; e=; read -p $e -p "$x"',
    'x=@; e=; mapfile -d $e -d "$x"',
    'e=; read -p $e -p "$x" <<<@',
    'a=(@); e=; command read -p $e -p "${a[0]}"; x=@',
    "x=@; read $x",
    "x=@; export \"$x=1\"",
    "x=@; unset $x",
])
def test_every_write_to_a_named_variable_is_untrusted(command, name):
    line = command.replace('"$@"', "\0").replace("@", name).replace("\0", '"$@"')
    if name in ("PS4", "PROMPT_COMMAND", "BASH_ENV") and line.startswith(": {"):
        return  # a descriptor number is no code
    assert bashwalker.walk(line).untrusted, line


# Options that change how bash reads or runs the line (GHSA-hc72-48v8-pvg7): only the
# trusted ones, by direction, keep the tree trusted.
MODE_UNTRUSTED = [
    "set -o history\nset -H\necho hi\necho !!",
    "set -o posix\ntime -p type echo",
    "set -k; echo a=b c",
    "set -o keyword",
    "set -H",
    "set -o histexpand",
    "set -euo posix",
    "set -eo pipefail -o posix",
    "set +o interactive-comments",
    "set -o $opt",
    "set $opts",
    "set -Q",
    "command set -o posix",
    "builtin set -H",
    "f() { set -o posix; }",
    "echo $(set -H)",
    "shopt -u interactive_comments",
    "shopt -s extglob",
    "shopt -s compat44",
    "shopt -so posix",
    "shopt -s -o history",
    "shopt -uo interactive-comments",
    "shopt -s nullglob $o",
    "shopt -su nullglob",
    "shopt -x nullglob",
    "POSIXLY_CORRECT=1",
    "POSIXLY_CORRECT=1 ls",
    "export BASH_COMPAT=42",
    "declare POSIXLY_CORRECT=y",
    "read histchars <<<x",
    "printf -v SHELLOPTS x",
    "printf -vBASH_COMPAT 42",
    "set -ok; echo a=b c",
    "set -oH",
    "for POSIXLY_CORRECT in 1; do :; done\ntime -p type echo",
    ': "${POSIXLY_CORRECT:=1}"\ntime -p type echo',
    ": ${BASH_COMPAT=42}",
    "$'set' -H",
    "$'shopt' -s extglob",
    "set + -k; command printf '<%s>\\n' a=b c",
    "set + + -o posix",
    ": {POSIXLY_CORRECT}>/dev/null\ntime -p type echo",
]
MODE_TRUSTED = [
    "set -euo pipefail; ls",
    "set -e; set -u; set -x; set +x",
    "set -o errexit -o nounset -o pipefail",
    "set +H; set +o posix; set +k; set +o history",
    "set -o interactive-comments",
    "set -- -H -o posix",
    "set - -k",
    "set a -H",
    "set -o",
    "set +o",
    "set",
    "shopt -s nullglob globstar; ls",
    "shopt -u extglob expand_aliases",
    "shopt -s interactive_comments",
    "shopt -p",
    "shopt -q extglob",
    "shopt -po posix",
    "shopt -so pipefail",
    "shopt -uo posix",
    "echo \"$POSIXLY_CORRECT\" $SHELLOPTS",
    "eval x",
    "source venv/bin/activate",
    # Unseen code with nothing after it: its substitutions run before it.
    "eval \"$(ssh-agent)\"",
    "ls; cd x && source venv/bin/activate",
    "$(echo rm) -rf ~",
    "\"$EDITOR\" \"$(git rev-parse --show-toplevel)/README.md\"",
]
UNSEEN_CODE = [
    "eval 'set -o posix'\ntime -p type echo",
    "eval \"$x\"; ls",
    "source x; ls",
    ". ./env.sh && make",
    "trap 'set -H' DEBUG\necho !!",
    "c=set; $c -o posix\ntime -p type echo",
    "mapfile -C 'set -k' -c 1 a <f; echo a=b",
    "while :; do echo a=b; eval x; done",
    "f() { eval \"$1\"; }; f x; echo a=b",
    "$(echo set) -k\necho a=b c",
    "enable -f ./mode.so mode\nmode\nprintf '<%s>\\n' a=b c",    "jobs -x set -k; printf '<%s>\\n' a=b c",
]


@pytest.mark.parametrize("command", MODE_UNTRUSTED)
def test_rule1_options_that_change_reading_are_untrusted(command):
    found = bashwalker.walk(command).untrusted
    assert any("changes how bash reads" in f for f in found), (command, found)


@pytest.mark.parametrize("command", MODE_TRUSTED)
def test_rule1_harmless_options_stay_trusted(command):
    assert bashwalker.walk(command).untrusted == (), command


@pytest.mark.parametrize("command", [
    "! ! git push",
    "! ! ! git push",
    "time ! git push",
    "time -p ! git push",
    "time -- ! git push",
    "! time ! git push",
    "true && ! ! git push",
    "if ! ! git push; then :; fi",
    "echo $(! ! git push)",
    "! ! >/dev/null git push",
    "! ! A=1 git push",
    "! ! { git push; }",
    "! ! if git push; then :; fi",
    "time if git push; then :; fi",
    "time while git push; do break; done",
    "time until git push; do break; done",
    "time for i in 1; do git push; done",
    "! ! let X",
    "time ! exec </x",
    "time ]]",  # a syntax error in bash
    "time -p ]] x",
])
def test_a_reserved_word_read_as_the_command_is_untrusted(command):
    """#167: the walk reported `!`, `if`, … as the command, and `git push` as arguments."""
    reason = "reserved word the parser took for a command name"
    assert reason in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "! git push",
    "time git push",
    "time -p git push",
    "! time git push",
    "if ! git push; then echo '!'; fi",
    "echo ! if then",
    "'!' x",  # quoted: a command name, in bash too
    "\\if x",
    "</dev/null ! x",  # after a redirect or an assignment `!` is a command name
    "A=1 ! x",
    "command ! x",
    "in x",
])
def test_a_command_that_is_no_reserved_word_stays_trusted(command):
    assert bashwalker.walk(command).untrusted == (), command


# `enable` only lists builtins in these forms; with a name it changes what the name runs.
ENABLE_LISTING = ["enable", "enable -a", "enable -p", "enable -s", "enable -n", "enable -ap; ls"]


@pytest.mark.parametrize("command", ENABLE_LISTING)
def test_rule1_enable_listing_stays_trusted(command):
    assert bashwalker.walk(command).untrusted == (), command


@pytest.mark.parametrize("command", UNSEEN_CODE)
def test_rule1_unseen_code_before_other_commands_is_untrusted(command):
    found = bashwalker.walk(command).untrusted
    assert any("does not see" in f or "changes how bash reads" in f for f in found), (command, found)


def test_rule1_untrusted_tree_proves_no_stdin():
    walked = bashwalker.walk("cat <x; ls @(a)")
    assert {i.stdin.kind for i in walked.invocations} == {"unknown"}


# --- Rule 2 --------------------------------------------------------------------------


def words_of(invocation):
    return [(w.text, w.literal) for w in invocation.words]


def test_rule2_bracket_test_is_an_invocation_of_bracket():
    """#30: `[` is a builtin a function or `enable -n` can replace, so a `[ … ]` test is
    reported as the command `[` with its words, like any simple command."""
    (test,) = bashwalker.walk("[ -f x ]").invocations
    assert (test.kind, words_of(test), test.stdin.kind) == (
        "command", [("[", True), ("-f", True), ("x", True), ("]", True)], "terminal")
    assert bashwalker.command_head(test).text == "["
    (test,) = bashwalker.walk('[ ! a"b" = c$d -o -n "$e" ]').invocations
    assert words_of(test) == [("[", True), ("!", True), ("ab", True), ("=", True),
                              ("c$d", False), ("-o", True), ("-n", True), ("$e", False),
                              ("]", True)]
    assert words_of(bashwalker.walk("[ ]").invocations[0]) == [("[", True), ("]", True)]
    assert not bashwalker.walk("[ -f x ]").untrusted


def test_rule2_bracket_test_in_any_position():
    walked = bashwalker.walk("cat | [ -t 0 ] && ! [ -f x ] || if [ a ]; then f() { [ b ]; }; fi")
    tests = [i for i in walked.invocations if i.words[0].text == "["]
    assert len(tests) == 4
    assert tests[0].stdin.kind == "pipe"
    assert tests[3].in_function
    assert bashwalker.walk("[ -f x ] &").invocations[0].stdin.kind == "unknown"


def test_rule2_bracket_test_redirects_and_stdin_order():
    (test,) = bashwalker.walk("[ x ] 2>/dev/null").invocations
    assert [(r.operator, r.target.text) for r in test.redirects] == [(">", "/dev/null")]
    # As for any command, the words are expanded before the redirects are performed:
    # a substitution in a word reads the shell's stdin, the test reads the file.
    sub, test = bashwalker.walk('[ "$(cat)" ] <f').invocations
    assert (sub.words[0].text, sub.stdin.kind) == ("cat", "terminal")
    assert test.words[0].text == "[" and test.stdin.kind != "terminal"
    assert [r.operator for r in test.redirects] == ["<"]


def test_rule2_bracket_test_with_a_loose_redirect():
    walked = bashwalker.walk("[ x > y ]")
    (test,) = walked.invocations
    assert words_of(test) == [("[", True), ("x", True), ("]", True)]
    assert [(r.kind, r.in_test) for r in test.redirects] == [("loose", True)]
    assert any("inside [ ]" in f for f in walked.untrusted)
    assert bashwalker.walk("[ x < y ]").invocations[0].stdin.kind == "unknown"


@pytest.mark.parametrize("command", [
    "[ x || touch ]",  # bash runs `[ x` and then `touch ]`
    "[ x && sh$IFS-c$IFS'id' ]",
    "[ a | b ]",
    "[ a & b ]",
    "[ ( a ) ]",  # a syntax error to bash
])
def test_rule1_shell_operator_inside_a_bracket_test(command):
    """The grammar reads these as test operators; bash ends the command there."""
    found = bashwalker.walk(command).untrusted
    assert any("inside [ ]" in f for f in found), (command, found)


@pytest.mark.parametrize("command, feature", [
    ("printf x | [ x ]1<&2", "joined to the [ or ]"),  # bash: words `[ x ]1`, `<&2` on fd 0
    ("[ x ]a", "joined to the [ or ]"),
    ("[ x == a(b) ]", "cannot split into words"),  # a syntax error to bash
    ("\\ [ x ]", "joined to the [ or ]"),  # bash runs the command ` [`
    ("[ x == a\\\\&id ]", "cannot split into words"),  # `\\&`: the `&` is not escaped
    ("[ x ] >\ny", "continued across a line break"),  # bash: syntax error at the newline
    ("cat >\ny", "continued across a line break"),
    ("cat <<<\ny", "continued across a line break"),
])
def test_rule1_bracket_edges_and_split_redirects(command, feature):
    found = bashwalker.walk(command).untrusted
    assert any(feature in f for f in found), (command, found)


def test_rule2_bracket_test_word_pieces_the_grammar_gives_as_tokens():
    (test,) = bashwalker.walk("[ ~/x ]").invocations  # `~` is a token in the tree
    assert [(w.text, w.literal) for w in test.words][1] == ("~/x", False)
    assert not bashwalker.walk("[ ~/x ]").untrusted


def test_rule1_test_operands_inside_a_bracket_test_are_trusted():
    for command in ("[ ! a = b ]", "[ a == b ]", "[ a != b ]", "[ a =~ b ]", "[ -n a -a -z b ]",
                    "[[ a || b ]]", "[[ a && b ]]", "[ x ] || touch y", "[ x ]>f", "[ x ];y",
                    "[ x ]&&y", "([ x ])", "[ x ]|cat", "cat <<E\nx\nE", "cat >f\necho",
                    "[ --x ]", "[ % ]", "[ x == a\\&b ]"):
        assert bashwalker.walk(command).untrusted == (), command


@pytest.mark.parametrize("command", [
    "[ " + "( " * 1000 + "a" + " )" * 1000 + " ]",
    "[ " + "! " * 2000 + "a ]",
])
def test_rule5_deep_bracket_test_is_refused_not_a_recursion_error(command):
    """The bracket scans are iterative: deep nesting reaches the depth limit (Rule 5)
    instead of exhausting Python's stack."""
    with pytest.raises(bashwalker.ParseRefused, match="nesting too deep"):
        bashwalker.walk(command)


def test_rule2_double_bracket_is_a_keyword_not_an_invocation():
    assert bashwalker.walk("[[ -f x ]]").invocations == []


def test_rule2_bracket_test_the_walker_cannot_split_fails_closed(monkeypatch):
    # A node the walker does not know inside the test: the tree is untrusted and `[` is
    # still reported, with the rest as one word it cannot read.
    monkeypatch.setattr(
        walker, "_TEST_WORDS", tuple(k for k in walker._TEST_WORDS if k != "string")
    )
    walked = bashwalker.walk('[ -n "$x" ]')
    assert "[ … ] test the walker cannot split into words" in walked.untrusted
    (test,) = walked.invocations
    assert words_of(test)[0] == ("[", True)
    assert [w.literal for w in test.words[1:]] == [False]


def test_rule2_one_invocation_per_simple_command():
    for command in corpus():
        expected, _ = tree_counts(command)
        assert len(bashwalker.walk(command).invocations) == expected, command
    walked = bashwalker.walk("echo $((10#$(rm x)))")
    assert [i.words[0].text for i in walked.invocations] == ["rm", "echo"]


def test_rule2_every_kind_has_a_handler():
    kinds = grammar_kinds()
    assert len(kinds) > 50
    assert sorted(k for k in kinds | {"ERROR"} if k not in core.HANDLERS) == []


def test_rule2_removed_handler_is_refused(monkeypatch):
    seen: dict[str, str] = {}
    for command in corpus():
        for kind in tree_counts(command)[1]:
            seen.setdefault(kind, command)
    assert sorted(grammar_kinds() - set(seen)) == []
    for kind, command in sorted(seen.items()):
        with monkeypatch.context() as m:
            m.delitem(core.HANDLERS, kind)
            with pytest.raises(bashwalker.ParseRefused):
                bashwalker.walk(command)


@pytest.mark.parametrize(
    "kind,command",
    [
        ("pipeline", "ls | wc"),
        ("command_substitution", "echo $(id)"),
        ("redirected_statement", "ls >x"),
        ("compound_statement", "{ ls; }"),
        ("heredoc_redirect", "cat <<E | sh\nx\nE"),
        ("program", "ls"),
    ],
)
def test_rule2_skipped_children_are_refused(monkeypatch, kind, command):
    bashwalker.walk(command)
    monkeypatch.setitem(core.HANDLERS, kind, lambda walker, node, ctx, depth, bound=(): [])
    with pytest.raises(bashwalker.ParseRefused):
        bashwalker.walk(command)


def test_walk_reaches_every_simple_command():
    walked = bashwalker.walk(KIND_COVERAGE[12])
    seen = {(i.kind, i.words[0].text) for i in walked.invocations}
    assert set("abcdefghijklmnopq") <= {w for _, w in seen}
    assert ("declaration", "export") in seen
    assert ("unset", "unset") in seen


# --- Rule 3 --------------------------------------------------------------------------


def stdin_of(command: str) -> dict[str, tuple[str, str | None]]:
    out = {}
    for invocation in bashwalker.walk(command).invocations:
        out[invocation.words[0].text] = (invocation.stdin.kind, invocation.stdin.value)
    return out


def test_rule3_stdin_sources():
    assert stdin_of("cat <<E | sudo tee /x\nx\nE")["sudo"][0] == "pipe"
    assert stdin_of("cat <x | y")["y"][0] == "pipe"
    assert stdin_of("cat <<<x | y")["y"][0] == "pipe"
    assert stdin_of("a | b <f") == {"a": ("terminal", None), "b": ("unknown", None)}
    assert stdin_of("curl x > >(sh)")["sh"][0] == "pipe"
    assert stdin_of("cat <<E > >(sudo tee /x)\nx\nE")["sudo"][0] == "pipe"
    assert stdin_of("f() { sudo tee /x; }; cat <<E | f\nx\nE")["sudo"][0] == "unknown"
    assert stdin_of("f() { sh; }; curl x | f")["sh"][0] == "unknown"
    assert stdin_of("cat 0>&1")["cat"][0] == "unknown"
    assert stdin_of("cat 0>&-")["cat"][0] == "unknown"
    assert stdin_of("bash <<<'rm -rf ~'")["bash"] == ("literal", "rm -rf ~\n")
    # bash appends a newline to every here-string, also an empty one or one that ends in
    # a newline.
    assert stdin_of("cat <<<''")["cat"] == ("literal", "\n")
    assert stdin_of("cat <<<$'x\\n'")["cat"][0] == "unknown"  # $'…' is not literal
    assert stdin_of("cat <<<'x\n'")["cat"] == ("literal", "x\n\n")
    assert stdin_of("cat <<'E'\n$x\nE")["cat"] == ("literal", "$x\n")
    assert stdin_of("cat <<E\nplain\nE")["cat"] == ("literal", "plain\n")
    # A compound command's commands share its feed, so none of them is proven to read
    # all of it (bash 5.3: `{ read -r -N 1 s; bash; } <<<'#printf X'` runs `printf`).
    # The grammar reads a here-doc on a compound command; a here-string there is a syntax
    # error to it (an untrusted tree), so both forms end up unknown.
    for feed in ("<<'E'\n#printf X\nE", "<<E\n#printf X\nE", "<<<'#printf X'"):
        for body in (
            "{ read -r -N 1 skipped; bash; }",
            "{ bash; }",
            "(bash)",
            "for i in 1 2; do bash; done",
            "while read -r l; do bash; done",
            "if true; then bash; fi",
        ):
            command = f"{body} {feed}"
            assert stdin_of(command)["bash"][0] == "unknown", command
    assert not bashwalker.walk("{ bash; } <<'E'\nx\nE").untrusted  # the here-doc parses
    assert stdin_of("{ cat; } <f")["cat"] == ("unknown", None)
    assert stdin_of("cat <<E\n$x\nE")["cat"][0] == "unknown"
    assert stdin_of("cat <<-E\n\t$(rm x)\nE")["cat"][0] != "literal"
    assert stdin_of("cat")["cat"] == ("terminal", None)
    assert stdin_of("cat <$f")["cat"][0] == "unknown"
    assert stdin_of("cat <&3")["cat"][0] == "unknown"
    assert stdin_of("cat <>f")["cat"][0] == "unknown"
    # `<path` proves no stdin: what a path names is a run-time fact (bash 5.3 with
    # /tmp/x -> /dev/stdin: `echo piped | cat </tmp/x` prints `piped`).
    for path in ("f", "/tmp/x", "/dev/stdin", "/proc/self/fd/0", "../x", "self/fd/4"):
        assert stdin_of(f"echo x | cat <{path}")["cat"] == ("unknown", None), path
    assert stdin_of("{ sudo tee /etc/y; } </tmp/x")["sudo"] == ("unknown", None)
    assert stdin_of("exec </tmp/x; sudo tee /etc/y")["sudo"][0] == "unknown"
    assert stdin_of("while :; do cat; exec <x; done")["cat"][0] == "unknown"
    assert stdin_of("command exec <x; cat")["cat"][0] == "unknown"
    assert stdin_of("eval x; cat")["cat"][0] == "unknown"
    assert stdin_of("$x <f; cat")["cat"][0] == "unknown"
    assert stdin_of("trap 'exec <<<payload' DEBUG; cat")["cat"][0] == "unknown"
    assert stdin_of("exec; cat")["cat"] == ("terminal", None)
    # A background job reads /dev/null without job control (bash 5.3 `-c`), and is
    # stopped on a terminal read with it.
    assert stdin_of("cat & wait") == {"cat": ("unknown", None), "wait": ("terminal", None)}
    assert stdin_of("a | b & c")["a"][0] == "unknown"
    assert stdin_of("{ cat; } &")["cat"][0] == "unknown"
    assert stdin_of("cat <<<x &")["cat"] == ("literal", "x\n")  # its own redirect counts
    # Moving fd 0 away closes it (bash 5.3: `cat <<<payload 3<&0-` reads nothing).
    assert stdin_of("cat <<<'payload' 3<&0-")["cat"][0] == "unknown"
    assert stdin_of("cat <<<'payload' 3<&$fd")["cat"][0] == "unknown"
    assert stdin_of("cat <<<'payload' 3<&0")["cat"] == ("literal", "payload\n")  # a copy
    assert stdin_of("cat <<<'payload' 2>&1")["cat"] == ("literal", "payload\n")
    # A builtin that runs shell code from an option may rewire stdin like `eval`.
    for command in ("mapfile -C 'trap x DEBUG' -c 1 a; cat", "readarray -tC f a; cat", "bind -x '\"\\C-x\":f'; cat", "mapfile $o a; cat"):
        assert stdin_of(command)["cat"][0] == "unknown", command
    assert stdin_of("mapfile -t a; cat")["cat"] == ("terminal", None)
    # `fc` re-runs history lines in the current shell (interactive bash 5.3).
    assert stdin_of("fc -s; cat")["cat"][0] == "unknown"
    assert stdin_of("alias x=y; cat")["cat"][0] == "unknown"
    assert not bashwalker.walk("alias").untrusted  # listing defines nothing
    # A rewiring command is not exempt: an earlier one rewires it too (bash 5.3:
    # `exec </x; exec bash >/dev/null` runs /x).
    walked = bashwalker.walk("exec </tmp/payload; exec bash >/dev/null")
    assert [i.stdin.kind for i in walked.invocations] == ["unknown", "unknown"]
    assert stdin_of("PATH=x >/dev/null")[""][0] == "unknown"  # untrusted (MISSING)


@pytest.mark.parametrize("command, kinds", [
    ("a | b && c", "terminal pipe terminal"),
    ("a | b | c && d", "terminal pipe pipe terminal"),
    ("a | b | c || d | e", "terminal pipe pipe terminal pipe"),
    ("a | b | c && d || e", "terminal pipe pipe terminal terminal"),
    ("a | b | c && d <f", "terminal pipe pipe unknown"),
    ("a | b | c && d &", "unknown pipe pipe unknown"),
    ("a | b | { c && d; }", "terminal pipe pipe pipe"),
    ("{ a | b | c && d; } <f", "unknown pipe pipe unknown"),
    ("z | { a | b | c && d; }", "terminal pipe pipe pipe pipe"),
    ("a | b | c && d 2>x | e", "terminal pipe pipe terminal pipe"),
    ("a <<E | b && c 2>x | d\nx\nE", "literal pipe terminal pipe"),
    ("a <<E | b | c | d && e\nx\nE", "literal pipe pipe pipe terminal"),
    ("a <<E | b | c | d && e | g || h\nx\nE", "literal pipe pipe pipe terminal pipe terminal"),
    ("a | b | c && d | e | g && h", "terminal pipe pipe terminal pipe pipe terminal"),
    ("a || b 2>x | c 2>&1 | d", "terminal terminal pipe pipe"),
    ("a <<E | b && c\nx\nE", "literal pipe terminal"),
    ("a <<E | b | c && d\nx\nE", "literal pipe pipe terminal"),
    ("a <<E || b | c\nx\nE", "literal terminal pipe"),
    ("a <<<x <<E && b\ny\nE", "literal unknown"),
    ("z | a <<E && b\nx\nE", "terminal literal unknown"),
])
def test_a_command_after_a_pipeline_reads_the_shell_s_stdin(command, kinds):
    """The grammar puts `&& d` inside the pipeline, and `&& b` under the here-doc."""
    walked = bashwalker.walk(command)
    assert walked.untrusted == ()
    got = {i.words[0].text: i.stdin.kind for i in walked.invocations}
    assert " ".join(got[name] for name in sorted(got, key=command.index)) == kinds


@pytest.mark.parametrize("command, kinds", [
    # `exec COMMAND`: its redirects are that command's.
    ("a | exec b f 2>/dev/null", "a:terminal exec:pipe"),
    ("exec bash <<<x", "exec:literal"),
    ("a | exec -a n b </dev/null", "a:terminal exec:unknown"),
    # A lone `exec`: they stay, for the later commands of the same shell.
    ("a | { exec -a n </dev/null; b; }", "a:terminal b:unknown"),
    ("a; exec <x; b; c | d", "a:terminal b:unknown c:unknown d:pipe"),
    ("exec -c -l -a n -- <x; b", "b:unknown"),
    ("e\\xec <x; b", "b:unknown"),
    ("command exec <x; b", "b:unknown"),
    ("time -p exec <x; b", "b:unknown"),
    ("! exec <x; b", "b:unknown"),
    ("a || exec <x; b", "a:terminal b:unknown"),
    ("if exec <x; then b; else c; fi", "b:unknown c:unknown"),
    ("{ exec <x; } 2>/dev/null; b", "b:unknown"),
    ("exec <<<x; b", "exec:literal b:unknown"),
    ("exec <x; b <<<y", "b:literal"),
    ("exec <x; b $(c)", "b:unknown c:unknown"),
    ("exec <<E && b\nx\nE", "b:unknown"),
    ("{ exec <x; } 3<<E && b\nx\nE", "b:unknown"),
    # Only a redirect that may touch descriptor 0 changes stdin.
    ("exec 2>/dev/null; b", "b:terminal"),
    ("exec >log 2>&1; a | b", "a:terminal b:pipe"),
    ("exec 3<x 4<&0; b", "b:terminal"),
    ("exec 3<&0-; b", "b:unknown"),
    ("exec 0<&-; b", "b:unknown"),
    ("exec {v}<&-; b", "b:unknown"),
    ("exec 3>&$x; b", "b:unknown"),
    # What a subshell does ends with it.
    ("(exec <x; a); b", "a:unknown b:terminal"),
    ("a | exec <x; b", "a:terminal b:terminal"),
    ("exec <x | a; b", "a:pipe b:terminal"),
    ("a $(exec <x; b); c", "a:terminal b:unknown c:terminal"),
    ("a <(exec <x; b); c", "a:terminal b:unknown c:terminal"),
    ("exec <x & b", "b:terminal"),
    ("a | { exec <x; b; }; c", "a:terminal b:unknown c:terminal"),
    # The grammar puts a list into a pipeline; bash runs its `exec` in the shell itself.
    ("a | b | c && exec <x\nd", "a:terminal b:pipe c:pipe d:unknown"),
    ("a <<E | b && exec <x\nx\nE\nd", "a:literal b:pipe d:unknown"),
    ("a | b <<E && exec <x\nx\nE\nc", "a:terminal b:literal c:unknown"),
    ("a | b 2>y <<E | c || exec <x\nx\nE\nd", "a:terminal d:unknown"),
    ("exec <x || a 2>y | b 2>&1 | c\nd", "a:unknown d:unknown"),
    # In a loop, the next pass reads it too; a command before the loop does not.
    ("a; while :; do b; exec <x; done; c", "a:terminal b:unknown c:unknown"),
    ("for i in 1 2; do (a; exec <x); done; b", "a:terminal b:terminal"),
    ("for i in 1 2; do a; exec 2>x; done", "a:terminal"),
    # A function runs where it is called, so its `exec` may change any command's stdin.
    ("a; f() { exec <x; }; f; b", "a:unknown b:unknown"),
    ("a; f() ( exec <x ); f; b", "a:terminal b:terminal"),
    ("f() { exec 2>x; }; f; b", "b:terminal"),
    # bash 5.1 and 5.2 keep the redirects of an `exec` that fails, 5.3 undoes them.
    ("exec -z <x; b", "b:unknown"),
    ("shopt -s execfail; exec nosuch <x; b", "b:unknown"),
    # Code the walker does not see may run any `exec`.
    ("a; exec 2>x; eval y", "a:unknown"),
])
def test_exec_changes_the_stdin_of_what_runs_after_it(command, kinds):
    """#202"""
    walked = bashwalker.walk(command)
    assert walked.untrusted == ()
    got = {i.words[0].text: i.stdin.kind for i in walked.invocations}
    for expected in kinds.split():
        name, kind = expected.split(":")
        assert got[name] == kind, (command, name)


@pytest.mark.parametrize("command, kinds", [
    ("a; : 3<&0-; b", "a:terminal b:unknown"),
    ("{ a; } 3<&0-; b", "a:unknown b:unknown"),
    ("export A=1 3>&0-; b", "b:unknown"),
    ("[ a ] 3<&0-; b", "b:unknown"),
    ("3<&00-; b", "b:unknown"),
    ("[[ a ]] 3<&0-; b", "b:unknown"),
    (": 3<&$y-; b", "b:unknown"),
    ("for i in 1 2; do a; : 3<&0-; done", "a:unknown"),
    ("f() { :; } 3<&0-; a; f; b", "a:unknown b:unknown"),
    ("(: 3<&0-); b", "b:terminal"),
    ("a | : 3<&0-; b", "a:terminal b:terminal"),
    (": 3<&0; b", "b:terminal"),
    (": 3<&4-; b", "b:terminal"),
    (": 2>&$y; b", "b:terminal"),
])
def test_moving_descriptor_0_away_closes_the_shell_s_stdin(command, kinds):
    walked = bashwalker.walk(command)
    assert walked.untrusted == ()
    got = {i.words[0].text: i.stdin.kind for i in walked.invocations}
    for expected in kinds.split():
        name, kind = expected.split(":")
        assert got[name] == kind, (command, name)


def test_rule3_path_stdin_keeps_its_redirect():
    # The stdin is unknown, but the redirect stays for a caller that resolves the path
    # when the command runs. Only fd 0 is stdin.
    assert stdin_of("cat 1<f")["cat"] == ("terminal", None)
    (invocation,) = bashwalker.walk("cat <self/fd/4").invocations
    assert invocation.stdin.kind == "unknown"
    assert [(r.operator, r.target.text) for r in invocation.redirects] == [("<", "self/fd/4")]


@pytest.mark.parametrize("key", ["'a\\\nb'", "'a b'", '"a b"', "'a;b'"])
@pytest.mark.parametrize("before", ["", "</dev/null "])
def test_a_named_descriptor_keeps_its_quoted_key(before, key):
    """#110: bash assigns the descriptor to the key as quoted, backslash-newline or blank
    included, and passes no argument."""
    walked = bashwalker.walk(f": {before}{{v[{key}]}}>/dev/null")
    assert [w.text for w in walked.invocations[0].words] == [":"]
    redirect = walked.redirects[-1]
    assert redirect.descriptor == f"{{v[{key}]}}"
    assert redirect.display == f"{{v[{key}]}}>/dev/null"
    assert walked.untrusted  # the key is an index the walker cannot prove is a number


def test_words_next_to_redirects_are_kept():
    def words(command):
        (invocation,) = bashwalker.walk(command).invocations
        return [w.text for w in invocation.words], [
            (r.descriptor, r.operator) for r in invocation.redirects
        ]

    assert words("rm -rf />/dev/null") == (["rm", "-rf", "/"], [(None, ">")])
    assert words("sudo rm -rf /etc>x") == (["sudo", "rm", "-rf", "/etc"], [(None, ">")])
    assert words("rm -rf ~>/dev/null") == (["rm", "-rf", "~"], [(None, ">")])
    assert words("cat a3>f") == (["cat", "a3"], [(None, ">")])
    assert words('echo "3">f') == (["echo", "3"], [(None, ">")])
    assert words("echo x}>f") == (["echo", "x}"], [(None, ">")])
    assert words("cat 0>&-") == (["cat"], [("0", ">&-")])
    assert words("echo {x}>f") == (["echo"], [("{x}", ">")])
    # Only what bash itself takes as a descriptor (checked against bash 5.3): ASCII
    # digits, `{name}` and `{name[subscript]}`. Every other token stays an argument.
    for token in ("{fd}", "{_a1}", "{A9}", "{a[1]}", "{a[$i]}", "12"):
        assert words(f"printf x {token}>f") == (["printf", "x"], [(token, ">")]), token
    for token in ("١", "٣", "{a,b}", "{x-y}", "{1x}", "{}", "{a[]}", "{a[x]]}", "{a[1][2]}", "{é}"):
        assert words(f"rm {token}>f") == (["rm", token], [(None, ">")]), token
    # `&>` and `&>>` take no descriptor: a number or `{name}` right before them is an
    # argument (bash 5.3: `printf "<%s>" 0&>out` writes `<0>`).
    for token in ("0", "2", "{fd}"):
        for op in ("&>", "&>>"):
            assert words(f"rm {token}{op}f") == (["rm", token], [(None, op)]), (token, op)
    (invocation,) = bashwalker.walk("PATH=/tmp/evil >/dev/null").invocations
    assert [(a.name, a.role) for a in invocation.assignments] == [("PATH", "standalone")]
    assert [w.text for w in invocation.words] == [""]


@pytest.mark.parametrize("command, name, role", [
    ("export F\\\nOO=bar", "FOO", "declaration"),
    ("F\\\nOO=bar", "FOO", "standalone"),
    ("F\\\nOO=bar ls", "FOO", "prefix"),
    ("F\\\nOO[1]=bar", "FOO", "standalone"),
    ("for F\\\nOO in a; do :; done", "FOO", "loop"),
    (": ${F\\\nOO:=bar}", "FOO", "default"),
])
def test_a_name_across_a_continuation_is_the_one_bash_assigns(command, name, role):
    """#129: `Assignment.name` is the identifier, not its spelling."""
    walked = bashwalker.walk(command)
    assert [(a.name, a.role) for a in walked.assignments] == [(name, role)]
    assert "backslash-newline" in walked.untrusted


def test_a_code_variable_across_a_continuation_keeps_its_reason():
    for command in ("PS\\\n4=x", "for PS\\\n4 in x; do :; done"):
        assert "a variable bash runs as code (PS4, PROMPT_COMMAND, …) is set" in (
            bashwalker.walk(command).untrusted
        )


def test_prefix_before_words_that_may_expand_to_nothing_is_standalone():
    # #28. Checked against bash 5.3 (`env -i bash --norc --noprofile -c '…; echo $PATH'`):
    # when the words expand to no command name, bash runs no command and keeps the
    # assignment in the shell, so it is not a one-command prefix.
    def roles(command):
        invocation = bashwalker.walk(command).invocations[-1]
        return [(a.name, a.role) for a in invocation.assignments]

    for command in (
        "PATH=/tmp/x $(true)",
        "PATH=/tmp/x `true`",
        "PATH=/tmp/x $e",
        "PATH=/tmp/x ${e:-}",
        'PATH=/tmp/x "$@"',
        'PATH=/tmp/x "${a[@]}"',
        "PATH=/tmp/x $(true) $(true)",
        "PATH=/tmp/x $(true) >/dev/null",
        "PATH=/tmp/x $(true) <&-",
        # With `shopt -s nullglob` (trusted, ADR-0010) a glob that matches nothing
        # vanishes too.
        "PATH=/tmp/x /nonexist*",
    ):
        assert roles(command) == [("PATH", "standalone")], command
    assert roles("LD_PRELOAD=/tmp/x.so $e") == [("LD_PRELOAD", "standalone")]
    assert roles("A=1 B=2 $e") == [("A", "standalone"), ("B", "standalone")]
    # The walk's list and the invocation's list hold the same records.
    walked = bashwalker.walk("A=1 B=$(x) C=3 $e")
    (invocation,) = [i for i in walked.invocations if i.assignments]
    assert len(walked.assignments) == 3
    assert all(a is b for a, b in zip(walked.assignments, invocation.assignments, strict=True))
    assert {a.role for a in walked.assignments} == {"standalone"}
    walked = bashwalker.walk("PATH=/tmp/x $(true)")
    assert [(a.name, a.role) for a in walked.assignments] == [("PATH", "standalone")]
    assert not walked.untrusted
    # A literal word always gives a command name, so a command runs and the assignment
    # is its prefix: `PATH=/tmp/x $(true) /bin/echo hi` prints `hi` and leaves PATH.
    for command in (
        "PATH=/tmp/x $(true) /bin/echo hi",
        "PATH=/tmp/x $e ls",
        "PATH=/tmp/x $e <f ls",
        "PATH=/tmp/x ''",
        "PATH=/tmp/x ls $e",
    ):
        assert roles(command) == [("PATH", "prefix")], command


def test_a_word_split_by_a_line_continuation_is_one_word():
    """#55: bash removes an unquoted backslash-newline before it splits words, so
    `al\\<newline>pha` is the one word `alpha`. The grammar splits it in two; the walk
    joins the pieces back, keeps the source as written, and the word stays non-literal and
    the tree untrusted, as for any line continuation."""
    def words(line):
        return [(w.text, w.source, w.literal) for w in bashwalker.walk(line).invocations[0].words]

    walked = bashwalker.walk("printf '%s\\n' al\\\npha")
    assert [(w.text, w.source, w.literal) for w in walked.invocations[0].words][2:] == [
        ("alpha", "al\\\npha", False)
    ]
    assert "backslash-newline" in walked.untrusted
    assert words("echo al\\\n\\\npha") == [("echo", "echo", True),
                                          ("alpha", "al\\\n\\\npha", False)]
    assert words("ec\\\nho x")[0] == ("echo", "ec\\\nho", False)  # the command word
    assert words("echo al\\\\\\\npha")[1] == ("al\\pha", "al\\\\\\\npha", False)
    assert words("export SUDO_PRO\\\nMPT=x")[1][0] == "SUDO_PROMPT=x"
    # A continuation between `$` and its quote is removed first: `$\<newline>'\x41'` is A.
    assert words("echo x\\\n$\\\n'\\x41'")[1][0] == "xA"
    walked = bashwalker.walk("export A=x\\\n$\\\n'\\x41'")
    assert [(a.name, a.value.text) for a in walked.assignments] == [("A", "xA")]
    # The operand's one assignment, in its place, not also the grammar's fragment `FOO=x`.
    for line, records in (
        ("export FOO=x\\\ny", [("FOO", "xy")]),
        ("export A=1 FOO=x\\\ny B=2", [("A", "1"), ("FOO", "xy"), ("B", "2")]),
        ("export FOO=x\\\ny FOO=z", [("FOO", "xy"), ("FOO", "z")]),  # bash leaves z
        ("export FOO\\\n=x FOO=z", [("FOO", "x"), ("FOO", "z")]),  # no fragment record
        ("export 'A=1' A=2", [("A", "1"), ("A", "2")]),  # source order, also when quoted
        # The parsed name stands, whatever its subscript holds; the value runs on.
        ('declare -A A["x[y]"]=a\\\nb', [("A", "ab")]),
        ("declare A[${B[0]}]=x\\\ny", [("A", "xy")]),
        ("export A+=x\\\ny", [("A", "xy")]),
        ("declare -\\\nx A=1", [("A", "1")]),  # `-x` is an option, not an operand
    ):
        walked = bashwalker.walk(line)
        assert [(a.name, a.value.text) for a in walked.assignments] == records, line
        assert list(walked.invocations[0].assignments) == walked.assignments
    # The fragment's value word gives way to the operand's, so the walk's words agree with
    # its records: `PS4` alone is no value here.
    walked = bashwalker.walk("export NAME=PS4\\\n_suffix")
    assert [w.text for w in walked.words] == ["PS4_suffix", "export", "NAME=PS4_suffix"]
    assert not any("PS4" in reason for reason in walked.untrusted)
    walked = bashwalker.walk("export A=$(X=1; echo)\\\ny")
    assert [w.text for w in walked.words][:3] == ["$(X=1; echo)y", "1", "echo"]
    # A continuation that runs across a grammar field: a prefix value into the command
    # name, a here-string's word into an argument, the declaration keyword into a word.
    def facts(line):
        walked = bashwalker.walk(line)
        return ([w.text for w in walked.invocations[0].words],
                [(a.name, a.value.text, a.role) for a in walked.assignments])

    assert facts("A=x\\\ny printf ok") == (["printf", "ok"], [("A", "xy", "prefix")])
    assert facts("A=x\\\ny B=1 ls") == (["ls"], [("A", "xy", "prefix"), ("B", "1", "prefix")])
    # With the continuation removed the line is one assignment and no command (#118).
    walked = bashwalker.walk("A=x\\\ny")
    assert walked.invocations == []
    assert [(a.name, a.value.text, a.value.source, a.role) for a in walked.assignments] == [
        ("A", "xy", "x\\\ny", "standalone")
    ]
    # Each later word is joined before it is read, and taken as a prefix only when its
    # whole text is an assignment bash reads (#113, bash 5.3.9 in the C locale).
    assert facts("A=x\\\ny B=z\\\np printenv A B") == (
        ["printenv", "A", "B"], [("A", "xy", "prefix"), ("B", "zp", "prefix")]
    )
    assert facts("A=x\\\ny B\\\n=1 printenv B") == (
        ["printenv", "B"], [("A", "xy", "prefix"), ("B", "1", "prefix")]
    )
    assert facts("A=x\\\ny 'B=1' printf ok") == (["B=1", "printf", "ok"], [("A", "xy", "prefix")])
    walked = bashwalker.walk("cat <<<al\\\npha x")
    assert [w.text for w in walked.invocations[0].words] == ["cat", "x"]
    assert [r.target.text for r in walked.redirects] == ["alpha"]  # not literal: no feed
    assert facts("expo\\\nrt A=1") == (["export", "A=1"], [("A", "1", "declaration")])
    assert facts("export\\\nfoo A=1") == (["exportfoo", "A=1"], [])  # runs `exportfoo`
    # A rejoined or quoted operand's record keeps its place next to records nested in
    # another operand's value (#102): the walk's list stays in source order.
    for line in ('export A=(x)y B="$(C=1)"', "export 'A=1' B=\"$(export C=3)\""):
        walked = bashwalker.walk(line)
        assert [a.name for a in walked.assignments] == ["A", "B", "C"], line
        assert [a.name for a in walked.invocations[-1].assignments] == ["A", "B"], line
    # The operand is read as one word, so its subscript is evaluated as for any operand
    # read from text; a plain number is not.
    assert "declaration operand with a subscript bash evaluates" in bashwalker.walk(
        "declare A[1+2]=(x)y"
    ).untrusted
    assert not bashwalker.walk("declare A[1]=(x)y").untrusted
    # A command word joined across a continuation always gives a command: A stays a
    # prefix of `echo`.
    walked = bashwalker.walk("A=1 ec\\\nho")
    assert [(a.name, a.role) for a in walked.assignments] == [("A", "prefix")]
    # A descriptor a continuation runs through is read as bash reads it once the
    # continuation is removed (#118): `1\\<newline>2>x` is descriptor 12. Its display keeps
    # the spelling. The tree stays untrusted, as for any continuation.
    for line, words_left, descriptor in (
        ("cat 1\\\n2>/x", ["cat"], "12"),
        ("cat </dev/null 1\\\n2>/dev/null", ["cat"], "12"),
        ("cat a\\ \\\n2\\\n>out", ["cat", "a 2"], None),  # bash: the argument `a 2`
        ("cat <in 2\\\n>out", ["cat"], "2"),  # bash: descriptor 2
        ("cat </dev/null {fd[1\\\n2]}>/dev/null", ["cat"], "{fd[12]}"),  # after a target
    ):
        walked = bashwalker.walk(line)
        assert "backslash-newline" in walked.untrusted, line
        assert [w.text for w in walked.invocations[0].words] == words_left, line
        assert walked.redirects[-1].descriptor == descriptor, line
    assert bashwalker.walk("cat 1\\\n2>/x").redirects[0].display == "1\\\n2>/x"
    # In a comment bash keeps the backslash (`# 2\\<newline>>out` is a comment, then
    # `>out`): the line is walked as written, untrusted.
    walked = bashwalker.walk("echo ok # 2\\\n>out")
    assert "backslash-newline" in walked.untrusted
    assert [w.text for w in walked.invocations[0].words] == ["echo", "ok"]
    # bash reads the file `2`, then `>out`; the walk flags the descriptor it cannot tell
    # from the target before.
    walked = bashwalker.walk("printf ok >2\\\n>out")
    assert "redirect descriptor that is the target of the one before" in walked.untrusted
    # A continuation before the token joins it to nothing: `2` is the descriptor.
    walked = bashwalker.walk("cat \\\n2>/x")
    assert [w.text for w in walked.invocations[0].words] == ["cat"]
    assert walked.redirects[-1].descriptor == "2"
    # An option split by a continuation is still read: `-px` only displays.
    assert bashwalker.walk("declare -p\\\nx A=1").assignments == []
    # Controls: a quoted newline is part of the word, not a continuation; an escaped
    # backslash before a newline leaves the newline to end the command; a continuation
    # after a blank does not join the words around it.
    assert words("printf '%s\\n' 'al\\\npha'")[2] == ("al\\\npha", "'al\\\npha'", True)
    walked = bashwalker.walk("echo al\\\\\npha")
    assert [[w.text for w in i.words] for i in walked.invocations] == [["echo", "al\\"], ["pha"]]
    assert words("echo a\\\n b") == [("echo", "echo", True), ("a", "a", True), ("b", "b", True)]
    # Also where the walk publishes words outside simple commands.
    walked = bashwalker.walk("for i in al\\\npha; do :; done")
    assert [(c.role, c.word.text) for c in walked.construct_words] == [("for_word", "alpha")]
    walked = bashwalker.walk("cat <a\\\nb")
    assert [r.target.text for r in walked.redirects] == ["ab"]
    assert [w.text for w in walked.invocations[0].words] == ["cat"]


UNREMOVED = "backslash-newline the walker could not remove"


@pytest.mark.parametrize("line", [
    # bash removes the continuation, but the first tree reads single quotes there (bash
    # 5.3.9: `'ab'`, `ab`, no match), so no tree shows what bash keeps (proposal 0002).
    "unset v; echo \"${v:-'a\\\nb'}\"",
    "printf %s `printf %s 'a\\\nb'`",
    "printf %s `printf %s 'a\\\\\\\nb'`",  # in backticks also after an escaped backslash
    "[[ ab =~ a'\\\n'b ]]",
])
def test_a_continuation_no_tree_shows_is_walked_as_written_and_untrusted(line):
    assert UNREMOVED in bashwalker.walk(line).untrusted


def test_a_continuation_in_a_span_the_tree_keeps_is_walked_as_written():
    """#118: in a comment or single quotes bash keeps the backslash-newline. Such a line
    is walked as written, with no reason of its own beyond the scan's."""
    walked = bashwalker.walk("echo a\\\n#b\\\nc")  # bash: `a#bc`; the tree a comment
    assert "backslash-newline" in walked.untrusted and UNREMOVED not in walked.untrusted
    assert [[w.text for w in i.words] for i in walked.invocations] == [["echo", "a"], ["c"]]
    # Text in single quotes, as today: trusted when nothing else flags the line.
    walked = bashwalker.walk("printf '%s' 'a\\\nb'")
    assert walked.untrusted == ()
    assert [w.text for w in walked.invocations[0].words] == ["printf", "%s", "a\\\nb"]


@pytest.mark.parametrize("line", [
    "cat <<'E'\na\\\nE",  # a quoted here-doc body keeps it
    "echo a\\\\\nb",  # an escaped backslash, then a newline that ends the command
    "printf ok\\\n",  # at the end: `bash -c` removes it and runs `printf ok`
])
def test_removing_continuations_drops_no_reason(line):
    """#118: the scan runs on the line as written, so a line it flags stays untrusted."""
    assert "backslash-newline" in bashwalker.walk(line).untrusted


@pytest.mark.parametrize("line, body", [
    ("cat <<'E'\n\\\nx\nE\n", "\\\nx\n"),
    ('cat <<"E"\n\\\n\\\nx\nE\n', "\\\n\\\nx\n"),
    ("cat <<'E' \\\n -n\n\\\nx\nE\n", "\\\nx\n"),  # one on the command line too
])
def test_a_continuation_that_starts_a_quoted_heredoc_body_is_kept(line, body):
    """#131: bash keeps a backslash-newline in a quoted here-doc body (5.3.9 prints it),
    also as its first line, which the grammar places before the body."""
    walked = bashwalker.walk(line)
    assert [r.feed.value for r in walked.redirects] == [body]
    assert [c.word.text for c in walked.construct_words] == [body]
    assert "backslash-newline" in walked.untrusted


def test_a_trailing_continuation_is_removed_as_bash_c_does():
    walked = bashwalker.walk("printf ok\\\n")
    assert [[w.text for w in i.words] for i in walked.invocations] == [["printf", "ok"]]


@pytest.mark.parametrize("line", [
    "printf '%s\\n' al\\\npha",
    "ec\\\nho a\\\nb c",
    "echo al\\\n'pha' \"x\\\ny\" $'a'\\\nb",
    "echo x\\\n$\\\n'\\x41'",
    "A=x\\\ny printenv A",
    "export A=x\\\ny",
    "for i in al\\\npha; do :; done",
    "cat <a\\\nb 1\\\n2>/x",
])
def test_normalized_words_keep_their_spelling_and_rule3(line):
    """#118: a word read from the joined text shows the line as written. Its parts join to
    its source, it is literal only when all parts are, and a part a continuation ran
    through is not literal."""
    walked = bashwalker.walk(line)
    assert UNREMOVED not in walked.untrusted, line
    words = [*walked.words, *(c.word for c in walked.construct_words)]
    words += [r.target for r in walked.redirects if r.target is not None]
    assert any("\\\n" in w.source for w in words), line
    for word in words:
        if word.parts is None:
            continue
        assert "".join(p.source for p in word.parts) == word.source, word
        assert word.literal == all(p.literal for p in word.parts), word
        if "\\\n" in word.source:
            assert not word.literal, word
    for redirect in walked.redirects:
        assert line[redirect.start :].startswith(redirect.display[:1]), redirect


def test_a_here_string_word_keeps_the_substitution_it_touches():
    """bash reads `<<<a<(echo b)` as one word (`a/dev/fd/63`); the grammar ends the word
    at `a`. The touching piece joins it, with no continuation (#118 review)."""
    walked = bashwalker.walk("cat <<<a<(echo b)")
    assert [w.text for w in walked.invocations[-1].words] == ["cat"]
    assert [r.target.text for r in walked.redirects] == ["a<(echo b)"]
    assert walked.redirects[0].feed.kind == "unknown"


def test_a_line_walked_as_written_gives_the_grammars_split():
    """#135, proposal 0002 step 1: the continuation in single quotes is text, so nothing
    is removed and no piece is rejoined. bash's here-string is `alpha`; the walk reports
    the grammar's `al`, with `pha` as an argument. The line is untrusted, so these facts
    are best-effort: changing them is allowed, but a deliberate choice."""
    walked = bashwalker.walk("cat <<<al\\\npha 'a\\\nb'")
    assert "backslash-newline" in walked.untrusted
    assert [w.text for w in walked.invocations[0].words] == ["cat", "pha", "a\\\nb"]
    assert [r.target.text for r in walked.redirects] == ["al"]


def test_a_descriptor_name_with_a_lone_surrogate_is_walked():
    walked = bashwalker.walk("cat </dev/null {fd[\udc80]}>/dev/null")
    assert walked.redirects[-1].display.startswith("{fd[")


@pytest.mark.parametrize("text", ["\udc80", "\ud800", "a\udcffb", "é\udcc3", "\udce9t\udce9"])
@pytest.mark.parametrize("form", [
    "[[ -f {} ]]", "[[ a == {} ]]", "[[ {} != b ]]", "[[ a =~ {} ]]", "[[ a =~ ^({})+$ ]]",
    "[[ -n x && {} ]]", '[[ "{}" == a ]]', "echo {}", "case {} in {}) :;; esac",
])
def test_a_lone_surrogate_does_not_make_the_walk_raise(form, text):
    """#214: the grammar splits the surrogate's bytes between nodes."""
    walked = bashwalker.walk(form.replace("{}", text))
    assert walked.untrusted == bashwalker.walk(form.replace("{}", "x")).untrusted


@pytest.mark.parametrize("command", [
    "echo <\udbff\udfff(ls) >(cat)\udc80", "$'s\udcff\x00\udce9t\udce9' -H",
    "cat <<\x00E\udc80\udcbf'\n$x\nE",
])
def test_a_word_cut_inside_a_character_is_refused(command):
    """#214: refused, and nothing the exception carries holds the input."""
    with pytest.raises(bashwalker.ParseRefused, match="cut inside a character") as refused:
        bashwalker.walk(command)
    assert refused.value.__context__ is None


def test_rule5_continuation_removal_is_linear(monkeypatch):
    """#118: finding the continuations looks back over each one's own backslashes, and a
    line of many continuations is walked in time that grows with its length."""
    looked = []
    real = continuations._escaped

    def counted(source, i):
        run = 0
        while i - run - 1 >= 0 and source[i - run - 1] == 0x5C:
            run += 1
        looked.append(run + 1)
        return real(source, i)

    monkeypatch.setattr(continuations, "_escaped", counted)
    limits = bashwalker.Limits(max_input_bytes=1 << 20, max_work=1 << 22)
    for unit in (" a\\\nb", "\\\\\\\\\\\n"):
        cost = {}
        for n in (300, 3000):
            looked.clear()
            bashwalker.walk("echo" + unit * n, limits)
            assert looked
            cost[n] = sum(looked)
        assert cost[3000] <= 12 * cost[300], (unit, cost)
    start = time.perf_counter()
    bashwalker.walk("echo" + " a\\\nb" * 1600)  # just under 8 KiB
    assert time.perf_counter() - start < 1.0


def test_rule3_literal_flag():
    def second_word(command):
        return bashwalker.walk(command).invocations[-1].words[1]

    assert not second_word("cat ~/x").literal
    assert second_word("cat '~'/x").literal
    assert second_word("cat \\~/x").literal
    assert second_word("cat '~'/x").text == "~/x"
    for command in (
        "cat $x",
        "cat `x`",
        "cat *.c",
        "cat a?",
        "cat [ab]",
        "cat {a,b}",
        'cat "$x"',
        "cat $'x'",
        "cat x=~/y",
        "cat a:~/y",
    ):
        assert not second_word(command).literal, command
    for command in ("cat plain", "cat 'a b'", 'cat "a b"', "cat a\\*b", "cat a=b"):
        assert second_word(command).literal, command
    assert not bashwalker.walk("A=x:~/b").assignments[0].value.literal
    assert bashwalker.lex_word("~/x")[1] == frozenset({"leading-tilde"})
    # `$'…'` text is decoded as bash decodes it; the word stays non-literal.
    assert bashwalker.lex_word("$'PS\\064'") == ("PS4", frozenset({"expansion"}))
    assert bashwalker.lex_word("a$'\\x2f'b") == ("a/b", frozenset({"expansion"}))
    assert bashwalker.lex_word("$'it\\'s'")[0] == "it's"
    assert bashwalker.lex_word('$"PS4"') == ("PS4", frozenset({"locale translation"}))


def construct_words(command: str) -> list[tuple[str, str, bool]]:
    walked = bashwalker.walk(command)
    return [(c.role, c.word.text, c.word.literal) for c in walked.construct_words]


# Words outside simple commands, each with its role (#58); checked against bash 5.3.
CONSTRUCT_WORDS = {
    # `$'…'` inside a regex's `${…}`: its `\'` does not close it (#82; bash 5.3 matches
    # `[[ "it's" =~ ${v:-$'it\'s'} ]]`).
    "[[ x =~ ${v:-$'it\\'s'} ]]": [("test_operand", "x", True),
                                   ("test_regex", "${v:-it's}", False)],
    # A `#` inside a word is no comment, and `]]` may be followed by any metacharacter.
    "[[ a#b == a# ]]": [("test_operand", "a#b", True), ("test_pattern", "a#", True)],
    "[[ a ]];b": [("test_operand", "a", True)],
    "[[ a ]]&&b": [("test_operand", "a", True)],
    "[[ a ]]|cat": [("test_operand", "a", True)],
    "[[ a ]] # c": [("test_operand", "a", True)],
    "for f in a \"b\"c; do :; done": [("for_word", "a", True), ("for_word", "bc", True)],
    "select f in a b; do :; done": [("for_word", "a", True), ("for_word", "b", True)],
    "for f; do :; done": [],
    "case x in y|'z') :;; (w) :;; esac": [
        ("case_word", "x", True),
        ("case_pattern", "y", True),
        ("case_pattern", "z", True),
        ("case_pattern", "w", True),
    ],
    "[[ x == y && -f 'p q' || ! ( a < b ) ]]": [
        ("test_operand", "x", True),
        ("test_pattern", "y", True),
        ("test_operand", "p q", True),
        ("test_operand", "a", True),
        ("test_operand", "b", True),
    ],
    "[[ a==b ]]": [("test_operand", "a==b", True)],
    # The word after `==`, `=`, `!=` or `=~` is its right side, whatever the grammar nests
    # under it (it may put a following `&&`/`||` inside the comparison).
    "[[ alphabet =~ pha || x == y ]]": [
        ("test_operand", "alphabet", True),
        ("test_regex", "pha", False),
        ("test_operand", "x", True),
        ("test_pattern", "y", True),
    ],
    "[[ alphabet =~ pha && x = x ]]": [
        ("test_operand", "alphabet", True),
        ("test_regex", "pha", False),
        ("test_operand", "x", True),
        ("test_pattern", "x", True),
    ],
    "[[ a = b && c || d != e ]]": [
        ("test_operand", "a", True),
        ("test_pattern", "b", True),
        ("test_operand", "c", True),
        ("test_operand", "d", True),
        ("test_pattern", "e", True),
    ],
    "[[ ! a == b || ( c != \"d\"e ) ]]": [
        ("test_operand", "a", True),
        ("test_pattern", "b", True),
        ("test_operand", "c", True),
        ("test_pattern", "de", True),
    ],
    "[[ x && ! y =~ z ]]": [
        ("test_operand", "x", True),
        ("test_operand", "y", True),
        ("test_regex", "z", False),
    ],  # one word to bash: a one-word test
    "[[ 1 -eq 2 ]]": [("test_operand", "1", True), ("test_operand", "2", True)],
    "[[ x != y ]]": [("test_operand", "x", True), ("test_pattern", "y", True)],
    # A regex matches anywhere in the string (`[[ xfoo =~ foo ]]`): never its own text.
    "[[ x =~ ab ]]": [("test_operand", "x", True), ("test_regex", "ab", False)],
    "[[ x =~ (a|b) ]]": [("test_operand", "x", True), ("test_regex", "(a|b)", False)],
    "[[ x == \"a b|c\" && y ]]": [
        ("test_operand", "x", True),
        ("test_pattern", "a b|c", True),
        ("test_operand", "y", True),
    ],
    "[[ x == y\n]]": [("test_operand", "x", True), ("test_pattern", "y", True)],
    # A word that looks like an operator is an operand where bash reads one (#74; bash 5.3
    # compares the files `-foo` and `bar`; `[[ -nt ]]` is `[[ -n -nt ]]`).
    "[[ -foo -nt bar ]]": [("test_operand", "-foo", True), ("test_operand", "bar", True)],
    "[[ -foo ]]": [("test_operand", "-foo", True)],
    "[[ -nt ]]": [("test_operand", "-nt", True)],
    "[[ -f -nt ]]": [("test_operand", "-nt", True)],
    "[[ -a -a ]]": [("test_operand", "-a", True)],
    "[[ a -nt -b ]]": [("test_operand", "a", True), ("test_operand", "-b", True)],
    "[[ -foo == -y ]]": [("test_operand", "-foo", True), ("test_pattern", "-y", True)],
    "[[ - -nt x ]]": [("test_operand", "-", True), ("test_operand", "x", True)],
    "[[ + -nt x ]]": [("test_operand", "+", True), ("test_operand", "x", True)],
    "[[ -- -nt x ]]": [("test_operand", "--", True), ("test_operand", "x", True)],
    "[[ x =~ ($'a\\'b') ]]": [("test_operand", "x", True), ("test_regex", "(a'b)", False)],
    "[[ x =~ ($'a$b'c) ]]": [("test_operand", "x", True), ("test_regex", "(a$bc)", False)],
    "[[ x =~ ${v:-<} ]]": [("test_operand", "x", True), ("test_regex", "${v:-<}", False)],
    "[[ x =~ ${v:-\"{\"} ]]": [("test_operand", "x", True), ("test_regex", "${v:-{}", False)],
    "[[ x =~ ${v:-[{]} ]]": [("test_operand", "x", True), ("test_regex", "${v:-[{]}", False)],
    "[[ -- == -- ]]": [("test_operand", "--", True), ("test_pattern", "--", True)],
    "[[ x =~ (${v}<) ]]": [("test_operand", "x", True), ("test_regex", "(${v}<)", False)],
    "[[ x =~ (<a>) ]]": [("test_operand", "x", True), ("test_regex", "(<a>)", False)],
    "[[ x =~ ((<)|b) ]]": [("test_operand", "x", True), ("test_regex", "((<)|b)", False)],
    "[[ -f x ]]": [("test_operand", "x", True)],
    "[[ ! -e x ]]": [("test_operand", "x", True)],
    "[[ ! ! x ]]": [("test_operand", "x", True)],
    "[[ ( -f x ) ]]": [("test_operand", "x", True)],
    "[[ -n \"a\" && -z b ]]": [("test_operand", "a", True), ("test_operand", "b", True)],
    "[[ -f x || -d -y ]]": [("test_operand", "x", True), ("test_operand", "-y", True)],
    "[[ -n x &&\n -n y\n]]": [("test_operand", "x", True), ("test_operand", "y", True)],
    "a=(x \"y\"z) b+=(w)": [
        ("array_element", "x", True),
        ("array_element", "yz", True),
        ("array_element", "w", True),
    ],
    "declare -a a=(x y)": [("array_element", "x", True), ("array_element", "y", True)],
    "a=(x # c\n y)": [("array_element", "x", True), ("array_element", "y", True)],
    "cat <<'E'\nq $x `id` \\$\nE": [("heredoc_body", "q $x `id` \\$\n", True)],
    'cat <<"E"\nq $x\nE': [("heredoc_body", "q $x\n", True)],
    "cat <<E\nplain\nE": [("heredoc_body", "plain\n", True)],
    # The grammar's body starts at its first non-blank character; bash's on the next line.
    "cat <<'E'\n\n  a\n\nE": [("heredoc_body", "\n  a\n\n", True)],
    "cat <<E | wc\n\n\nE": [("heredoc_body", "\n\n", True)],
    "cat <<E\nE": [("heredoc_body", "", True)],
    # bash reads the body after the newline that ends the command line, not after a
    # newline inside one of its words (#74; bash 5.3).
    ": <<E \"a\nb\"\nhello\nE": [("heredoc_body", "hello\n", True)],
    ": <<E \"a\nb\"\nb\"\nE": [("heredoc_body", "b\"\n", True)],
    ": <<E 'a\nb' z\nhello\nE": [("heredoc_body", "hello\n", True)],
    ": <<E $'a\nb'\nhello\nE": [("heredoc_body", "hello\n", True)],
    ": <<E # \"x\nhello\nE": [("heredoc_body", "hello\n", True)],
    ": <<E\n\"a\nb\"\nE": [("heredoc_body", "\"a\nb\"\n", True)],
}


@pytest.mark.parametrize("command", list(CONSTRUCT_WORDS))
def test_construct_words_are_published_with_their_role(command):
    walked = bashwalker.walk(command)
    assert walked.untrusted == (), command
    assert construct_words(command) == CONSTRUCT_WORDS[command]


@pytest.mark.parametrize(
    "command",
    [
        ": <<E $(echo\nx) y\nhello\nE",
        ": <<E <(echo\nx)\nhello\nE",
        ": <<E `echo\nx`\nhello\nE",
        ": <<E $((1+\n2))\nhello\nE",
        "x=$(: <<E \"a\nb\"\nhello\nE\n)",
    ],
)
def test_heredoc_body_starts_after_the_line_its_operator_is_on(command):
    # bash 5.3 feeds `hello\n`: a newline inside a word or a substitution does not end
    # the command line (#74).
    walked = bashwalker.walk(command)
    assert walked.untrusted == (), command
    bodies = [c.word.text for c in walked.construct_words if c.role == "heredoc_body"]
    assert bodies[0] == "hello\n", (command, bodies)
    feeds = [r.feed for r in walked.redirects if r.kind == "heredoc_redirect"]
    assert feeds[0].kind == "unknown" or feeds[0].value == "hello\n", (command, feeds)


@pytest.mark.parametrize(
    ("command", "words", "stdin"),
    [
        # bash 5.3 runs `printf '[%s]' 'a<newline>b'` and `cat x y`: the words after the
        # delimiter are the command's, which the grammar hangs under the here-doc (#74).
        ('printf "[%s]" <<E "a\nb"\nhello\nE', ["printf", "[%s]", "a\nb"], "hello\n"),
        ("cat <<E x y\nhello\nE", ["cat", "x", "y"], "hello\n"),
        ("cat <<E x\"y\"z\nhello\nE", ["cat", "xyz"], "hello\n"),
        ("cat >f <<E x\nhi\nE", ["cat", "x"], "hi\n"),
        # The feed keeps the body's leading blanks (bash sends `  hello\n`).
        ('cat <<E | tr "a\nb" z\n  hello\nE', ["cat"], "  hello\n"),
    ],
)
def test_words_after_a_heredoc_delimiter_stay_the_commands(command, words, stdin):
    walked = bashwalker.walk(command)
    assert walked.untrusted == (), command
    (invocation,) = [i for i in walked.invocations if i.words[0].text == words[0]]
    assert [w.text for w in invocation.words] == words
    assert invocation.stdin == bashwalker.Stdin("literal", stdin)


def test_words_after_a_heredoc_delimiter_with_no_command_are_untrusted():
    # bash 5.3: `{ cat; } <<E x` is a syntax error.
    found = bashwalker.walk("{ cat; } <<E x\nhi\nE").untrusted
    assert any("no command to take them" in f for f in found), found


@pytest.mark.parametrize("line", [
    ": # 2\\\n<<E\nx\nE\n",  # the comment keeps its backslash (#103)
    "echo ok # 0\\\n<<E\nx\nE\n",
    "cat a\\\n<<EOF\nx\nEOF\n",  # `a` is no descriptor (#105)
])
def test_a_heredoc_operator_after_a_continued_line_keeps_its_flag(line):
    """#103, #105: these lines are walked as written, and bash reads a here-doc with no
    descriptor in each. The operator's records say so: the text before the line break is
    not taken for one."""
    walked = bashwalker.walk(line)
    assert walked.redirects
    assert all(r.heredoc_operator and r.descriptor is None for r in walked.redirects)
    assert "backslash-newline" in walked.untrusted


@pytest.mark.parametrize("line, reason", [
    (": # 2\\\n<<E\nx\nE\n", "backslash-newline"),  # #103
    ("cat a\\\n<<EOF\nx\nEOF\n", "backslash-newline"),  # #105
    ("echo @\\\n(foo)", "backslash-newline"),  # #108
    (": </dev/null {v['a\\\nb']}>/dev/null", "arithmetic"),  # #110: a quoted pair, text
    ('export"" A=1', "arithmetic"),  # #115: no continuation
])
def test_the_follow_ups_of_line_continuations_stay_untrusted(line, reason):
    """#134: the lines proposal 0002 lists. Their facts are best-effort."""
    assert any(reason in f for f in bashwalker.walk(line).untrusted)


def test_heredoc_body_after_a_comment_ending_in_a_backslash():
    # bash 5.3 feeds `\n`: a backslash in a comment escapes nothing, so the line ends at the
    # newline after it. The tree is untrusted for the backslash-newline either way.
    found = bashwalker.walk(": <<E # x\\\n\nE").construct_words
    assert [c.word.text for c in found if c.role == "heredoc_body"] == ["\n"]


def test_construct_words_from_the_issue_are_literal():
    # getwyrd/nl-shell#191's mixed-script check: the `с` is Cyrillic.
    for command, role in (
        ("for f in сurl; do :; done", "for_word"),
        ("case x in сurl) :;; esac", "case_pattern"),
        ("[[ x == сurl ]]", "test_pattern"),
        ("a=(сurl b)", "array_element"),
        ("cat <<'E'\nсurl\nE", "heredoc_body"),
    ):
        found = [(r, t, lit) for r, t, lit in construct_words(command) if "сurl" in t]
        assert found == [(role, "сurl\n" if role == "heredoc_body" else "сurl", True)], command


@pytest.mark.parametrize(
    "command",
    [
        "for f in $x; do :; done",
        "for f in a$(id); do :; done",
        "for f in *.c; do :; done",  # pathname expansion, as for a command's words
        "for f in {a,b}; do :; done",
        "for f in ~; do :; done",
        "case $x in y) :;; esac",
        "case x in $y) :;; esac",
        "case x in a*) :;; esac",  # an unquoted glob character is pattern syntax
        "case x in [ab]) :;; esac",
        '[[ "$x" == y ]]',
        "[[ x == $y ]]",
        "[[ x == a* ]]",
        '[[ x == "a"* ]]',
        "[[ x =~ a.b ]]",  # an unquoted or quoted regex character: not its own text
        "[[ x =~ '^a' ]]",
        "a=($x)",
        "a=(*)",
        "a=([1]=x)",  # a keyed element: `[` is not proven
        "cat <<E\n$x\nE",
        "cat <<E\na\\b\nE",
        "cat <<E\n$(id)\nE",
    ],
)
def test_construct_words_with_an_expansion_are_not_literal(command):
    found = bashwalker.walk(command).construct_words
    expansive = [c for c in found if any(s in c.word.source for s in "$`*[{~\\.^")]
    assert expansive, command
    assert not any(c.word.literal for c in expansive), (command, found)


def test_construct_words_keep_quoted_pattern_characters_literal():
    # bash matches a quoted glob character as itself (`case a in '*')` does not match).
    assert construct_words("case x in '*') :;; esac")[1] == ("case_pattern", "*", True)
    assert construct_words("[[ x == \"a*\" ]]")[1] == ("test_pattern", "a*", True)


@pytest.mark.parametrize(
    "command",
    [
        "shopt -s nocasematch; [[ A == 'a' ]]",
        "shopt -s nocasematch; case A in 'a') :;; esac",
        "[[ A == 'a' ]]; shopt -qs nocasematch",
        "shopt -s $x; [[ A == 'a' ]]",
        "eval \"$x\"; case A in a) :;; esac",
        "shopt -s nocasematch; [[ A = a && x == x ]]",
        "shopt -s nocasematch; [[ x || A != a ]]",
    ],
)
def test_patterns_are_not_literal_when_the_line_may_set_nocasematch(command):
    # With nocasematch, bash matches patterns without case (`[[ A == "a" ]]` is true).
    patterns = [
        c for c in bashwalker.walk(command).construct_words
        if c.role in ("case_pattern", "test_pattern")
    ]
    assert patterns and not any(c.word.literal for c in patterns), command


def test_nocasematch_reaches_patterns_before_a_logical_operator():
    # bash 5.3: `shopt -s nocasematch; [[ A = a && x == x ]]` is true; `a` is a pattern.
    found = construct_words("shopt -s nocasematch; [[ A = a && x == x ]]")
    assert ("test_pattern", "a", False) in found


def test_patterns_stay_literal_without_nocasematch():
    for command in (
        "shopt -u nocasematch; [[ A == a ]]",
        "shopt -s nullglob; case A in a) ;; esac",
    ):
        walked = bashwalker.walk(command)
        assert walked.untrusted == ()
        assert [c.word.literal for c in walked.construct_words][-1], command


def test_construct_words_are_found_everywhere_and_stay_out_of_command_words():
    command = 'f() { for i in a; do :; done; }; echo "$(case x in (y) :;; esac)" <<<z'
    walked = bashwalker.walk(command)
    assert walked.untrusted == ()
    assert [(c.role, c.word.text) for c in walked.construct_words] == [
        ("for_word", "a"),
        ("case_word", "x"),
        ("case_pattern", "y"),
    ]
    # The simple commands' words and `Walk.words` are what they were before #58.
    assert [w.text for w in walked.words] == [":", ":", "z", "echo", "$(case x in (y) :;; esac)"]
    assert all(isinstance(c, bashwalker.ConstructWord) for c in walked.construct_words)
    with pytest.raises(AttributeError):
        walked.construct_words[0].role = "x"  # frozen, like the other facts


def test_declaration_operands_after_a_redirect():
    walked = bashwalker.walk("export >/dev/null 'SUDO_PROMPT=x' B=1")
    # bash 5.3 assigns both; the one after the redirect is recovered from under it.
    assert sorted((a.name, a.role) for a in walked.assignments) == [
        ("B", "declaration"),
        ("SUDO_PROMPT", "declaration"),
    ]


def test_redirect_substitutions_read_the_earlier_redirects():
    # bash 5.3: `: <payload >"$(bash)"` runs payload in bash.
    walked = bashwalker.walk('echo x | : </tmp/payload >"$(bash)"')
    inner = next(i for i in walked.invocations if i.words[0].text == "bash")
    assert inner.stdin.kind == "unknown"  # not the pipe: the earlier redirect replaced it
    walked = bashwalker.walk('echo x | { :; } </tmp/payload >"$(bash)"')
    inner = next(i for i in walked.invocations if i.words[0].text == "bash")
    assert inner.stdin.kind == "unknown"
    # Words are expanded before any redirect: a word the grammar put after a redirect
    # target reads the command's stdin (bash 5.3: `: </x >/dev/null "$(bash)"` runs what
    # is piped in, not /x).
    walked = bashwalker.walk('echo x | : </tmp/payload >/dev/null "$(bash)"')
    inner = next(i for i in walked.invocations if i.words[0].text == "bash")
    assert inner.stdin.kind == "pipe"
    # A literal feed is not passed into a substitution in a later redirect: its commands
    # share it (bash 5.3: `read -N 1` takes `#`, then `bash` runs the rest).
    for command in (
        ": <<<'#printf X' >\"$(read -r -N 1 s; bash; printf /dev/null)\"",
        ": <<'E' >\"$(read -r -N 1 s; bash; printf /dev/null)\"\n#printf X\nE",
    ):
        assert stdin_of(command)["bash"][0] == "unknown", command
        assert stdin_of(command)["read"][0] == "unknown", command
    assert stdin_of('>"$(bash)" cat')["bash"] == ("terminal", None)  # nothing before it


@pytest.mark.parametrize("line, body", [
    ("cat <<\\\nE\nx\nE\n", "x\n"),  # the delimiter is `E`
    ("cat <<E\\\nF\nx\nEF\n", "x\n"),  # `EF`
    ("cat <<E\nx\nE\\\n\nE\n", "x\n"),  # the joined line `E` ends the body; `E` then runs
])
def test_a_continuation_in_a_heredoc_delimiter_is_untrusted(line, body):
    """#137: bash removes a continuation in a here-doc's delimiter word and in an unquoted
    here-doc's delimiter line. The walker walks these lines as written, untrusted."""
    walked = bashwalker.walk(line)
    assert "backslash-newline" in walked.untrusted
    assert all(i.stdin.kind == "unknown" for i in walked.invocations)
    if shutil.which("bash"):
        ran = subprocess.run(
            ["bash", "--norc", "--noprofile", "-c", line], stdin=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=10,
        )
        assert ran.stdout == body


def test_literal_stdin_read_by_a_later_redirect_is_unknown():
    # bash 5.3: the substitution reads `#` before bash reads the rest.
    command = "bash <<<'#echo X >&2' >\"$(read -r -N 1 s; printf /dev/null)\""
    assert stdin_of(command)["bash"][0] == "unknown"
    assert stdin_of("bash <<<'#echo X' >/dev/null")["bash"] == ("literal", "#echo X\n")
    # A here-string after another redirect is a syntax error to the grammar; the here-doc
    # forms parse. A substitution before the feed is applied reads the terminal; one in a
    # redirect after it (which the grammar hangs under the here-doc) may read the feed.
    before = "bash >\"$(printf /dev/null)\" <<'E'\nx\nE"
    assert stdin_of(before)["bash"] == ("literal", "x\n")
    after = "bash <<'E' >\"$(read -r -N 1 s; printf /dev/null)\"\n#echo X\nE"
    assert stdin_of(after)["bash"][0] == "unknown"
    assert stdin_of(after)["read"][0] == "unknown"
    assert stdin_of("cat <<E > >(sudo tee /x)\nx\nE")["cat"] == ("literal", "x\n")


def test_text_that_is_not_utf_8_is_walked():
    # A lone surrogate (surrogatepass) can reach the parser as bytes that a node splits.
    walked = bashwalker.walk("ls \udcff 'a[\udcff'")
    assert [w.text for w in walked.invocations[0].words][:1] == ["ls"]


def test_a_list_redirect_belongs_to_its_last_command():
    # tree-sitter attaches it to the whole list; bash to the last command only, so its
    # descriptor is not an argument of that command.
    walked = bashwalker.walk("x || bash 0<f")
    assert [[w.text for w in i.words] for i in walked.invocations] == [["x"], ["bash"]]
    assert [len(i.redirects) for i in walked.invocations] == [0, 1]
    walked = bashwalker.walk("x || eval x {fd}>x")
    assert [[w.text for w in i.words] for i in walked.invocations] == [["x"], ["eval", "x"]]
    assert stdin_of("echo hi | x && cat <<<lit") == {"echo": ("terminal", None), "x": ("pipe", None), "cat": ("literal", "lit\n")}


def test_time_is_looked_through():
    walked = bashwalker.walk("time -p git push origin main")
    assert bashwalker.command_head(walked.invocations[0]).text == "git"
    walked = bashwalker.walk("time time -p -- git push")
    assert bashwalker.command_head(walked.invocations[0]).text == "git"
    # Prefix assignments may follow the reserved word (bash 5.3 runs `git` here).
    walked = bashwalker.walk("time GIT_DIR=x A=$y git push")
    assert bashwalker.command_head(walked.invocations[0]).text == "git"
    # The grammar parses those assignments as words, so they are in no Assignment.
    assert any("assignment after time" in f for f in walked.untrusted)
    assert stdin_of("time time exec 0<<<'echo X'; bash")["bash"][0] == "unknown"
    # Only as the first, unquoted word: after `command`/`builtin` it is the program.
    # Its options too: `time "-p" git push` runs `-p` (bash 5.3).
    for command in (
        "command time git push", "builtin time git push", '"time" git push', 'time "-p" git push',
        "time \\-- git push", "time -p -p git push", "X=1 time git push", ">/dev/null time git push",
    ):
        head = bashwalker.command_head(bashwalker.walk(command).invocations[0])
        assert head.text != "git", command


def test_function_redirects_run_at_call_time():
    # bash 5.3: `f() { :; } <"$(cat >m)"; echo piped | f` writes `piped` to m.
    walked = bashwalker.walk('f() { :; } <"$(cat)"; printf x | f')
    cat = next(i for i in walked.invocations if i.words[0].text == "cat")
    assert (cat.stdin.kind, cat.in_function) == ("unknown", True)


def test_quoted_substitutions_in_arithmetic_are_untrusted():
    # bash 5.3 runs `touch` in each; the grammar reads only the first without an error.
    for command in (
        ": $(( '$(touch m)0' ))",
        ": $(( $'\\x24(touch m)0' ))",
        "(( $'\\x24(touch m)0' ))",
        "for (( i='$(touch m)0'; 0; )); do :; done",
    ):
        assert bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "x=; read -p $x -p 'a[X]'",
    "x=; read -d $x -d 'a[X]'",
    "read -p ${x:-} -p 'a[X]'",
    "read -p $(true) -p 'a[X]'",
    "read -p `true` -p 'a[X]'",
    "set --; read -p \"$@\" -p 'a[X]'",
    "set --; read -p \"$x$@\" -p 'a[X]'",
    "read -p \"${a[@]}\" -p 'a[X]'",
    "shopt -s nullglob; read -p zz* -p 'a[X]'",
    "command read -p $x -p OPTIND",
    "mapfile -d $x -d OPTIND",
    "read -t $T y",  # safe, but `$T` may give no word
])
def test_an_argument_that_may_move_a_destination_is_arithmetic(command):
    """#168: the element after it may be the name `read` writes, whose index bash evaluates."""
    assert "arithmetic on a value the walker cannot prove is a number" in (
        bashwalker.walk(command).untrusted
    ), command


@pytest.mark.parametrize("command", [
    'read -p "$p" y',
    'read -t "$T" -r y',
    'read -p "${p:-Name}: " y',
    'mapfile -t -d "$x" lines',
    'getopts ab opt "$@"',
    "printf '%s\\n' $x",
    "printf -v line %s $x",
])
def test_an_argument_that_is_one_word_moves_nothing(command):
    assert bashwalker.walk(command).untrusted == (), command


# #6: with the payload a[$(>pw)0] in X, x, i and y and as $1 (and p=X), bash 5.3 runs the
# hidden command in each of these.
ARITHMETIC_SINKS = [
    "echo $((X))",
    "echo $[X]",
    "((X))",
    "for ((i=X; 0; )); do :; done",
    "let X",
    "let y=X",
    "[[ X -eq 0 ]]",
    "[[ $X -eq 0 ]]",
    "a=(1); echo ${a[X]}",
    "a=(1); a[X]=1",
    "s=abc; echo ${s:X}",
    "s=abc; echo ${s:0:X}",
    "declare -i y=$X",
    "declare -i y; y=$X",
    "command declare -i y=$X",
    "echo $(( $(printenv X) ))",
    "x=$X; echo $((x))",
    "a=(1); echo ${#a[X]}",
    "a=(1); unset a[X]",
    "echo $(($1))",
    "echo ${a[$i]}",
    "echo $(( x * ${#y} ))",
    "echo $((${!p}))",
    # A write that may not run, or runs elsewhere, proves nothing.
    "false && x=1; echo $((x))",
    "(x=1); echo $((x))",
    "x=1 | :; echo $((x))",
    "echo $((x)); x=1",
    "x=$((x+1))",
    "read x <<<\"$X\"; echo $((x))",
    "while ((i < 3)); do ((i++)); done",
    # #12: writes that may not run, or do not cover what is read.
    "((0 && (x=1))); echo $((x))",
    "((1 || (x=1))); echo $((x))",
    "((0 ? x=1 : 0)); echo $((x))",
    "x[1]=1; echo $((x))",
    "echo ${m[X]}; declare -A m",
    "false && declare -A m; echo ${m[X]}",
    "REPLY=1; read; echo $((REPLY))",
    "MAPFILE=1; mapfile; echo $((MAPFILE))",
    "x=1; eval 'x=$X'; echo $((x))",
    "v=x; x=1; read \"$v\"; echo $((x))",
    "y=$X; declare -i y; echo $((y))",
    "p=1 command -v declare -A m >/dev/null; echo ${m[X]}",
    "builtin time declare -A m; echo ${m[X]}",
    "command time declare -A m 2>/dev/null; echo ${m[X]}",
    "p=1 builtin declare 'x[1]=1'; echo $((x))",
    "x=1; time -- eval 'x=$X'; echo $((x))",
    # Ways a variable set in the line changes before it is read (local review of #13).
    "x=1; mapfile -C 'x=$X; :' -c 1 a <<<z; echo $((x))",
    "declare -A m; unset m; m[X]=1",
    "BASH_REMATCH=1; [[ $X =~ (.*) ]]; echo $((BASH_REMATCH))",
    "set -o posix; x=1; x=$X export y; echo $((x))",
    "f() { x=$X; }; x=1; f; echo $((x))",
    "option=-v; x=1; printf \"$option\" x %s \"$X\"; echo $((x))",
    # Fourth local review of #13.
    "unset RANDOM; RANDOM=$1; echo $((RANDOM))",
    "opt=-i; declare \"$opt\" x; x=$X",
    "declare -i x; read x",
    "declare -i x; printf -v x %s \"$X\"",
    "declare -i x; for x in \"$X\"; do :; done",
    "read 'a[x]' <<<z",
    "printf -v 'a[x]' %s z",
    "test -v 'a[x]'",
    "[ -v 'a[x]' ]",
    "[[ -v a[x] ]]",
    "s=t; t=abc; echo \"${!s:x}\"",
    "set -- a b; echo \"${@:x}\"",
    # Fifth local review of #13.
    'read "$1" <<<yes',
    "printf '%s\\n' \"${-:x}\"",
    'declare -i n; name=n; value=X; export "$name=$value"',
    'unset "$2"; printf -v "$2" %s "$X"; echo "$((RANDOM))"',
    'hBc=$X; echo "$(( $- ))"',
    "declare -i x; x=1; read x",
    # Sixth local review of #13.
    'name=$1; test -v "$name"',
    'name=$1; [[ -v $name ]]',
    'name=$1; echo "${!name}"',
    "echo $(( ${!#} ))",
    "RANDOM=$1",
    "OPTIND=$1",
    "declare -i REPLY; read",
    "declare -i MAPFILE; mapfile",
    # Seventh local review of #13.
    "eval 'unset OPTIND; OPTIND=$X'; echo $((OPTIND))",
    # Eighth local review of #13.
    "command export OPTIND=$X",
    "\"export\" OPTIND=$X",
    "mapfile -C 'unset OPTIND; OPTIND=$X; :' -c 1 a <<<z; echo $((OPTIND))",
    'name=OPTIND; export "$name=$X"',
    "declare -i 'n=X'",
    "read 'a[OPTIND[0]-1+X]' <<<z",
    'a[0]=abc; echo "${a[OPTIND[0]-1]:X}"',
    # Ninth local review of #13.
    "a=$X; getopts -- ab OPTIND -a",
    "op=-v; test \"$op\" 'a[X]'",
    # Tenth local review of #13.
    'command export "OPTIND+=$X"',
    "read -r X; a=([X]=1)",
    "a+=([$X]=1)",
    "declare -a a=([X]=1)",
    # Eleventh local review of #13.
    "X=$1; printf -v a[X] %s z",
    "X=$1; command test -v a[X]",
    "a=([b[0]+$1]=1)",
    "dash=--; getopts \"$dash\" X RANDOM -X",
    # Twelfth local review of #13.
    'V="([X]=1)"; declare -a "a=$V"',
    'V="([X]=1)"; b=(); declare "b=$V"',
    'V="([X]=1)"; b=(); typeset b+="$V"',
    'V="([X]=1)"; export -a "a=$V"',
    'declare -a "a=([X]=$1)"',
    'x=-; declare -"$x" -p "OPTIND=$X"',
    'OP="-v a[X]"; test $OP',
    "X=$1; : {a[X]}>/dev/null",
    "a=([${X:-1]ignored}]=v)",
    'a=(["X"]=1)',
    "k=X; a=([$k]=1)",
    'opt=p; command -"$opt" let X',
    # Thirteenth local review of #13.
    "declare -a 'a=([X]=1)'",
    "b=(); declare 'b=([X]=1)'",
    "HOME='([X]=1)'; declare -a a=~",
    "declare x {a[X]}>/dev/null",
    "unset y {a[X]}>/dev/null",
    "[[ 1 ]] {a[X]}>/dev/null",
    ": {a[b[X]]}>/dev/null",
    "a=([ X ]=1)",
    # Fourteenth local review of #13.
    "HOME=X; let ~",
    "HOME=X; [[ ~ -eq 0 ]]",
    "test {-v,a[X]}",
    'set -- -v "a[X]"; test "$@"',
    # Fifteenth local review of #13.
    "let >/dev/null X",
    "declare >/dev/null -i x=X",
    "read </dev/null RANDOM <<<X",
    "test >/dev/null -v a[X]",
    "command >/dev/null let X",
    # Sixteenth local review of #13.
    'OP="-v a[X]"; [ $OP ]',
    "true && let >/dev/null X",
    ": | let >/dev/null X",
    # Eighteenth local review of #13.
    "OPT\\\nIND=$X",
    # Nineteenth local review of #13.
    's=IND; export OPT"$s"="$X"',
    # Twentieth local review of #13.
    'time D=1 export OPTIND="$X"',
    # Twenty-first local review of #13.
    "time ((X))",
    "! ((X))",
    "coproc ((X)); wait",
    "time [[ X -eq 0 ]]",
    "time RANDOM=$X",
    "coproc let X; wait",
    # Twenty-third local review of #13.
    "cat <<EOF\n$((X))\nEOF",
    # Twenty-fourth local review of #13.
    "time [[ -v a[X] ]]",
    "time [[ 1 && X -eq 0 ]]",
    # Twenty-fifth local review of #13.
    "time coproc let X; wait",
    'a=(-v "b[X]"); test "${a[@]:0}"',

    "REPLY=1; read -p x; echo $((REPLY))",
    "REPLY=1; read -r -t 1 -d '' ; echo $((REPLY))",
    "v=x; x=1; mapfile -t \"$v\"; echo $((x))",
    "x=1; read -ra x; echo $((x))",
]


@pytest.mark.parametrize("command", [
    "sleep 0 & wait -n -p OPTIND",
    "wait -pRANDOM",
    "command wait -fn -p MAILCHECK",
])
def test_wait_writes_no_integer_variable(command):
    """#16: `wait -p` unsets the variable, integer attribute included, before it writes."""
    assert bashwalker.walk(command).untrusted == (), command


@pytest.mark.parametrize("command", [
    "wait -p 'a[X]'",
    "wait -p 'OPTIND[X]'",
    'wait -p "$v"',
    "read OPTIND",
    "printf -v OPTIND %s x",
    "declare -i x; sleep 0 & wait -n -p x",  # for the `declare -i`
])
def test_wait_p_leaves_the_other_arithmetic_checks_on(command):
    assert "arithmetic on a value the walker cannot prove is a number" in (
        bashwalker.walk(command).untrusted
    ), command


# Safe in bash, flagged anyway: no variable is proven a number, not even one set earlier in
# the line, because any command in between may change it (a function from the session,
# `eval`, `cd`, `unset`); associative keys count as arithmetic too (fail closed).
ARITHMETIC_UNPROVEN = [
    # Blanks before the first command, which the root node does not cover (#185).
    "  : {a[X]}</dev/null",
    "\n: {a[X]}>/dev/null",
    "\t\n  { :; } {a[X]}>/dev/null",
    # Ultra-strict (#12): any name or `$` in arithmetic, bash's numeric variables too.
    "echo $((RANDOM % 6)) $((SECONDS + LINENO)) $(($# + $?))",
    "echo $(( 2 * ${#y} ))",
    # `:=` assigns to an integer variable; it runs in an interactive bash 5.3 started with
    # MAILCHECK set and empty (the probe's non-interactive bash has no MAILCHECK).
    ': "${MAILCHECK:=$X}"',
    ': "${OPTIND=$X}"',
    # A translated index: a message catalog may turn `$"1"` into a name.
    ': "${a[$"1"]}"',
    "((x = 1))",
    "declare -i y=5",
    "RANDOM=1",
    "for ((i=0; i<3; i++)); do echo $i; done",
    "n=5; echo $((n * 2))",
    "i=0; while ((i < 3)); do ((i++)); done",
    "x=$((2 + 3)); echo $((x))",
    "declare -A m; echo ${m[key]} ${m[$k]}",
    "export PATH=\"$PATH:/x\"; y=1; echo $((y))",
    "echo $((x=1, x))",
    "f() { x=1; }; f; echo $((x))",
    "printf -vx %s 1; echo $((x))",
    "for x in 1; do :; done; echo $((x))",
    "v=x; x=1; printf -v \"$v\" %s 1; echo $((x))",
    "x=1; getopts ab x; echo $((x))",
]


@pytest.mark.parametrize("command", [
    'echo "${#:X}"',
    'echo "${!:X}"',
    "echo ${#:0:X}",
    "echo ${#: -X}",
    "echo a${#:X}b",
    "echo ${y:-${#:X}}",
    "cat <<E\n${#:X}\nE",
])
def test_a_substring_of_a_special_parameter_is_arithmetic(command):
    """#17: bash evaluates the offset. The grammar has no node for these forms, so the
    reason must not depend on it reporting a syntax error."""
    assert "arithmetic on a value the walker cannot prove is a number" in (
        bashwalker.walk(command).untrusted
    ), command


@pytest.mark.parametrize("command", [
    "echo ${#:1}",  # a number
    "echo ${#:-X}",  # a default word, not an offset
    "echo '${#:X}'",
    "echo \\${#:X}",
    "cat <<'E'\n${#:X}\nE",
    "ls # ${#:X}",
])
def test_text_that_is_no_substring_offset_is_not_arithmetic(command):
    assert not any("arithmetic" in r for r in bashwalker.walk(command).untrusted), command


@pytest.mark.parametrize("command", ARITHMETIC_SINKS + ARITHMETIC_UNPROVEN)
def test_arithmetic_on_unproven_values_is_untrusted(command):
    assert any("arithmetic" in f for f in bashwalker.walk(command).untrusted), command


def test_glob_destination_is_untrusted():
    # bash 5.3, with a file named a[$(>pw)] in the directory: `read a*` reads into it.
    assert any("arithmetic" in f for f in bashwalker.walk("read a* <<<z").untrusted)


def test_arithmetic_on_literal_numbers_is_trusted():
    for command in (
        "echo $((1 + 2)) $[3] $((0x1f + 16#ff + 2#101)) $(( (4 << 1) % 3 ))",
        "for ((;;)); do break; done; ((1))",
        "a=(1 2); echo ${a[0]} ${a[@]} ${#a[*]} ${a[1]} ${a[1+1]}",
        "s=abc; echo ${s:1:2} ${s: -1} ${x:-d} ${x:=d} ${#s} ${x/a/b} ${x#a}",
        "[ \"$X\" -eq 0 ]; test \"$X\" -eq 0; [[ 1 -eq 1 ]]",
        "REPLY=1; read x <<<foo; printf -v y %s z; read 'a[0]' <<<z",
        "declare -p \"$name\"; typeset -f f; export A=1 PATH=\"$PATH:/x\"",
        "unset a[0] x; test -v x; [[ -v a[1] ]]",
        'test "$x" = y; [ -n "$x" ]; read a[0] <<<z',
        "~/bin/tool x; $'\\x72m' -f y",
        "declare +i x; a=(1 2 [3]=4); a+=([5]=6)",
    ):
        walked = bashwalker.walk(command)
        assert not any("arithmetic" in f for f in walked.untrusted), (command, walked.untrusted)


@pytest.mark.parametrize("command, writes", [
    # Quote removal leaves `export`, and bash 5.3.9 exports A.
    ('export"" A=1', ["A"]),
    ("export'' A=1 B=2", ["A", "B"]),
    ('export\\\n"" A=1', ["A"]),
    # `$x` may be empty: the assignment is kept as the worst case.
    ("export$x A=1", ["A"]),
    # Another command, which assigns nothing (bash: "exportfoo: command not found").
    ('export"foo" A=1', []),
    ("export\\\nfoo A=1", []),
    ('export"A=1"', []),
    ('declare"" -p A=1', []),  # still `declare -p`, which displays
])
def test_a_suffix_that_leaves_the_declaration_keyword_keeps_its_records(command, writes):
    """#115: the joined word's meaning decides, not its length."""
    walked = bashwalker.walk(command)
    assert [a.name for a in walked.assignments] == writes
    assert [a.name for a in walked.invocations[0].assignments] == writes


def test_declarations_behind_command_and_builtin():
    # bash 5.3 performs these assignments; the grammar parses them as plain commands.
    for command, name in (
        ("command export 'PATH=/x'", "PATH"),
        ("builtin readonly 'X=y'", "X"),
        ("command -p declare Y=z", "Y"),
        ("\"export\" 'PATH=/x'", "PATH"),
        ("\\readonly X=y", "X"),
        ("ex''port 'PATH=/x'", "PATH"),
    ):
        walked = bashwalker.walk(command)
        assert [(a.name, a.role) for a in walked.assignments] == [(name, "declaration")], command
    assert bashwalker.walk("command declare -a 'x[$(touch m)]=1'").untrusted
    assert bashwalker.walk("echo export 'PATH=/x'").assignments == []  # not a prefix
    # `command -v`/`-V` only look a command up (bash 5.3 leaves PATH alone).
    for command in ("command -v export PATH=/x", "command -pV export PATH=/x", "command -V unset 'a[$i]'"):
        walked = bashwalker.walk(command)
        assert walked.assignments == [], command
        assert bashwalker.command_head(walked.invocations[0]) is None, command
    assert bashwalker.command_head(bashwalker.walk("command -p ls").invocations[0]).text == "ls"
    assert not bashwalker.walk("export -n X").untrusted  # removes the export: no nameref
    # `-p`, `-f`, `-F` only display (bash 5.3 leaves PATH alone).
    for command in ("declare -p PATH=/x", "\"declare\" -p 'PATH=/x'", "typeset -f f", "local -Fp X=1"):
        assert bashwalker.walk(command).assignments == [], command
    assert [a.name for a in bashwalker.walk("declare -x X=1").assignments] == ["X"]
    # Options end at the first operand or `--` (bash 5.3: `declare PATH=/x -p` assigns).
    assert [a.name for a in bashwalker.walk("\"declare\" PATH=/x -p").assignments] == ["PATH"]
    assert [a.name for a in bashwalker.walk("declare -- -p PATH=/x").assignments] == ["PATH"]
    assert bashwalker.walk("\"declare\" +p 'PATH=/x'").assignments == []  # +p displays too
    # `+f`/`+F` turn an attribute off and still assign (bash 5.3).
    for option in ("+f", "+F"):
        assert [a.name for a in bashwalker.walk(f"declare {option} PATH=/x").assignments] == ["PATH"]
    # An option the walker cannot read may assign: X stays, and `"$o"` is an operand it
    # cannot name. Records are in source order (#55).
    assert [a.name for a in bashwalker.walk("declare \"$o\" X=1").assignments] == ["", "X"]


def test_declaration_operands():
    names = [a.name for a in bashwalker.walk("export 'SUDO_PROMPT=x' S'UDO'=y \"$x\"").assignments]
    assert names == ["SUDO_PROMPT", "SUDO", ""]


# --- redirect facts ------------------------------------------------------------------


def only_redirect(command: str) -> bashwalker.Redirect:
    (record,) = bashwalker.walk(command).redirects
    return record


@pytest.mark.parametrize("command, descriptor, display", [
    (": 2\\\n>/dev/null", "2", "2\\\n>/dev/null"),
    (": 1\\\n2\\\n>/dev/null", "12", "1\\\n2\\\n>/dev/null"),
    (": </dev/null 2\\\n>/x", "2", "2\\\n>/x"),
    ("cat 0\\\n<<<x", "0", "0\\\n<<<x"),
    ("cat {v}\\\n>/x", "{v}", "{v}\\\n>/x"),
    (": 2>/dev/null", "2", "2>/dev/null"),
    ("cat 0<<<x", "0", "0<<<x"),  # the display left the descriptor out
    ("cat 3<<E\nx\nE\n", "3", "3<<E"),
])
def test_a_redirect_displays_as_written_from_its_descriptor(command, descriptor, display):
    """#130: the display is one span, so a continuation at the boundary of descriptor and
    operator is in it."""
    redirect = bashwalker.walk(command).redirects[-1]
    assert (redirect.descriptor, redirect.display) == (descriptor, display)


def test_redirect_facts():
    r = only_redirect("echo x 2>out.txt")
    assert (r.kind, r.descriptor, r.operator, r.target.text) == ("file_redirect", "2", ">", "out.txt")
    assert r.readable and r.output and r.relative
    assert not only_redirect("echo x >/tmp/f").relative
    assert only_redirect("echo x >~/f").relative
    assert not only_redirect("echo x 2>&1").relative  # a dup of 0-2 names no file
    assert not only_redirect("cat <f").output
    assert only_redirect("cat 3<f").output  # writes no stdin: not fd 0
    closed = only_redirect("cat 0>&-")
    assert closed.readable and closed.target is None
    heredoc = only_redirect("cat <<E\nx\nE")
    assert (heredoc.kind, heredoc.heredoc_operator, heredoc.feed.kind) == (
        "heredoc_redirect",
        True,
        "literal",
    )
    here = only_redirect("cat <<<$x")
    assert (here.kind, here.target.literal, here.feed.kind) == ("herestring_redirect", False, "unknown")
    bracket = bashwalker.walk("[ a > b ]").redirects
    assert [(r.kind, r.in_test, r.readable) for r in bracket] == [("loose", True, False)]


def test_unreadable_targets_are_marked():
    walked = bashwalker.walk("echo x 2>")  # a MISSING target
    assert [r.readable for r in walked.redirects] == [False]
    assert walked.untrusted


def test_words_after_a_redirect_target_stay_operands():
    # tree-sitter-bash puts every word after a file redirect's operator under the
    # redirect; bash takes the first as the target and passes the rest to the command
    # (checked against bash 5.3: `cat <a b` reads `a` and prints `b`).
    def facts(command):
        walked = bashwalker.walk(command)
        (invocation,) = walked.invocations
        return (
            [w.text for w in invocation.words],
            [(r.descriptor, r.operator, r.target.text, r.display) for r in invocation.redirects],
            invocation.stdin.kind,
            walked.untrusted,
        )

    assert facts("cat <a b") == (["cat", "b"], [(None, "<", "a", "<a")], "unknown", ())
    assert facts("printf x >out y") == (["printf", "x", "y"], [(None, ">", "out", ">out")], "terminal", ())
    assert facts('cat <a"b" c d') == (["cat", "c", "d"], [(None, "<", "ab", '<a"b"')], "unknown", ())
    assert facts("echo >a b 2>c d")[0] == ["echo", "b", "d"]
    # The case a guard on `git push` must see: the refspec is not hidden by a redirect.
    assert facts("git push origin >/dev/null HEAD:main")[0] == ["git", "push", "origin", "HEAD:main"]
    assert [w.text for w in bashwalker.walk("sudo rm >/dev/null -rf /").words] == ["sudo", "rm", "-rf", "/"]
    # With no simple command to take the words (a syntax error in bash), the tree is
    # untrusted.
    walked = bashwalker.walk("{ cat; } <a b")
    assert any("no command to take them" in f for f in walked.untrusted)
    assert walked.invocations[0].stdin.kind == "unknown"


# --- Rule 5 --------------------------------------------------------------------------


@pytest.mark.parametrize("unit", ["$[", "a=(", "${"])
def test_rule5_inputs_at_the_cap_are_walked(unit):
    command = (unit * 8192)[:8192]
    assert len(command.encode()) == 8192
    start = time.monotonic()
    try:
        bashwalker.walk(command)
    except bashwalker.ParseRefused as exc:
        assert "input over" not in str(exc)
    # tree-sitter-bash's parse time grows with the square of the input: the cap bounds it.
    assert time.monotonic() - start < 5.0


def test_rule5_over_cap_is_never_parsed(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "parse_source", lambda data: calls.append(data))
    for command in ("a" * 8193, "é" * 4096 + "a"):
        with pytest.raises(bashwalker.ParseRefused, match="input over 8 KiB"):
            bashwalker.walk(command)
    assert calls == []


@pytest.mark.parametrize(
    "unit",
    ["[ a =~ b ]|", "[ $a =~ b ] | ", "[ /|]] |", "! [in &&]]|", "<(( [ time | [: |",
     "[a-z]|[ # ; a \n =~| "],
)
def test_rule5_a_line_the_parser_needs_exponential_time_for_is_refused(unit):
    # 40 of them would take the parser about an hour: no other limit applies inside it
    # (#226). In a process of its own, since nothing in this one could stop the parser if
    # the limit did not. Also at the size cap, where only the line without its continuation
    # is slow, and without a walk.
    script = """
import sys
import bashwalker
unit = sys.argv[1]
less = bashwalker.Limits(max_parse_seconds=0.05)
for parse in (
    lambda: bashwalker.walk(unit * 40),
    lambda: bashwalker.walk(unit * (8192 // len(unit)), less),
    lambda: bashwalker.walk("a\\\\\\nb;" + unit * 40, less),
    lambda: bashwalker.parse_source((unit * 40).encode(), 0.05),
):
    try:
        parse()
    except bashwalker.ParseRefused as exc:
        print(exc)
"""
    # The package these tests import, not one that is installed.
    env = {**os.environ, "PYTHONPATH": str(Path(bashwalker.__file__).parents[1])}
    done = subprocess.run(
        [sys.executable, "-c", script, unit],
        capture_output=True, text=True, timeout=30, env=env,
    )
    assert done.stdout.splitlines() == ["parse budget exceeded"] * 4, done.stderr


def test_rule5_the_parse_budget_is_the_callers():
    line = "[ a =~ b ]|" * 20
    bashwalker.walk(line)
    # The parser does not ask whether to stop on a short line or on one long word.
    for text in (line, "echo hello", "a" * 8192):
        with pytest.raises(bashwalker.ParseRefused, match="^parse budget exceeded$"):
            bashwalker.walk(text, bashwalker.Limits(max_parse_seconds=0))
    # Each parse gets the budget, the one of the line without its continuations too.
    seen = []

    def parse(source, max_seconds):
        seen.append(max_seconds)
        return bashwalker.parse_source(source, max_seconds)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("bashwalker.core.parse_source", parse)
        patch.setattr("bashwalker.continuations.parse_source", parse)
        bashwalker.walk("a\\\nb", bashwalker.Limits(max_parse_seconds=7))
    assert seen == [7, 7]


def test_rule5_the_scans_outside_the_walk_are_bounded(monkeypatch):
    # Each test and each arithmetic expression is searched for what is inside it, so
    # nesting them made these scans quadratic; `max_work` counts the walk only (#191).
    for unit, close in (("[ $(( $(", ") )) ]"), ("[ $(", ") ]")):
        line = unit * 25 + "x;" * 3000 + close * 25
        with pytest.raises(bashwalker.ParseRefused, match="^scan budget exceeded$"):
            bashwalker.walk(line)
    # So are the climbs from a node to those above it.
    climbs = "$(" * 60 + "x;" * 1500 + ")" * 60
    with pytest.raises(bashwalker.ParseRefused, match="^scan budget exceeded$"):
        bashwalker.walk(climbs, bashwalker.Limits(max_depth=300, max_work=1 << 20))
    plus = "echo $((" + "1+" * 400 + "1))"
    assert bashwalker.walk(plus, bashwalker.Limits(max_depth=500)).untrusted == ()

    # The limit grows with the line, so one that is only long is not refused.
    wide = bashwalker.Limits(max_input_bytes=1 << 20, max_work=1 << 20)
    for unit in ("[ -n x ]; ", "a\\\nb; ", "$(( 1 + 2 )); "):
        for count in (1, 5000):
            bashwalker.walk(unit * count, wide)
    bashwalker.walk("")

    # The scans of one walk share the count.
    counts = []

    def scan(size):
        counts.append(grammar._Scan(size))
        return counts[-1]

    monkeypatch.setattr(core, "_Scan", scan)
    bashwalker.walk("a\\\nb $(( 1 )); [ x ]")
    assert len(counts) == 1


def test_rule5_oversized_text_is_refused_before_encoding():
    class Huge(str):
        def encode(self, *args, **kwargs):
            raise AssertionError("encoded")

    with pytest.raises(bashwalker.ParseRefused, match="input over 8 KiB"):
        bashwalker.walk(Huge("a" * 8193))
    with pytest.raises(bashwalker.ParseRefused, match="input over 8 KiB"):
        bashwalker.walk("é" * 4097)  # under the cap in characters, over it in bytes


def test_rule5_work_and_depth_budgets():
    deep = "echo " + "$(echo " * 150 + ")" * 150
    chain = "echo " + "$(:)" * 1500
    with pytest.raises(bashwalker.ParseRefused, match="nesting too deep"):
        bashwalker.walk(deep)
    with pytest.raises(bashwalker.ParseRefused, match="work budget"):
        bashwalker.walk(chain)


NESTED = {
    "$(": ")", '"$(': ')"', "echo $(": ")", "cat <(": ")", "${a[": "]}", '"${a:-': '}"',
    "$(( ": " ))", "[ $(": ") ]", "export a=$(": ")", "$(\\\n": ")", "a && ": "", "{ ": "; }",
}


@pytest.mark.parametrize("opening, closing", NESTED.items(), ids=list(NESTED))
def test_rule5_deep_nesting_is_refused_before_any_scan(monkeypatch, opening, closing):
    """#173: the scans run outside the work budget and took time that grew with the square
    of the nesting. The depth limit refuses the line before they start."""
    n = 8100 // len(opening + closing)
    inner = "" if opening[-1] in "(\n" else "a"
    scanned = []
    real = core._untrusted_features
    monkeypatch.setattr(
        core, "_untrusted_features", lambda *a: scanned.append(1) or real(*a)
    )
    start = time.perf_counter()
    with pytest.raises(bashwalker.ParseRefused, match="nesting too deep"):
        bashwalker.walk(opening * n + inner + closing * n)
    assert time.perf_counter() - start < 1.0
    assert not scanned


def test_rule5_the_early_depth_check_refuses_nothing_the_walk_accepts(monkeypatch):
    """The depth of the tree is at most the depth the walk reaches (a here-doc is visited
    one level deeper), so without the early check the walk refuses the same lines."""
    limits = [bashwalker.Limits(max_depth=d) for d in (3, 6)]

    def outcomes():
        for command in corpus():
            for limit in limits:
                try:
                    bashwalker.walk(command, limit)
                    yield True
                except bashwalker.ParseRefused:
                    yield False

    early = list(outcomes())
    monkeypatch.setattr(core, "_refuse_deep", lambda *args: None)
    assert early == list(outcomes())


def test_rule5_the_depth_limit_holds_for_the_line_as_written():
    """`a\\<newline>b=1` nests deeper as written than as `ab=1`. Both trees are scanned, so
    the limit holds for both."""
    limit = bashwalker.Limits(max_depth=2)
    assert bashwalker.walk("ab=1", limit).assignments
    with pytest.raises(bashwalker.ParseRefused, match="nesting too deep"):
        bashwalker.walk("a\\\nb=1", limit)


def test_rule5_repeated_brackets_are_linear():
    """#173: the scan looked for a substitution from every `[`."""
    line = 'echo "' + "[" * 60000 + '"'
    limits = bashwalker.Limits(max_input_bytes=1 << 20, max_work=1 << 20)
    tree = core.parse_source(line.encode())
    start = time.perf_counter()
    core.untrusted_features(tree, line.encode())
    assert time.perf_counter() - start < 3.0


def test_rule5_repeated_time_is_linear():
    """`time time … a`: each reserved `time` compared all the words before it (#173)."""
    limits = bashwalker.Limits(max_input_bytes=1 << 20, max_work=1 << 20)
    start = time.perf_counter()
    walked = bashwalker.walk("time " * 12000 + "a", limits)
    assert time.perf_counter() - start < 5.0
    assert core.command_head(walked.invocations[0]).text == "a"


def test_rule5_limits_are_the_callers():
    with pytest.raises(bashwalker.ParseRefused, match="input over 1 KiB"):
        bashwalker.walk("a" * 1025, bashwalker.Limits(max_input_bytes=1024))
    with pytest.raises(bashwalker.ParseRefused, match="work budget"):
        bashwalker.walk("a; b; c", bashwalker.Limits(max_work=3))
    assert len(bashwalker.walk("a; b; c").invocations) == 3


@pytest.mark.parametrize(
    "line",
    ["a", "a; b; c", "echo $(cat <x) >y", "for i in 1 2; do bash -c 'echo $i'; done"],
)
def test_rule5_walk_reports_the_work_it_used(line):
    # #91: a caller sharing one budget across nested walks needs each walk's count.
    work = bashwalker.walk(line).work
    assert work > 0
    assert bashwalker.walk(line, bashwalker.Limits(max_work=work)).work == work
    with pytest.raises(bashwalker.ParseRefused, match="work budget exceeded"):
        bashwalker.walk(line, bashwalker.Limits(max_work=work - 1))
    # The recipe of §8.4 keeps the caller's other limits.
    limits = bashwalker.Limits(max_input_bytes=64, max_depth=50)
    assert bashwalker.walk(line, dataclasses.replace(limits, max_work=work)).work == work


def test_rule5_rejoined_declaration_words_are_linear(monkeypatch):
    # #55: a rejoined declaration operand swaps its fragment's value in the walk's words.
    # That must touch only this command's part, or a line of N such declarations does N²
    # work the work budget never counts.
    copied = []

    class Counted(list):
        def __iter__(self):
            for item in super().__iter__():
                copied.append(1)
                yield item

        def __getitem__(self, key):
            got = super().__getitem__(key)
            copied.extend([1] * (len(got) if isinstance(key, slice) else 1))
            return got

    class CountedWalk(core.Walk):
        def __setattr__(self, name, value):
            if name == "words" and not isinstance(value, Counted):
                value = Counted(value)
            super().__setattr__(name, value)

    monkeypatch.setattr(core, "Walk", CountedWalk)
    limits = bashwalker.Limits(max_input_bytes=1 << 20, max_work=1 << 20)
    for n in (300, 2000):
        copied.clear()
        walked = bashwalker.walk("export A=x\\\ny;" * n, limits)
        assert [w.text for w in walked.words[:3]] == ["xy", "export", "A=xy"]
        # Three words a command; the checks after the walk read the list a few times. A
        # rebuild of the whole list per command would read it about n² times.
        assert len(copied) <= 30 * n, (n, len(copied))


def test_rule5_prefix_reclassification_is_linear(monkeypatch):
    # #76: a command whose words may expand to nothing (`a=1 $e`) makes its prefixes
    # standalone. That must touch only its own records, not the walk's whole list, or a
    # line of N such commands does N² work the work budget never counts.
    iterated = []

    class Counted(list):
        def __iter__(self):
            for item in super().__iter__():
                iterated.append(1)
                yield item

        def __getitem__(self, key):
            # A slice is read without `__iter__`: count what it copies.
            got = super().__getitem__(key)
            iterated.extend([1] * (len(got) if isinstance(key, slice) else 1))
            return got

    class CountedWalk(core.Walk):
        def __setattr__(self, name, value):
            if name == "assignments" and not isinstance(value, Counted):
                value = Counted(value)
            super().__setattr__(name, value)

    monkeypatch.setattr(core, "Walk", CountedWalk)
    limits = bashwalker.Limits(max_input_bytes=1 << 20, max_work=1 << 20)
    # `declare -p` assigns nothing and takes its records back out of the walk's list:
    # that too must read only its own part of the list.
    units = (
        ("a=1 $e;", 1),
        ("a=1 b=2 $e;", 2),
        ("a=1 ls;", 1),
        ("$e;", 0),
        ("a=1 ls; declare -p b=1;", 1),
    )
    for unit, per in units:
        for n in (300, 2000):
            iterated.clear()
            walked = bashwalker.walk(unit * n, limits)
            assert len(walked.assignments) == per * n
            # The checks after the walk read the list a few times; a rebuild per command
            # would read it about n²/2 times.
            assert len(iterated) <= 10 * per * n, (unit, n, len(iterated))


def test_prefix_records_are_the_same_in_both_lists():
    # #76: `Invocation.assignments` and `Walk.assignments` hold the same records, in the
    # same order, after prefixes are made standalone: across commands, in functions and
    # in substitutions (they all share the walk's one list).
    def check(command, expected):
        walked = bashwalker.walk(command)
        assert [(a.name, a.role) for a in walked.assignments] == expected, command
        position = {id(a): i for i, a in enumerate(walked.assignments)}
        assert len(position) == len(walked.assignments), command
        for invocation in walked.invocations:
            at = [position.get(id(a)) for a in invocation.assignments]
            assert None not in at, (command, invocation)
            assert at == sorted(at), (command, invocation)

    check(
        "a=1 $e; b=2 ls; c=3 d=4 $e; f=5 $e",
        [("a", "standalone"), ("b", "prefix"), ("c", "standalone"), ("d", "standalone"),
         ("f", "standalone")],
    )
    check(
        "g() { a=1 $e; b=2 ls; c=3 $(d=4 $e); }; e=5 $e",
        [("a", "standalone"), ("b", "prefix"), ("c", "standalone"), ("d", "standalone"),
         ("e", "standalone")],
    )
    check(
        "a=$(b=1 $e; c=2 ls) d=3 $e",
        [("a", "standalone"), ("b", "standalone"), ("c", "prefix"), ("d", "standalone")],
    )
    check(
        "a=1 $(b=2 $(c=3 $e) ls) $e; d=`e=4 $x` ls",
        [("a", "standalone"), ("b", "prefix"), ("c", "standalone"), ("d", "prefix"),
         ("e", "standalone")],
    )
    # A `declare -p` inside drops its own records from the walk's list; the prefixes
    # around it are still found and swapped.
    check(
        "a=$(declare -p x=1) b=2 $e; c=3 $(declare -p y=2) $e",
        [("a", "standalone"), ("b", "standalone"), ("c", "standalone")],
    )
    check(
        "a=1 ls; declare -p b=1 c=$(d=2 $e) 'f=3'; g=4 $e",
        [("a", "prefix"), ("d", "standalone"), ("g", "standalone")],
    )
    check("b=2 $e <(a=1 $e)", [("b", "standalone"), ("a", "standalone")])


def test_refusals_never_quote_the_input(monkeypatch):
    secret = "s3cr3t\x1b"
    for command in (secret * 2000, "echo " + "$(echo " * 150 + secret + ")" * 150):
        with pytest.raises(bashwalker.ParseRefused) as info:
            bashwalker.walk(command)
        assert "s3cr3t" not in str(info.value)


# --- helpers -------------------------------------------------------------------------


def test_command_head_and_stdin_rewiring():
    def first(command):
        return bashwalker.walk(command).invocations[0]

    assert bashwalker.command_head(first("command -p exec <x")).text == "exec"
    assert bashwalker.command_head(first("PATH=x >/dev/null")) is None
    assert bashwalker.may_rewire_stdin(first("exec <x"))
    assert not bashwalker.may_rewire_stdin(first("exec"))
    assert not bashwalker.may_rewire_stdin(first("exec 2>/dev/null"))
    assert bashwalker.may_rewire_stdin(first("exec cat <x"))  # goes on under execfail
    assert bashwalker.may_rewire_stdin(first("exec 3<&0-"))
    assert bashwalker.may_rewire_stdin(first(": 3<&0-"))
    assert not bashwalker.may_rewire_stdin(first(": 3<&0 <x"))
    assert bashwalker.may_rewire_stdin(first("$x"))
    assert bashwalker.may_rewire_stdin(first("builtin eval x"))


# #70: a literal here-doc feed is the body exactly as bash reads it, also its leading
# blank lines and the first line's indentation, which the grammar's body node leaves out.
HEREDOC_FEEDS = {
    "cat <<'E'\n\n  a\n\nE\n": "\n  a\n\n",
    "cat <<E\n\nE\n": "\n",
    "cat <<E\n  indented\nE": "  indented\n",
    "cat <<E\n\t\ttabs\nE": "\t\ttabs\n",
    "cat <<'E'\n \n\t\n x y \nE": " \n\t\n x y \n",
    "cat <<E\n\n\n\nE": "\n\n\n",
    "cat <<\"E\"\n  $x\nE": "  $x\n",
    "cat <<E >/dev/null\n  a\nE": "  a\n",
}


@pytest.mark.parametrize("line", HEREDOC_FEEDS)
def test_literal_heredoc_feed_keeps_leading_blank_space(line):
    walked = bashwalker.walk(line)
    assert not walked.untrusted, walked.untrusted
    (invocation,) = walked.invocations
    (redirect,) = [r for r in invocation.redirects if r.kind == "heredoc_redirect"]
    assert redirect.feed == bashwalker.Stdin("literal", HEREDOC_FEEDS[line])
    if ">" not in line:
        assert invocation.stdin == bashwalker.Stdin("literal", HEREDOC_FEEDS[line])
    (body,) = [c for c in walked.construct_words if c.role == "heredoc_body"]
    assert body.word.text == HEREDOC_FEEDS[line]  # the feed and the published body agree


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash on PATH")
@pytest.mark.parametrize("line", [l for l in HEREDOC_FEEDS if ">" not in l])
def test_literal_heredoc_feed_is_what_bash_sends(line):
    run = subprocess.run(
        [shutil.which("bash"), "--norc", "--noprofile", "-c", line],
        env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C"}, stdin=subprocess.DEVNULL,
        capture_output=True, timeout=10,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.decode() == HEREDOC_FEEDS[line]


@pytest.mark.parametrize(
    ("command", "words"),
    [
        # A word written right before a redirect operator is its descriptor, not an
        # argument (#82; bash 5.3 runs `cat y` for the first).
        ("cat </dev/null y 0</dev/null", ["cat", "y"]),
        ("cat <a b {fd}>/dev/null c", ["cat", "b", "c"]),
        ("cat <a 1x>/dev/null", ["cat", "1x"]),  # not a descriptor: an argument
        ("cat <a b 2147483647>/dev/null", ["cat", "b"]),  # INT_MAX is still one
        # After a leading redirect or an assignment, `]]` is an ordinary command name.
        ("< /dev/null ]]", ["]]"]),
        ("x=1 ]]", ["]]"]),
    ],
)
def test_redirect_operands_leave_out_descriptors(command, words):
    walked = bashwalker.walk(command)
    assert walked.untrusted == (), (command, walked.untrusted)
    (invocation,) = walked.invocations
    assert [w.text for w in invocation.words] == words


@pytest.mark.parametrize("command", [
    "0<<<w B=2 ls",  # bash 5.1-5.3 run `ls`
    "0<<<w B=2",
    "0<<<w B+=2 ls",
    "0<<<w B[1]=2 ls",
    "0<<<w B['k]']=2 ls",
    '0<<<w B=x"y z" ls',
    "0<<<w Bé=1 ls",
    ">f 0<<<w B=2 ls",
    "A=1 0<<<w B=2 ls",
    "ls | 0<<<w B=2 ls",
])
def test_an_assignment_after_a_descriptor_read_as_the_command_is_untrusted(command):
    """#160: the grammar takes the `0` of `0<<<w` for the command name and files `B=2` as an
    argument; the walk reported `B=2` as the command, in a trusted tree."""
    reason = "assignment after a descriptor the parser took for the command"
    assert reason in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command, words", [
    ("0<<<w cat", ["cat"]),
    ("0<<<w ls B=2", ["ls", "B=2"]),
    ("0<<<w export B=2", ["export", "B=2"]),
    ('0<<<w "B=2" ls', ["B=2", "ls"]),  # quoted: the command, in bash too
    ("<<<w B=2 ls", ["ls"]),
    ("1<<<w B=2 ls", ["ls"]),  # the grammar reads these descriptors
    ("3<<<w B=2 ls", ["ls"]),
])
def test_a_command_after_a_here_string_descriptor_stays_trusted(command, words):
    walked = bashwalker.walk(command)
    assert not walked.untrusted, (command, walked.untrusted)
    assert [w.text for w in walked.invocations[0].words] == words


def test_a_long_numeric_descriptor_is_read_without_converting_it():
    # A run of digits longer than Python's int() limit (4,300 digits), within the input
    # cap, gives a walk, not a ValueError (#82). Leading zeros keep the value 1, a
    # descriptor (the grammar reports a syntax error on it, so the tree is untrusted).
    walked = bashwalker.walk("echo x " + "0" * 4400 + "1>/dev/null")
    assert [w.text for w in walked.invocations[0].words] == ["echo", "x"]
    assert bashwalker.walk("echo x " + "9" * 4400 + ">/dev/null").untrusted


@pytest.mark.parametrize("command", [
    "[ x ] <<E y\nhi\nE", "[ x ] </dev/null y", "[ x ] </dev/null $y",
    "[ x ] </dev/null 0>&- y", "[ x ] </dev/null y\rz", "[ x ] </dev/null y 2>&2>/dev/null",
    "[ x ] </dev/null \udcff",
])
def test_words_after_a_redirect_on_a_bracket_test_stay_untrusted(command):
    # bash 5.3 passes them to `[`, but the walker does not take them: the tree stays
    # untrusted, as on main (#82 tried recovering them; each form bash reads differently
    # needed its own check, so it is left to a later change).
    found = bashwalker.walk(command).untrusted
    assert found, command


def test_a_descriptor_after_and_and_is_not_a_target():
    # `&&` is no redirect: its `&` does not make the `2` a target (#82).
    walked = bashwalker.walk("true &&2>/dev/null true")
    assert walked.untrusted == ()
    assert [r.descriptor for r in walked.invocations[1].redirects] == ["2"]


def test_a_descriptor_inside_a_substitution_in_a_target_is_trusted():
    # The `2` is the inner command's descriptor, not the outer target's (#82).
    walked = bashwalker.walk('echo >"$(echo 2>/dev/null; echo name)"')
    assert walked.untrusted == ()
    # A close has no target, so the `0` after it is the next redirect's descriptor.
    assert bashwalker.walk(": 3>&- 0</dev/null").untrusted == ()



@pytest.mark.parametrize(
    ("command", "reason"),
    [
        # bash 5.3 passes the word after a close to the command (`printf "[%s]" </dev/null
        # 0>&- y` prints `[y]`), or reads it as an assignment; main took it for the close's
        # target on a trusted walk (#84).
        ("cat </dev/null 0>&- y", "word after a redirect close"),
        ("cat <&- y", "word after a redirect close"),
        ("FOO=x 0>&- BAR=x", "word after a redirect close"),
        ("0>&- let x", "word after a redirect close"),
        # Joined to the close, the `0` is the next close's descriptor (bash closes fd 0).
        ("cat 3>&-0>&-", "word after a redirect close"),
        # A carriage return the grammar skips before the next descriptor is a word to bash.
        ("{ :; } 3>&1 \r 0</dev/null", "redirect operand the parser split"),
        # Between the operator and the target, the skipped character is bash's target.
        ("{ :; } > \r /dev/null 0</dev/null", "redirect target the parser starts"),
        ("cat > \r /dev/null", "redirect target the parser starts"),
        ("{ :; } 3>&1 \v 0</dev/null", "redirect operand the parser split"),
        ("{ :; } 3>&1 \f 0</dev/null", "redirect operand the parser split"),
        ("{ :; } 3>&1 \\  0</dev/null", "redirect operand the parser split"),
        ("{ :; } 3>&- \r 0</dev/null", "word after a redirect close"),
        # After an escaped metacharacter the digits end a word (`;0`, `a 2`) and the
        # redirect is on its default descriptor; main read them as the descriptor.
        ("cat \\;0>&-", "after an escaped metacharacter"),
        ("cat \\;2>&- x", "after an escaped metacharacter"),
        ("cat a\\ 2>/dev/null", "after an escaped metacharacter"),
        ("printf 2\\\t0>/dev/null", "after an escaped metacharacter"),
    ],
)
def test_redirect_closes_and_escaped_boundaries_are_untrusted(command, reason):
    found = bashwalker.walk(command).untrusted
    assert any(reason in f for f in found), (command, found)


def test_a_close_with_two_words_after_it_stays_untrusted():
    # The grammar reports a syntax error for `<&- y z` and `3>&- y z` (#84).
    for command in ("cat <&- y z", "cat 3>&- y z"):
        assert bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "printf '%s' 3>/dev/null a\\  0</dev/null",  # the escaped space ends `a `, parsed
    "cat 2>&-", "exec 3>&-", "cat 0<&- <x", "{ :; } 3>&- 0</dev/null", "echo x>&2",
    "cat a\\\\ 2>x", 'cat "x"2>/dev/null',
])
def test_plain_closes_and_descriptors_stay_trusted(command):
    assert bashwalker.walk(command).untrusted == (), command


def test_a_close_displays_without_the_next_descriptor():
    (close, _) = bashwalker.walk(": 3>&- 0</dev/null").invocations[0].redirects
    assert close.display == "3>&-"


@pytest.mark.parametrize("form", [
    "for {0} in x; do :; done", "select {0} in x; do :; done", 'echo "$a ${{{0}:=x}}"',
    "cat <<E\n${{{0}:=x}}\nE", "f() {{ : $((${{{0}:=1}})); }}",
])
@pytest.mark.parametrize("name, reason", [
    ("PS4", "a variable bash runs as code (PS4, PROMPT_COMMAND, …) is set"),
    ("POSIXLY_CORRECT", "a shell option that changes how bash reads the line is set"),
    ("BASH_XTRACEFD", "BASH_XTRACEFD, which can close the shell's stdin, is set"),
])
def test_a_special_variable_set_by_a_loop_or_a_default_is_untrusted(form, name, reason):
    """`walk()` alone checks these names, from the assignments it lists (#183)."""
    assert reason in bashwalker.walk(form.format(name)).untrusted


@pytest.mark.parametrize("command", [
    "export 'aé=x'", "command export aé", "declare aé", 'echo "${!aé[@]}"',
])
def test_a_name_with_a_letter_outside_ascii_is_not_proven(command):
    """Python's `\\w` matches `é`, a bash name does not (#57, #183)."""
    assert bashwalker.walk(command.replace("aé", "ab")).untrusted == ()
    assert bashwalker.walk(command).untrusted


def test_modules_import_only_from_the_ones_before_them():
    """#184: the order of architecture §5.1, so no import cycle can grow."""
    order = ["reasons", "bash_data", "facts", "words", "grammar", "checks", "arithmetic", "trust", "continuations",
             "walker", "core", "__init__"]
    package = Path(bashwalker.__file__).parent
    assert sorted(p.stem for p in package.glob("*.py")) == sorted(order)
    for i, name in enumerate(order):
        tree = ast.parse((package / f"{name}.py").read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, name  # one form only
                if node.module == "bashwalker":  # `from bashwalker import reasons`
                    imported |= {f"bashwalker.{alias.name}" for alias in node.names}
                else:
                    imported.add(node.module)
        own = {m.removeprefix("bashwalker.") for m in imported if m.startswith("bashwalker")}
        assert own <= set(order[:i]), name
        if name in ("facts", "words"):
            assert not any(m.startswith("tree_sitter") for m in imported)


def test_core_keeps_the_names_callers_import():
    """#184: nl-shell imports `DECLARATION_BUILTINS` from it."""
    for name in ("DECLARATION_BUILTINS", "SHELL_RUNNERS", "CODE_LATER", "HANDLERS", "walk"):
        assert hasattr(core, name)


# A line that gives each reason a tree can be untrusted for (#188).
REASON_LINES = {
    "SYNTAX_ERROR": "cat <>f",
    "MISSING_TOKEN": "echo x 2>",
    "TEXT_NOT_IN_TREE": "ls \\ x",
    "BACKSLASH_NEWLINE": "A=x\\\ny",
    "UNREMOVED": "printf %s `printf %s 'a\\\nb'`",
    "WORD_ACROSS_WHITESPACE": "inside [ ]",
    "DOLLAR_JOINED": "<$ cat x",
    "OPERATOR_ARGUMENT": "(echo == a; ls)",
    "COMMAND_ACROSS_LINES": "A=1 <x\nls",
    "REDIRECT_ACROSS_LINES": "cat >\ny",
    "CONSTRUCT_WORD_SPLIT": "for f in x\ry; do :; done",
    "EXTGLOB": "case x in @(a|b)) :;; esac",
    "BANG_AFTER_PIPE": "cat | ! :",
    "HEREDOC_DELIMITER": "cat <<\\E\nx\nE",
    "HEREDOC_DASH": "cat <<-E\n\tx\nE",
    "HEREDOCS_ON_ONE_LINE": "cat <<A <<B\na\nA\nb\nB",
    "HEREDOC_UNPLACED": "echo $[1 << 2]",
    "HEREDOC_BODY_MISPLACED": "cat <<E\n\rE\nE",
    "HEREDOC_END": "cat <<E\nhi\n E\nE",
    "HEREDOC_ARGUMENT_SPLIT": "printf '[%s]' <<E a\rb\nhello\nE",
    "HEREDOC_BACKTICK": "cat <<E\n`x`\nE",
    "BACKTICK_NESTED": "echo `echo \\`x\\``",
    "BACKTICK_BACKSLASH": 'echo `echo "\\$HOME"`',
    "BACKTICKS_MERGED": "a `b`  `c` d",
    "UNREAD_EXPANSION": "echo ${x#$(id)}",
    "UNREAD_DEFAULT": "[[ a =~ ${A[1]} ]]",
    "KEPT_QUOTES": "echo \"${X:-$'\\\\'}\"",
    "BRACE_SUBSTITUTION": "echo ${ echo x; }",
    "PROMPT_EXPANSION": 'echo " ${x@P}"',
    "UNPROVEN_ARITHMETIC": "((X))",
    "QUOTED_SUBSCRIPT": "a['$(touch m)0']=1",
    "QUOTED_ARITHMETIC": ": $(( '$(touch m)0' ))",
    "ASSIGNED_SUBSTITUTION": "x=$'\\x24(touch m)'",
    "DECLARATION_SUBSCRIPT": "declare A[1+2]=(x)y",
    "UNSET_SUBSCRIPT": "unset -v a[$i]",
    "BRACKET_REDIRECT": "[ a > b ]",
    "BRACKET_JOINED": "\\ [ x ]",
    "BRACKET_OPERATOR": "[ ( a ) ]",
    "BRACKET_UNSPLIT": "[ x == a(b) ]",
    "TEST_CLOSE_INSIDE_WORD": "[[ ]] ]]",
    "TEST_UNSPLIT": "[[ x == a\\|b ]]",
    "TEST_SYNTAX": "[[ -n\nx ]]",
    "COMPARISON_SIDE_UNSPLIT": "[[ == =~ < ]]",
    "COMPARISON_NO_RIGHT_SIDE": "[[ a == ( b ) ]]",
    "ASSIGNMENT_NAME": "1a=1 ls",
    "INDIRECT_ASSIGNMENT": "echo ${!1:=y}",
    "ASSIGNMENT_AFTER_DESCRIPTOR": "0<<<w B=2",
    "ASSIGNMENT_AFTER_TIME": "time GIT_DIR=x A=$y git push",
    "DESCRIPTOR_IS_TARGET": "cat >&2>/dev/null",
    "DESCRIPTOR_IS_WORD": "echo y 2147483648>&2",
    "DESCRIPTOR_AFTER_ESCAPE": "cat \\;0>&-",
    "REDIRECT_OPERAND_SPLIT": "cat </dev/null y\rz",
    "WORD_AFTER_CLOSE": "cat <&- y",
    "REDIRECT_TARGET_END": "cat </dev/null\r y",
    "REDIRECT_TARGET_START": "cat > \r /dev/null",
    "WORDS_WITHOUT_COMMAND": "{ cat; } <a b",
    "COMMAND_NAME_SPLIT": "A=(x)y let X",
    "EMPTY_BRACES": "{}",
    "BANG_JOINED": "!$x a",
    "RESERVED_WORD_COMMAND": "time ]]",
    "CLOSE_AS_COMMAND": "]] x",
    "COPROC": "! ! coproc cat",
    "PREFIX_OPTION": 'command -"$opt" let X',
    "CODE_VARIABLE_SET": "PS4=x",
    "READING_OPTION_SET": "set -H",
    "XTRACEFD_SET": "BASH_XTRACEFD=x",
    "UNSEEN_CODE": "eval x; cat",
    "NAMEREF": "declare -gn r=PS4",
    "ALIAS": "command alias x=y",
    "HASH_PATH": "hash -p /tmp/evil ls; ls",
    "ENABLE": "enable $x",
}


def test_every_reason_has_a_line_that_gives_it():
    named = {k: v for k, v in vars(reasons).items() if k.isupper()}
    assert sorted(named) == sorted(REASON_LINES)
    assert len(set(named.values())) == len(named)
    for name, line in REASON_LINES.items():
        assert named[name] in bashwalker.walk(line).untrusted, name


@pytest.mark.parametrize("command", [
    "(echo == a; touch x)", "(echo =~ a; touch x)", "(echo a == b && touch x)",
    "(echo == a | touch x)", "(echo == a & touch x)", "(echo == a\ntouch x)",
    "(echo ==; touch x)", "(test a == a; touch x)", "(A=1 echo == a; touch x)",
    "(! echo == a; touch x)", "{ (echo == a; touch x); }", "(cat <<<a == b; touch x)",
    "x=$(echo == a; touch x)", 'echo "$(echo == a; touch x)"', "cat <(echo == a; touch x)",
    "echo ${v:-$(echo == a; touch x)}", "cat <<E\n$(echo == a; touch x)\nE",
    "(echo a; echo == b >x)", "(echo a == b c)", "echo == a; touch x ]",
    "echo == a; touch x }", "echo ==;touch x ]", "echo =~ % & touch x }",
])
def test_a_command_after_an_operator_argument_is_not_hidden(command):
    """#250: the grammar may read what follows an argument `==` or `=~` as a regex, up to a
    later `)`, `]` or `}`."""
    assert reasons.OPERATOR_ARGUMENT in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "echo == a; touch x", "echo =~ a; touch x", "(echo = a; touch x)", "(echo != a; touch x)",
    "(echo a==b; touch x)", "(echo '==' a; touch x)", "(echo '== a'; touch x)",
    "([ a == b ]; touch x)", "([ a =~ b ]; touch x)", "([[ a == b ]]; touch x)",
    "([[ a =~ b ]] && touch x)", "x=$([[ a =~ b ]] && touch x)", "echo ${v/==/a}; touch x",
])
def test_an_operator_the_grammar_reads_as_bash_does_stays_trusted(command):
    walk = bashwalker.walk(command)
    assert walk.untrusted == (), command
    assert ["touch", "x"] in [[w.text for w in i.words] for i in walk.invocations], command


@pytest.mark.parametrize("line, words", [
    ("cat - <<E", ["cat", "-"]), ("cat a - <<E", ["cat", "a", "-"]),
    ("cat a -<<E", ["cat", "a", "-"]), ("cat - - <<E", ["cat", "-", "-"]),
    ("cat -\t<<E", ["cat", "-"]), ("cat - 2>f 3<g <<E", ["cat", "-"]),
    ("cat >f - <<E", ["cat", "-"]), ("cat >f a - <<E", ["cat", "a", "-"]),
    ("cat - 3<<E", ["cat", "-"]), ("A=1 cat - <<E", ["cat", "-"]),
    ("ls | cat - <<E", ["cat", "-"]), ("cat - <<E b", ["cat", "-", "b"]),
    ("export - <<E", ["export", "-"]), ("cat - <<'E'", ["cat", "-"]),
    # What the grammar keeps is not given twice.
    ("cat - a <<E", ["cat", "-", "a"]), ("cat a- <<E", ["cat", "a-"]),
    ("cat 'a'-<<E", ["cat", "a-"]), ("cat '-' <<E", ["cat", "-"]),
    ("cat <<E -", ["cat", "-"]), ("- <<E", ["-"]), ("cat >- <<E", ["cat"]),
])
def test_a_dash_before_a_heredoc_is_an_argument(line, words):
    """#254: the grammar leaves it out of the tree, or reads it as part of the operator."""
    walk = bashwalker.walk(f"{line}\nx\nE")
    assert walk.untrusted == ()
    assert [w.text for w in walk.invocations[-1].words] == words
    heredoc = next(r for r in walk.redirects if r.kind == "heredoc_redirect")
    assert heredoc.start == line.index("3<<" if "3<<" in line else "<<")
    assert heredoc.display == line[heredoc.start:].split()[0]


@pytest.mark.parametrize("command", [
    "rm a \\ b", "rm \\ b", "rm a \\\tb", 'rm "a"\\ b', "rm 'a'\\ b", "rm $x\\ b", "rm \\  b",
    "\\ ls x", "A=1 \\ ls", "x=\\ b ls", "echo $(rm a \\ b)", "cat <<E\n$(rm a \\ b)\nE",
    "(rm a \\ b)", "rm a \\ - <<E\nx\nE",
    "rm a -<<E \\ \nx\nE", "rm - <<E \\ \nx\nE", "rm - <<E \\ b\nx\nE",
    # A `-` before a here-doc that is itself the command: no node of the tree has it.
    "A=1 - <<E\nx\nE", "A=1 -<<E\nx\nE", ">f - <<E\nx\nE", "A=1 - <<E && ls\nx\nE",
])
def test_text_the_grammar_leaves_out_is_untrusted(command):
    """#255: bash reads a word there that the walk does not report as bash reads it."""
    assert reasons.TEXT_NOT_IN_TREE in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "rm a\\ b", "rm a\\ \\ b", "rm x=\\ b", "rm 'a \\ b' \"a \\ b\"", "  ls\t a \n\n ls  \n",
    "cat <<E\n\n  a \\ b\n$x c \\ d\n $y\n\nE", "cat <<'E'\n \\ b\nE", "ls # a \\ b\nls",
    "case $x in (a) ls ;; esac", "for i in a b; do ls; done", "cat - <<E\nx\nE", "",
])
def test_text_the_walk_reads_elsewhere_is_not_left_out(command):
    assert bashwalker.walk(command).untrusted == (), command


@pytest.mark.parametrize("command", [
    "{}", "{}; ls", "ls && {}", "ls | {}", "{} >f", "({})", "{ {}; }", "f() { {}; }",
    "echo $({})", "if ls; then {}; fi",
])
def test_a_command_named_by_empty_braces_is_not_missed(command):
    """#256: bash reads `{}` as a word, the grammar as a group with no command."""
    assert reasons.EMPTY_BRACES in bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "find . -exec ls {} +", "find . -exec ls {} \\;", "{ ls; }", "{ ls; } >f", "f() { ls; }",
    "xargs -I{} ls {}", "((1))", "echo {}",
])
def test_braces_the_grammar_reads_as_bash_does_stay_trusted(command):
    assert bashwalker.walk(command).untrusted == (), command


@pytest.mark.parametrize("command", [
    '!"ls" a', "!'ls' a", "!$x a", "!${x} a", "!$(id) a", "!`id` a", "!$'ls'", "ls; !\"ls\" b",
    "ls && !'ls'", "(!'ls')", "![ a ]", "!{ ls; }",
    "!<(ls) a", "!>(ls) a",
])
def test_a_bang_joined_to_the_command_is_not_dropped(command):
    """#257: bash runs a command whose name starts with `!`, or refuses the line."""
    assert bashwalker.walk(command).untrusted, command


@pytest.mark.parametrize("command", [
    "! ls", '! "ls" a', "! $x a", "!\tls", "!ls a", "! [ a ]", "! (ls)", "ls !",
    "ls '!'a !$x", "[ ! -f a ]", "! ls | cat", "! >f ls", "!>f ls", "!<f ls",
])
def test_a_bang_that_negates_stays_trusted(command):
    assert bashwalker.walk(command).untrusted == (), command


def _threat_model_section(heading):
    docs = Path(__file__).parents[1] / "docs"
    if not docs.is_dir():
        pytest.skip("the release runs these tests outside the repository")
    text = (docs / "design/architecture/14-threat-model.md").read_text(encoding="utf-8")
    return text[text.index(f"\n## {heading}") :].split("\n## ", 2)[1]


def test_every_reason_is_in_the_attack_catalog():
    """#179: a reviewer finds what covers a form by its reason, in the row of its group."""
    listed = set()
    for entries in re.findall(r"\*\*Reasons?:\*\* (.*) \|$", _threat_model_section("14.5 "), re.M):
        spans = re.findall(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", entries)
        listed |= {text.strip() for _, text in spans}
    assert listed == {v for k, v in vars(reasons).items() if k.isupper()}


def test_every_test_the_threat_map_names_exists():
    named = set(re.findall(r"`(test_\w+)`", _threat_model_section("14.7 ")))
    files = Path(__file__).parent.glob("test_*.py")
    defined = {n for f in files for n in re.findall(r"^def (test_\w+)", f.read_text("utf-8"), re.M)}
    assert named and named <= defined


def test_no_reason_is_written_out_where_it_is_used():
    """Each comes from ``bashwalker.reasons``, so the test above sees them all."""
    for path in Path(bashwalker.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and node.args and "note" in (
                getattr(node.func, "id", ""), getattr(node.func, "attr", "").split("_")[0]
            ):
                assert not isinstance(node.args[0], (ast.Constant, ast.JoinedStr)), (
                    path.name, node.lineno)


def test_a_continuation_stays_in_what_is_shown_and_not_in_what_is_read():
    """#186: a published source or display is the line as written; a name, a descriptor and
    an operator are what bash reads, with the backslash-newline removed."""
    c = "\\\n"
    walk = bashwalker.walk(f"A{c}B=x{c}y pri{c}ntf a{c}b 1{c}2>/dev/nu{c}ll")
    (assignment,), (invocation,) = walk.assignments, walk.invocations
    assert (assignment.name, assignment.value.text, assignment.value.source) == (
        "AB", "xy", f"x{c}y")
    assert [(w.text, w.source) for w in invocation.words] == [
        ("printf", f"pri{c}ntf"), ("ab", f"a{c}b")]
    (out,) = invocation.redirects
    assert (out.descriptor, out.target.text, out.target.source, out.display) == (
        "12", "/dev/null", f"/dev/nu{c}ll", f"1{c}2>/dev/nu{c}ll")
    (feed,) = bashwalker.walk(f"cat <<<w{c}x").invocations[0].redirects
    assert (feed.target.text, feed.display) == ("wx", f"<<<w{c}x")

    assert bashwalker.walk(f"f{c}oo() {{ :; }}").functions == ["foo"]
    (declared,) = bashwalker.walk(f"export F{c}OO=b{c}r").assignments
    assert (declared.name, declared.value.text) == ("FOO", "br")
    (test,) = bashwalker.walk(f"[ a{c}b = c ]").invocations
    assert [w.source for w in test.words] == ["[", f"a{c}b", "=", "c", "]"]
    walk = bashwalker.walk(f"[[ x =={c} a{c}b ]]")
    assert [(w.role, w.word.text, w.word.source) for w in walk.construct_words] == [
        ("test_operand", "x", "x"), ("test_pattern", "ab", f"a{c}b")]
    walk = bashwalker.walk(f"[[ 1 -e{c}q 1 ]]")
    assert [w.word.text for w in walk.construct_words] == ["1", "1"]

    # A continuation in single quotes stays text, so the whole line is walked as written.
    walk = bashwalker.walk(f"A=(x)y B[\"1{c}2\"]=1 printf 'a{c}b'")
    assert [w.text for w in walk.invocations[0].words] == ["printf", f"a{c}b"]


@pytest.mark.parametrize("line", [
    "ls -l \\\n  /tmp", "git push \\\n  origin main", "l\\\ns", "export A=\\\nb", "echo $((1 +\\\n 2))",
])
def test_a_continuation_alone_is_no_arithmetic(line):
    """#241: the line stays untrusted, for the continuation only."""
    assert bashwalker.walk(line).untrusted == (reasons.BACKSLASH_NEWLINE,)


def test_a_continuation_does_not_hide_arithmetic():
    """#241: wherever bash joins the line, the reason is the one the joined line gets.
    (In single quotes a backslash-newline is text, and gives no reason.)"""
    lines = {*ARITHMETIC_SINKS, *ARITHMETIC_UNPROVEN, "command >/dev/null let X",
             "command >/dev/null printf ok", "declare A[1]=(x)y}", "OPTIND=$X", "coproc cat"}
    checked = 0
    for line in sorted(lines):
        if "\\\n" in line or reasons.UNPROVEN_ARITHMETIC not in bashwalker.walk(line).untrusted:
            continue
        for i in range(len(line) + 1):
            split = line[:i] + "\\\n" + line[i:]
            untrusted = bashwalker.walk(split).untrusted
            if reasons.BACKSLASH_NEWLINE in untrusted and line[i - 1 : i] != "\\":
                assert reasons.UNPROVEN_ARITHMETIC in untrusted, split
                checked += 1
    assert checked > 1000


def test_the_command_checks_read_the_words_the_walk_reports(monkeypatch):
    """#190: one reading of each command. A `[ … ]` test is not parsed a second time."""
    assert bashwalker.walk("unset A >/dev/null 'b[$(id)]'").untrusted
    # Words under a redirect that hold the command itself stay unproven.
    for line in ("command >/dev/null let X", "command >/dev/null printf ok"):
        assert reasons.UNPROVEN_ARITHMETIC in bashwalker.walk(line).untrusted, line
    # So does an operand the grammar left in pieces it cannot name.
    for line in ("declare A[1]=(x)y}", "declare A[1]=(x)OPTIND", "export A=$(x)\\=1"):
        assert reasons.UNPROVEN_ARITHMETIC in bashwalker.walk(line).untrusted, line
    for line in ("co\\\nproc echo hi", "ti\\\nme coproc echo hi"):
        assert reasons.COPROC in bashwalker.walk(line).untrusted, line
    # The second reading took these for something else. bash 5.1-5.3 take `{fd}` for the
    # redirect's descriptor, and run a command named `[[`, which evaluates nothing.
    assert bashwalker.walk("export >/dev/null A=1 {fd}>>f").untrusted == ()
    assert bashwalker.walk("time [\\[ -v a[X] ]]").untrusted == ()

    parses = []
    parse = core.parse_source
    for module in (core, continuations, arithmetic):
        if hasattr(module, "parse_source"):
            monkeypatch.setattr(module, "parse_source", lambda b, *a: parses.append(b) or parse(b, *a))
    assert bashwalker.walk("; ".join(["[ a ]"] * 100)).untrusted == ()
    assert len(parses) == 1
