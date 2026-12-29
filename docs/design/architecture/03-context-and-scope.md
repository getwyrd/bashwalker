---
created: 13.11.2026 02:25
type: architecture
status: living
tags:
  - architecture
---
# 3. Context and scope

> Living document. The system from outside. Open questions are marked **[OPEN]** inline.

## 3.1 System context

The C4 source is [`diagrams/c4-context.mermaid`](diagrams/c4-context.mermaid).

```mermaid
graph LR
    author(["Line author<br/>model, agent or person"])
    caller["Caller<br/>e.g. a shell's policy gate,<br/>an agent's command guard"]
    bw["bashwalker<br/>walk(line) → Walk"]
    ts["tree-sitter 0.27.0 +<br/>tree-sitter-bash 0.25.1<br/>(pinned)"]
    bash["bash<br/>(run by the caller)"]
    oracles["bash 5.1–5.3, shfmt, bubblewrap<br/>(tests only)"]

    author -->|"command line"| caller
    caller -->|"line"| bw
    bw -->|"source bytes"| ts
    ts -->|"syntax tree"| bw
    bw -->|"facts, or ParseRefused"| caller
    caller -->|"allowed lines"| bash
    oracles -. "differential test" .-> bw
```

## 3.2 External interfaces

| Interface | Direction | Trust |
|---|---|---|
| `walk(line, limits)` | caller → bashwalker | The line is untrusted: every byte may come from an adversary (§14.2). The limits are the caller's. |
| `Walk`, `Invocation` and the other fact types | bashwalker → caller | A proven fact holds for bash, given the preconditions below, which the caller guarantees. A worst-case fact (untrusted tree, non-literal word, `unknown` stdin) must be treated as the worst case for the caller's rules. |
| `ParseRefused` | bashwalker → caller | Fixed text that never quotes the input. The caller treats it as "cannot judge". |
| `command_head`, `may_rewire_stdin` | bashwalker → caller | Read the facts of a `Walk`'s invocations, with the same guarantees. |
| `lex_word`, `make_word`, `untrusted_features`, `parse_source` | bashwalker → caller | Low-level parts of the walk with narrower contracts. `parse_source` limits only the time of the parse (0.5 s of CPU time unless the caller gives another limit) and applies no trust rules; `untrusted_features` lacks the checks that need the whole walk (arithmetic, variables bash runs as code). Only `walk()` gives the full guarantee. |
| tree-sitter and tree-sitter-bash | bashwalker → library | Trusted at the exact pin. A grammar release is reviewed before the pin moves (§14.3). |
| bash, shfmt, bubblewrap | test → tools | Oracles in the differential test only, never at run time. |

### Preconditions for the facts

This list is the one full statement of the preconditions. The other documents link here.

**A new shell for each line.** The facts hold for a line run on its own in a shell the caller
starts for it:

```bash
env -i VAR=… bash --norc --noprofile -c "$line"
```

- **The build:** a bash built without `--enable-strict-posix-default`, in a supported version
  (§1.5).
- **The start:** no other option flags, and not started as `sh`.
- **The locale:** messages in the C locale (`LC_ALL` unset or `C`, and `LC_MESSAGES=C`), so
  that `$"…"` is not translated.
- **The environment** holds none of these:
  - a variable bash runs as code or reads as options: `PS0`–`PS4`, `PROMPT_COMMAND`,
    `BASH_ENV`, `ENV`, `MAILPATH`, `FCEDIT`, `EDITOR`, `BASHOPTS`, `SHELLOPTS`,
    `POSIXLY_CORRECT`, `BASH_COMPAT`, `histchars`, `BASH_XTRACEFD`;
  - an exported function (`BASH_FUNC_…`).

Such a shell has history expansion, POSIX mode, `keyword` and alias expansion off,
`interactive_comments` on, every other option at bash's default, and no function, alias or
trap.

**What this leaves out:**
- **A shell that has already run another line.** It carries that line's state into the next
  (functions, aliases, options, traps, `exec` redirections, variables, the working
  directory), which the next walk does not see.
- **An interactive shell with startup files.** History expansion rewrites `!` before bash
  parses the line, POSIX mode parses some forms such as `time -p` differently, `keyword` makes
  `a=b` after the command name an assignment, and without `interactive_comments` an
  interactive shell runs text after `#`.

From 0.1.2 a line that changes one of these settings itself makes the tree untrusted
(ADR-0010).

**`terminal` stdin** means the stdin the caller gave that bash, which is a pipe or a file if
the caller runs it so.

## 3.3 Out of context

bashwalker never:
- starts bash or any other process;
- reads the environment, the filesystem or the caller's shell;
- touches the network;
- writes a log.

Redirect targets, paths and variable names are reported as text. Resolving them at run time
is up to the caller.
