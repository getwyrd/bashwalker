"""What a simple command does beyond running: which command its words name, and whether it
may write a variable, change how bash reads the line, run code the walker does not see or
change the shell's own stdin. They read an ``Invocation`` or its words, not the tree, but
for ``_may_rerun`` and ``_time_reserved``."""

from __future__ import annotations

import re

import tree_sitter

from bashwalker.facts import TERMINAL, UNKNOWN, Invocation, Redirect, Stdin, Walk, Word
from bashwalker.grammar import INPUT_OPERATORS, LOW_FD, REDIRECT_KINDS
from bashwalker.words import _WIDE_NAME, _reads_as_written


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


def _moves_stdin(record: Redirect) -> bool:
    """Whether a redirect may move descriptor 0 to another one (`3<&0-`, `3>&$x-`)."""
    target = record.target
    if record.operator not in (">&", "<&") or target is None:
        return False
    return re.fullmatch(r"0+-", target.text) is not None if target.literal else (
        target.source.endswith("-")
    )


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


_ASSIGNMENT_WORD = re.compile(_WIDE_NAME + r"(?:\[[^\]]*\])?\+?=")

# How a word that bash may read as an assignment starts. A subscript is not followed to its
# end, so a command name such as `a[1]` matches too, which fails closed.
_MAY_BE_ASSIGNMENT = re.compile(_WIDE_NAME + r"(?:\[|\+?=)")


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


# Builtins that write variables they are given.
_VARIABLE_WRITERS = ("read", "printf", "mapfile", "readarray", "getopts", "wait")

_DESTINATION_OPTIONS = {"read": "a", "printf": "v", "wait": "p", "mapfile": "", "readarray": "", "getopts": ""}
_DESTINATION_OPERANDS = {"read": "all", "printf": None, "wait": None, "mapfile": 0, "readarray": 0, "getopts": 1}
# A `%n` conversion in a printf format writes the count printed so far to the variable
# its argument names (`printf %n "$v"`); flags and length modifiers may come between.
_PRINTF_COUNT = re.compile(r"%[^a-zA-Z%]*[hlLqjzt]*n")
_DATA_OPTIONS = {"read": "dinNptu", "printf": "", "wait": "", "mapfile": "dnOsuCc", "readarray": "dnOsuCc", "getopts": ""}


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
