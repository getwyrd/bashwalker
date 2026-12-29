"""What the walker knows about bash itself: its builtins, options, variables, operators and
limits, as data. The rules that use it are in the other modules.

When a bash release is added or dropped, this is the file to check (proposal 0001, #27).
Each group says how it was checked. ``test_bash_data_matches_the_bash_that_runs`` compares
the groups marked "tested" with the bash of the differential job (5.1, 5.2 and 5.3).
"""

from __future__ import annotations

# --- Builtins and reserved words -----------------------------------------------------

# Every builtin of bash 5.1-5.3 (`compgen -b`, tested), and those of them that write no
# variable their operands name. One that is in neither place is taken for a program, so a bash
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
# Every reserved word of bash 5.1-5.3 (`compgen -k`, tested). The grammar leaves some of them
# as the command word (`! ! read x`, `time ! read x`).
_RESERVED_WORDS = frozenset(
    ("!", "[[", "]]", "{", "}", "case", "coproc", "do", "done", "elif", "else", "esac", "fi",
     "for", "function", "if", "in", "select", "then", "time", "until", "while")
)
# The reserved words bash knows where a command starts, but `time`, which the walker reads.
# `in` is one only inside `for`, `select` and `case`.
_COMMAND_KEYWORDS = frozenset(
    ("!", "[[", "]]", "{", "}", "case", "coproc", "do", "done", "elif", "else", "esac", "fi",
     "for", "function", "if", "select", "then", "until", "while")
)
# From here to the end of the group: written by hand, no test compares them with bash.
DECLARATION_BUILTINS = ("declare", "typeset", "local", "export", "readonly")
NAMEREF_BUILTINS = ("declare", "typeset", "local")  # `-n` makes a nameref (export -n does not)
BUILTIN_PREFIXES = ("command", "builtin")
# Builtins that run shell code the walker does not see.
SHELL_RUNNERS = ("eval", "source", ".", "fc")  # `fc` re-runs history lines
# Builtins that install code to run later, which the walker does not see (`trap '…' DEBUG`
# runs before every later command).
CODE_LATER = ("trap", "alias")  # an alias runs its text where it is used
# Builtins that take shell code in an option, by the option letters that do.
# `enable -f` loads a shared object into the shell: native code the walker does not see.
CODE_OPTIONS = {
    "mapfile": "C", "readarray": "C", "complete": "CF", "compgen": "CF", "bind": "x", "enable": "f",
    "jobs": "x",  # `jobs -x cmd` runs cmd in the current shell
}
_ENABLE_LISTING = frozenset("apsn")  # with no name, these only list builtins

# --- Builtins that write variables they are given ------------------------------------
#
# Written by hand, no test compares them with bash. `wait -p` is new in 5.1.
_VARIABLE_WRITERS = ("read", "printf", "mapfile", "readarray", "getopts", "wait")
# The options whose argument is a name to write.
_DESTINATION_OPTIONS = {"read": "a", "printf": "v", "wait": "p", "mapfile": "", "readarray": "", "getopts": ""}
# The operands that are names to write: all, none, or the one at that index.
_DESTINATION_OPERANDS = {"read": "all", "printf": None, "wait": None, "mapfile": 0, "readarray": 0, "getopts": 1}
# The options whose argument is data.
_DATA_OPTIONS = {"read": "dinNptu", "printf": "", "wait": "", "mapfile": "dnOsuCc", "readarray": "dnOsuCc", "getopts": ""}
# The writers whose options take data: an argument that gives no word, or several, moves
# the words after it. In the others only words that must be literal come before a name.
_SHIFTED_BY_AN_ARGUMENT = ("read", "mapfile", "readarray")

# --- Variables -----------------------------------------------------------------------

# bash's own integer variables: an assignment to one evaluates the value as arithmetic
# (tested: none is missing). `SRANDOM` is new in 5.1; some are integers only once they are set.
_BASH_INTEGERS = frozenset(
    ("RANDOM", "SRANDOM", "LINENO", "SECONDS", "EPOCHSECONDS", "BASHPID", "PPID", "UID", "EUID",
     "BASH_SUBSHELL", "OPTIND", "MAILCHECK", "HISTCMD")
)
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
# Variables whose write or `unset` changes the shell's own descriptors: unsetting
# BASH_XTRACEFD closes the descriptor it names, also 0 (`BASH_XTRACEFD=0; unset
# BASH_XTRACEFD; read x` reads from a closed stdin).
FD_VARIABLES = ("BASH_XTRACEFD",)

# --- Options that change how bash reads the line -------------------------------------
#
# The facts assume history expansion off, POSIX mode off, `keyword` off and
# `interactive_comments` on (architecture §3.2). A line that changes one of them makes
# bash read or run its later commands differently (`set -H` then `!!` on the next line;
# `set -o posix` then `time -p cmd`; `set -k` then `echo a=b`). Only the options below are
# trusted, by direction; any other, or one the walker cannot read, makes the tree untrusted.
#
# Tested: every name is one some bash of 5.1-5.3 has, and every other one it has is known to
# be left out. `globskipdots`, `noexpand_translation`, `patsub_replacement` and
# `varredir_close` are new in 5.2; `array_expand_once` and `bash_source_fullpath`, new in
# 5.3, are left out.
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

# --- Tests, redirects and expansions --------------------------------------------------

# What bash reads as an operator in `[[ … ]]`, by its text (bash 5.3's `test_unop`,
# `test_binop` and `=~`; the unary ones are tested, and the same in 5.1 and 5.2). A word is
# one only where bash's grammar expects an operator: `-foo` and `-nt` are operands in
# `[[ -nt ]]` and `[[ -foo -nt bar ]]` (#74).
_TEST_UNARY = frozenset("-" + c for c in "abcdefghknoprstuvwxzGLNORS")
_TEST_BINARY = frozenset(("-nt", "-ot", "-ef", "-eq", "-ne", "-lt", "-le", "-gt", "-ge",
                          "==", "=", "!=", "=~"))
# Those that evaluate both sides as arithmetic.
_ARITHMETIC_TESTS = ("-eq", "-ne", "-lt", "-le", "-gt", "-ge")
# INT_MAX: bash reads a larger number before a redirect as a word, not as a descriptor (#82,
# tested). As digits, since `int()` refuses a string of more than 4,300 of them, which fits
# in the input cap.
_MAX_DESCRIPTOR = "2147483647"
# What follows `${` in the command substitutions `${ cmd; }` and `${| cmd; }`, new in 5.3.
_BRACE_SUBSTITUTION_STARTS = (" ", "\t", "\n", "|")
