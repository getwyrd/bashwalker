"""bashwalker's walker: a bash command line in, proven facts per simple command out.

It parses a command with the pinned tree-sitter-bash and walks the tree with one handler
per named node kind of the pinned grammar (``HANDLERS``). Each simple command becomes an
``Invocation``: its words, assignments, redirects and where its stdin comes from. What a
command is *allowed* to do is the caller's policy; this package only says what it *is*.

One principle runs through this package: **nothing is proven until it is proven**. Every
fact it records (the tree is right, a node was walked, a word is literal, stdin comes from
X) starts as not proven, and becomes proven only through the short lists of forms below.
Anything else is reported as the worst case.

The rules are numbered as in nl-shell's ``policy-gate/v1`` spec, where this walker comes
from. Rule 4 there (which redirects are safe) is policy and stays with the caller; this
package records the redirect facts that rule needs.

The facts are for one line run on its own in a new, non-interactive shell with no startup
files and a clean environment (architecture section 3.2); in an interactive shell, or one
that has already run other lines, they do not hold.

- Rule 1 (``untrusted_features``): the tree is trusted only with no ``ERROR`` or
  ``MISSING`` node and none of the features tree-sitter-bash reads differently from bash.
- Rule 2 (``walk``): every named node is visited exactly once, and every ``command``,
  ``declaration_command`` and ``unset_command`` gives exactly one invocation. Both are
  checked against the tree on every walk; a miss is a ``ParseRefused``.
- Rule 3 (``Stdin``, ``lex_word``, ``word_parts``): stdin sources, the literal flag and a
  word's literal parts are proven only through the forms listed there; anything else is
  ``unknown`` / not literal / unresolved.
- Rule 5 (``Limits``): input over ``max_input_bytes`` is refused before it is parsed, and
  the walk has a total-work budget (``max_work`` nodes, ``max_depth`` levels).

This module holds ``walk()``. The rest is in modules that import only from the ones before
them: ``reasons``, ``bash_data``, ``facts``, ``words``, ``grammar``, ``checks``,
``arithmetic``, ``trust``, ``continuations``, ``walker``. The public API is what
``bashwalker`` itself exports. The other names without a leading underscore stay importable
from here, as they were when this was the only module, but may change.
"""

from __future__ import annotations

from dataclasses import replace

import tree_sitter

from bashwalker import reasons
from bashwalker.arithmetic import _unproven_arithmetic
from bashwalker.bash_data import (
    BUILTIN_PREFIXES,
    CODE_LATER,
    CODE_OPTIONS,
    CODE_VARIABLES,
    DECLARATION_BUILTINS,
    FD_VARIABLES,
    MODE_VARIABLES,
    NAMEREF_BUILTINS,
    SHELL_RUNNERS,
)
from bashwalker.checks import (
    UNREADABLE,
    _NAMES_CODE_VARIABLE,
    _NAMES_FD_VARIABLE,
    _NAMES_MODE_VARIABLE,
    _PATTERN_ROLES,
    _assigns_after_time,
    _changes_line_reading,
    _defines_alias,
    _is_coproc,
    _may_make_nameref,
    _may_set_nocasematch,
    _may_write,
    _prefix_option_unread,
    _rebinds_names,
    _reserved_command,
    _runs_unseen_code,
    _sets_hash_path,
    _unseen_code_runs_first,
    _unsets_subscript,
    command_head,
    may_rewire_stdin,
)
from bashwalker.continuations import _normalized, _words_as_read
from bashwalker.facts import (
    DEFAULT_LIMITS,
    MAX_DEPTH,
    MAX_INPUT_BYTES,
    MAX_PARSE_SECONDS,
    MAX_WORK,
    PIPE,
    TERMINAL,
    UNKNOWN,
    Assignment,
    ConstructWord,
    Invocation,
    Limits,
    ParseRefused,
    Redirect,
    Stdin,
    Walk,
    Word,
    WordPart,
)
from bashwalker.grammar import (
    ERROR_KIND,
    INPUT_OPERATORS,
    LANGUAGE,
    LOW_FD,
    REDIRECT_KINDS,
    REDIRECT_OPERATORS,
    SIMPLE_KINDS,
    _Scan,
    named_kinds,
    parse_source,
)
from bashwalker.reasons import UNPROVEN_ARITHMETIC, UNREAD_EXPANSION, UNREMOVED
from bashwalker.trust import _untrusted_features, untrusted_features
from bashwalker.walker import (
    HANDLERS,
    INDIRECT,
    NO_DESCRIPTOR_OPERATORS,
    Ctx,
    Handler,
    Shell,
    Walker,
    _check_walk,
    _forget_changed_stdin,
)
from bashwalker.words import _holds_substitution_text, lex_word, make_word, word_parts


