---
created: 13.11.2026 02:25
type: architecture
status: living
tags:
  - architecture
---
# 6. Runtime view

> Living document. How the components work together on the important paths. Open questions are marked **[OPEN]** inline.

## 6.1 The main path

A caller checks one command line before it runs.

```mermaid
sequenceDiagram
    participant C as Caller
    participant W as walk()
    participant G as tree-sitter-bash
    participant R1 as untrusted_features
    participant V as Walker
    C->>W: walk(line)
    W->>W: size cap (before encoding, then on the bytes)
    W->>G: parse_source(bytes)
    G-->>W: tree
    W->>R1: features the grammar may misread (on the line as written)
    R1-->>W: untrusted reasons (maybe none)
    opt the line has line continuations bash removes, and the tree shows all of them
        W->>W: remove them (offset map), as bash's reader does
        W->>G: parse_source(joined bytes)
        G-->>W: tree of the joined line
        W->>R1: features of the joined tree (added, never removed)
    end
    W->>V: visit(root): reads the joined text, publishes the spelling as written
    V-->>W: invocations, assignments, redirects
    W->>W: _check_walk: every node visited, one invocation per simple command
    W->>W: whole-line checks: arithmetic, code variables, substitution text
    W->>W: untrusted tree, unseen code or after an exec that changes it → stdin unknown
    W-->>C: Walk
    C->>C: apply its own policy to the facts
```

The caller reads `walked.untrusted` first. An empty tuple means the tree is trusted and the
facts hold. An assignment's `standalone` role means it may stay in the shell: it is also
reported for an assignment before command words that may all expand to nothing
(`PATH=x $(true)`, where bash runs no command), and `prefix` only when a literal word proves
a command runs. Otherwise the caller treats the whole line
as the worst case for its rules. For example, an interactive shell asks for confirmation, and an agent's guard blocks.

Line continuations (proposal 0002, #118): bash removes an unquoted backslash-newline before
it splits words, so the walker does too, then parses the joined line and walks that tree.
It reads meaning from the joined text (a descriptor's digits) and publishes words,
displays and offsets as written, through an offset map. A continuation in a span the
first tree keeps (single quotes, a comment, a here-doc), or where no tree shows what bash
keeps (a `=~` regex, a backtick substitution, a line `_kept_quotes` flags), makes the
walker walk the line as written instead; in the second case it adds the reason
"backslash-newline the walker could not remove". Every line with a continuation stays
untrusted. A line walked as written also gets the arithmetic reason, since a continuation may
split a name the arithmetic checks look for; in a joined line those checks read the joined
text and decide as in any other line (#241).

## 6.2 Other important paths

- **Refusal.** These raise `ParseRefused` with fixed text:
  - input over `max_input_bytes`, checked before parsing;
  - a parse over `max_parse_seconds` of CPU time;
  - a walk over `max_work` nodes or `max_depth` levels;
  - scans of the tree outside the walk over 64 nodes per byte of the line;
  - a node the walk did not visit;
  - a word the grammar cut inside a character, which only a lone surrogate or a NUL near one
    is known to cause (#214);
  - a simple command without exactly one invocation.

  The caller can't judge the line and must not run it unchecked.
- **Untrusted tree.** The walk still returns its facts, but every invocation's stdin is
  `unknown`, and the caller must not rely on any fact that would allow a command.
- **A command that may change the shell's own stdin.** `may_rewire_stdin` covers:
  - `exec` with a redirect that may touch descriptor 0 (`exec 2>/dev/null` does not);
  - `eval`, `source`, `.`, `fc`, `trap` and `alias`;
  - a builtin with a code option (`mapfile`/`readarray -C`, `complete`/`compgen -C`/`-F`,
    `bind -x`, `enable -f`, `jobs -x`);
  - a non-literal command word.

  After `exec`, the stdin of every later command of the same shell environment is `unknown`,
  unless a pipe or its own here-doc or here-string gives it one (#202). What `exec` does in a
  subshell (`( … )`, a pipeline stage, a substitution, a command run with `&`) ends with it.
  In a loop the commands before it count too, and an `exec` in a function body makes every
  invocation's stdin `unknown`, because the function may be called anywhere. So does any of
  the other forms: code the walker can't see may run `exec` before any command. A redirect
  that moves descriptor 0 away on any command (`: 3<&0-`) counts like such an `exec`.
- **Code bashwalker cannot see.** `eval`, `source`, `.`, `fc`, `trap`, `alias` and a
  non-literal command word are reported as commands, not as what they will run
  (`SHELL_RUNNERS`, `CODE_LATER`). A caller that must know treats them as opaque (§14.8).
- **Prefixes.** `command_head()` looks through `command`, `builtin`, and the reserved
  `time` with its options and assignments. It returns the word that runs, or `None` for
  `command -v`. A prefix option it can't read gives the non-literal word as the head, which
  is the worst case.
