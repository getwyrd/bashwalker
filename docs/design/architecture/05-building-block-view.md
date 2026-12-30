---
created: 13.11.2026 02:25
type: architecture
status: living
tags:
  - architecture
---
# 5. Building block view

> Living document. The components and what each is responsible for. Open questions are marked **[OPEN]** inline.

## 5.1 Components

The package is `src/bashwalker/`. `__init__.py` exports the public API. The walker is split
into modules, each of which imports only from the ones above it in this table
(`test_modules_import_only_from_the_ones_before_them`):

| Module | Contents |
|---|---|
| `reasons` | Why a tree is untrusted: one constant for each text in `Walk.untrusted` |
| `bash_data` | What the walker knows about bash itself, as data: builtins, options, variables, operators, limits. The file to check when a bash release is added |
| `facts` | The fact types, `Limits`, `ParseRefused` |
| `words` | `lex_word()`, `word_parts()` and the other scanners that read a word's text, all on one reader of bash's quoting (§8.3); no tree-sitter import |
| `grammar` | The pinned grammar, `parse_source()`, the node kinds, helpers that read a node |
| `checks` | What a command's words mean: `command_head()`, `may_rewire_stdin()`, the `set`, `shopt` and `enable` rules, which variables a builtin writes |
| `arithmetic` | Rule 1 for run-time values in arithmetic |
| `trust` | `untrusted_features()`, the parse-level part of Rule 1 |
| `continuations` | Removing line continuations before the parse, and the offsets back |
| `walker` | Rule 2: `Walker`, the handlers, redirects, `[ ]` and `[[ ]]` tests, and the stdin facts of Rule 3 |
| `core` | `walk()` |

Only what `bashwalker` exports is public. `core` also keeps the other names without a
leading underscore importable, such as `DECLARATION_BUILTINS`, `SHELL_RUNNERS` and
`CODE_LATER`, because callers used them when it was the only module (#184). They are not
part of the API and may change.

```mermaid
graph TB
    caller(["Caller"])
    subgraph core["bashwalker"]
        walk["walk()<br/>size cap, then orchestration"]
        parse["parse_source()<br/>pinned grammar"]
        rule1["untrusted_features()<br/>Rule 1: grammar disagreements"]
        cont["_normalized()<br/>line continuations removed, offset map"]
        walker["Walker + HANDLERS<br/>Rule 2: one handler per node kind"]
        lex["lex_word() / make_word() / word_parts()<br/>Rule 3: literal flag and word parts"]
        arith["_unproven_arithmetic()<br/>Rule 1: run-time values in arithmetic"]
        facts["Facts<br/>Walk, Invocation, Word, WordPart, ConstructWord,<br/>Assignment, Redirect, Stdin, Limits, ParseRefused"]
        helpers["command_head(), may_rewire_stdin()"]
    end
    ts["tree-sitter-bash"]

    caller --> walk
    walk --> parse --> ts
    walk --> rule1
    walk --> cont
    cont -->|"second parse"| parse
    walk --> walker
    walker --> lex
    walk --> arith
    walker --> facts
    caller --> helpers --> facts
```

| Component | Responsibility | Safety-critical |
|---|---|---|
| `walk()` | Refuses oversized input before parsing; runs the rules in order; applies the checks that need the whole walk (a variable bash runs as code, assigned text holding a substitution, no stdin fact from an untrusted tree) | Yes |
| `parse_source()` | The one entry point to the pinned grammar | Yes |
| `untrusted_features()` | Rule 1, the parse-level part: `ERROR` and `MISSING` nodes and forms the grammar reads differently from bash (§14.5). Checks that need the walk (operands, arithmetic, `coproc`, variables bash runs as code) are added by the walker and `walk()`, so its empty result is not a trust verdict (§3.2, §8.1) | Yes |
| `_normalized()` | Removes the line continuations bash removes, before the walk (#118, §6.1): gives the joined text, its tree from a second parse, and where the removed pairs were, from which the `Walker` maps spelling and offsets back to the line as written. Where a tree keeps a continuation or cannot show what bash keeps, the line is walked as written | Yes |
| `Walker`, `HANDLERS`, `_check_walk()` | Rule 2: visits every named node once; builds one `Invocation` per simple command, and one `ConstructWord` per word of a `for` list, `case`, `[[ … ]]`, array assignment or here-doc body (#58); refuses when a node or command is missed or a budget runs out | Yes |
| `lex_word()`, `make_word()` | Rule 3: quote removal as bash does it; a word is literal only with no expansion, glob, brace, tilde or decoding | Yes |
| `word_parts()` | Rule 3: splits a word as written into its literal fragments and unresolved parts, in order, for `Word.parts` (§8.3) | Yes |
| `Stdin` and the stdin logic in `Walker` | Rule 3: stdin is `terminal`, `pipe` or `literal` only for the listed forms, else `unknown` | Yes |
| `_unproven_arithmetic()` | Rule 1 for arithmetic: untrusted unless every arithmetic context holds literal numbers (#12). What a command's words mean (`let`, `test`, `read x`) is judged on the walker's `Invocation`s, the rest on the tree (#190) | Yes |
| `command_head()`, `may_rewire_stdin()` | The command that runs after `command`, `builtin` and `time` prefixes; whether a command can change the shell's own stdin | Yes |
| Fact types | `Invocation`, `Word`, `WordPart`, `ConstructWord`, `Assignment`, `Redirect`, `Stdin` and `Limits` are frozen dataclasses; `Walk` is a plain dataclass whose lists the walk fills. No behaviour | No, but their meaning is the API |

## 5.2 Build-time components

None of these ship in the package:

| Component | Purpose |
|---|---|
| `tests/test_core.py` | Unit and abuse-case tests for every rule (§14.6). Covers the arithmetic cases that run in bash (`ARITHMETIC_SINKS`) and the cases flagged even though they are safe (`ARITHMETIC_UNPROVEN`). |
| `tests/test_differential.py`, `tests/oracle.py`, `tests/differential/known.toml` | The differential test: generated lines checked against `bash -n`, shfmt and bash's own reprint in bubblewrap (§8.5) |
| `fuzz/`, `tests/invariants.py` | The Atheris fuzz target for `walk()`, and the checks it makes on any text: only `ParseRefused`, with a fixed text; bounded time; facts that fit together (#196) |
| `scripts/build_bash.py` | Builds bash 5.1–5.3 from source for the differential job |
| `scripts/repo-settings.py` | Checks and applies the repository's GitHub settings and branch protection |
| `.github/triage/` | The issue triage bot (ADR-0005) |
| `.pre-commit-config.yaml`, `.secret-guard/` | Refuses to commit machine-local Claude Code settings and secrets (§14.8) |