def _refuse_deep(tree: tree_sitter.Tree, max_depth: int, scan: _Scan) -> None:
    """Raise ``ParseRefused`` when named nodes nest deeper than ``max_depth``, in one pass.
    The walk visits every named node of the tree it walks at this depth or a greater one, so
    for that tree this refuses nothing the walk would accept. The tree as written is checked
    too, since it is scanned as well: it can be deeper than the tree with the continuations
    removed (`a\\<newline>b=1`), and the line is then refused."""
    stack = [(tree.root_node, 0)]
    while stack:
        node, depth = stack.pop()
        scan.spend()
        if depth > max_depth:
            raise ParseRefused("nesting too deep")
        stack.extend((child, depth + 1) for child in node.named_children)


# What one command can do that makes the tree untrusted, judged on its ``Invocation``.
_COMMAND_CHECKS = (
    (_assigns_after_time, reasons.ASSIGNMENT_AFTER_TIME),
    (_prefix_option_unread, reasons.PREFIX_OPTION),
    (_may_make_nameref, reasons.NAMEREF),
    (_sets_hash_path, reasons.HASH_PATH),
    (_defines_alias, reasons.ALIAS),
    (_unsets_subscript, reasons.UNSET_SUBSCRIPT),
    (_is_coproc, reasons.COPROC),
)


def walk(source: str, limits: Limits = DEFAULT_LIMITS) -> Walk:
    """Parse and walk ``source``. Raises ``ParseRefused`` when a fact cannot be proven
    (Rule 2) or a limit is exceeded (Rule 5); the size cap is checked before parsing."""
    refused = ParseRefused(f"input over {limits.max_input_bytes // 1024} KiB")
    # Every character is at least one byte: refuse an oversized string before encoding
    # it, so a huge input costs no allocation.
    if len(source) > limits.max_input_bytes:
        raise refused
    data = source.encode("utf-8", "surrogatepass")
    if len(data) > limits.max_input_bytes:
        raise refused
    tree = parse_source(data, limits.max_parse_seconds)
    scan = _Scan(len(data))
    # Before any scan of the tree: the scans run outside the work budget, and several do
    # work at each level for all that is inside it (#173).
    _refuse_deep(tree, limits.max_depth, scan)
    # The scan runs on the line as written on every path, so removing continuations never
    # drops a reason (proposal 0002).
    found = _untrusted_features(tree, data, scan)
    normalized = _normalized(tree, data, limits.max_parse_seconds, scan)
    if isinstance(normalized, tuple):
        tree, text, removed = normalized
        _refuse_deep(tree, limits.max_depth, scan)
        found += tuple(r for r in _untrusted_features(tree, text, scan) if r not in found)
        layer = Walk(untrusted=found)
        walker = Walker(text, layer, limits, scan, written=data, removed=removed)
    else:
        if normalized == reasons.UNREMOVED and reasons.UNREMOVED not in found:
            found += (reasons.UNREMOVED,)
        layer = Walk(untrusted=found)
        walker = Walker(data, layer, limits, scan)
    walker.visit(tree.root_node, Ctx(stdin=TERMINAL, shell=walker.new_shell(None)), 0)
    _check_walk(tree, walker)
    for check, reason in _COMMAND_CHECKS:
        if any(map(check, layer.invocations)):
            walker.note_untrusted(reason)
    # In a line walked as written, bash joins what a continuation splits
    # (`OPT\<newline>IND=$X`) into a name the arithmetic checks would match, so they cannot
    # rule it out. With the continuations removed they read the joined text, also of a
    # command's words, whose source the walk reports as written (#241).
    joined = isinstance(normalized, tuple)
    if (
        (reasons.BACKSLASH_NEWLINE in layer.untrusted and not joined)
        or walker.regrouped
        or _unproven_arithmetic(
            tree.root_node, walker.source,
            map(_words_as_read, layer.invocations) if joined else layer.invocations, scan,
        )
    ):
        walker.note_untrusted(reasons.UNPROVEN_ARITHMETIC)
    if any(_holds_substitution_text(a.value) for a in layer.assignments):
        # A quoted value that spells a substitution: bash may evaluate it later, also
        # once pieces are joined (`x='a['; x+='$(id)]'; : $((x))`).
        walker.note_untrusted(reasons.ASSIGNED_SUBSTITUTION)
    if any(a.name in CODE_VARIABLES for a in layer.assignments) or _may_write(
        layer, _NAMES_CODE_VARIABLE
    ):
        # bash runs these variables' values as code later (`PS4='$(id)'; set -x; :`),
        # however they are set (`printf -v PS4`, `read PS4`, `declare`); the walker sees
        # no command for it.
        walker.note_untrusted(reasons.CODE_VARIABLE_SET)
    if (
        any(a.name in MODE_VARIABLES for a in layer.assignments)
        or _may_write(layer, _NAMES_MODE_VARIABLE)
        # `{POSIXLY_CORRECT}>/dev/null` assigns the descriptor number to the name.
        or any(
            r.descriptor is not None
            and _NAMES_MODE_VARIABLE.match(r.descriptor.strip("{}"))
            for r in layer.redirects
        )
        or any(_changes_line_reading(i) for i in layer.invocations)
    ):
        # History expansion, POSIX mode, `keyword` and `interactive_comments` change how
        # bash reads and runs the commands after the one that sets them (`set -H` on one
        # line, `!!` on the next); the facts assume them at their defaults (§3.2).
        walker.note_untrusted(reasons.READING_OPTION_SET)
    elif _unseen_code_runs_first(layer.invocations, walker.spans):
        # Code the walker does not see (`eval 'set -o posix'`, a trap, a sourced file, a
        # command word it cannot read) may set one of those options before the others run.
        walker.note_untrusted(reasons.UNSEEN_CODE)
    if (
        any(a.name in FD_VARIABLES for a in layer.assignments)
        or _may_write(layer, _NAMES_FD_VARIABLE)
        or any(
            r.descriptor is not None and _NAMES_FD_VARIABLE.match(r.descriptor.strip("{}"))
            for r in layer.redirects
        )
    ):
        # Any write or `unset` (`unset BASH_XTRACEFD`, `read BASH_XTRACEFD`,
        # `{BASH_XTRACEFD}>f`) may close a descriptor, stdin included, that the facts
        # still report as open.
        walker.note_untrusted(reasons.XTRACEFD_SET)
    if any(_rebinds_names(i) for i in layer.invocations):
        # `enable -n command` makes a later `command x` run a `command` program from PATH,
        # like `hash -p`.
        walker.note_untrusted(reasons.ENABLE)
    if any(
        i.kind == "command" and not i.assignments and i.words and i.words[0].source == "]]"
        and i.time_reserved  # after a leading redirect (`</x ]]`) it is a command name
        for i in layer.invocations
    ):
        # bash reads an unquoted `]]` in command position as the reserved word, so
        # `true && ]]` is a syntax error; the grammar takes it for a command name (#82).
        walker.note_untrusted(reasons.CLOSE_AS_COMMAND)
    if any(i.kind == "command" and _reserved_command(i) for i in layer.invocations):
        # `! ! git push`, `time ! git push`, `time if a; then b; fi`: the grammar takes the
        # reserved word for the command and the real command for its arguments (#167).
        walker.note_untrusted(reasons.RESERVED_WORD_COMMAND)
    if any(_may_set_nocasematch(i) for i in layer.invocations):
        # With nocasematch a pattern matches its text in any case (`[[ A == "a" ]]`). It
        # changes no other fact, so the tree stays trusted (ADR-0010 covers reading).
        layer.construct_words = [
            replace(c, word=replace(c.word, literal=False)) if c.role in _PATTERN_ROLES else c
            for c in layer.construct_words
        ]
    if walker.operands:
        # Words after a redirect target with no simple command to take them
        # (`{ cat; } <a b`, a syntax error in bash): the tree is not bash's.
        walker.note_untrusted(reasons.WORDS_WITHOUT_COMMAND)
    if layer.untrusted:
        # No stdin fact from a tree the walker does not trust.
        layer.invocations = [replace(i, stdin=UNKNOWN) for i in layer.invocations]
    elif any(_runs_unseen_code(i) for i in layer.invocations) or any(
        s.in_function and s.changed_from is not None for s in walker.shells
    ):
        # Code the walker does not see (`eval`, a trap, `"$cmd"`), or an `exec` (or `3<&0-`) in a
        # function body, which takes effect wherever the function is called, may change the shell's
        # own stdin before any command: none is proven.
        layer.invocations = [replace(i, stdin=UNKNOWN) for i in layer.invocations]
    else:
        _forget_changed_stdin(walker)
    layer.work = walker.work
    return layer
