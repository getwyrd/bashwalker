---
created: 13.12.2026 04:00
type: proposal
status: draft
author: Eduard Ralph
tracking-issue: 118
supersedes:
tags:
  - proposal
  - walker
---
# Proposal: Remove line continuations before parsing, as bash does

## Motivation

bash removes an unquoted backslash-newline before it splits a line into words. tree-sitter-bash
does not, so a line continuation splits whatever the grammar treats as a separate field: a word
(`al\<newline>pha`), a declaration operand, a prefix assignment and its command name, a
here-string target and the next argument, a declaration keyword and the next word, a redirect
descriptor and its operator.

#55 (PR #112) rejoins those after the parse, one field boundary at a time:
- `_touch` and the word groups in `_simple`;
- the descriptor scan in `adjacent_token`;
- the `$`-quote lookahead in `lex_word`;
- the declaration rebuild (`slice_of`, `value_at`, `_rejoined_operand`);
- the cross-field `tails` and `late_prefix`.

Its local review needed 13 rounds, each finding the next boundary. Eight follow-ups of this
class are open (#103, #105, #108, #110, #113, #114, #115, #116).

Under the contract of #117, any line with a continuation is untrusted ("backslash-newline"), so
its facts are best-effort. Better facts on those lines alone would be a precision gain (P3). Two
things make the change worth more than that:

1. **The rejoining code also runs on trusted lines.** `_touch` joins pieces that only touch, so
   the cross-field code fires without any continuation. `A=(x)y Aé=1 printf ok` is trusted, and
   the walk drops `Aé=1`, which bash runs as the command (#113, P1). `A=(x)y > /dev/null printf
   ok` loses its command name (#114).
2. **Each fix for this class adds heuristic code that later reviews find bugs in.** Removing
   the class removes that code.

## Design

Normalize the line the way bash's reader does, then parse and walk the result.

1. **First parse** of the line as written (as today). From its tree, take the spans where a
   backslash-newline is text, not a continuation. Tested on bash 5.3.9:

   | Where | bash |
   |---|---|
   | unquoted, in `"…"`, in an unquoted here-doc body, in `` `…` ``, `$(…)`, `$((…))`, `${…}`, a `=~` regex | removes it |
   | in `'…'` and in `$'…'` (not decoded either) | keeps it |
   | in a quoted here-doc body | keeps it |
   | in a comment | keeps it; the newline still ends the comment |
   | `\\<newline>` (an escaped backslash) | no continuation |

   The masks `untrusted_features` builds today (`single`, comments, quoted here-doc bodies)
   are these spans.
2. **Normalize:** delete every `\<newline>` outside those spans and not escaped, in one pass. Keep
   a sorted list of the removed positions as the offset map.
3. **Second parse** of the normalized text, and the walk on that tree. Every byte offset the
   walk reports, and every source slice it takes (`Word.source`, `Redirect.display`,
   `Redirect.start`, construct words), is mapped back through the offset map. So the facts
   show the line as written (`al\<newline>pha`), and their text is what bash reads
   (`alpha`).
4. **Trust stays as now:** a line with a continuation is untrusted ("backslash-newline"), and
   a word that held one stays non-literal.
5. **Remove the rejoining code** #112 added, keeping its tests, which must pass unchanged.

Rule 5: the normalization and the mapping are linear. The second parse runs only when the line
has a continuation outside the kept spans; it parses at most the same number of bytes again.
The work budget counts walk nodes, as now; the extra parse, like the first, is not charged
(§8.4).

## Alternatives considered

- **Keep rejoining after the parse** (today). Every grammar field is a boundary a continuation
  can cross. The code grows with each one found, and it is where the newest bugs are, some of
  them on trusted lines.
- **Restrict the rejoining to real continuations.** Make the cross-field code join only pieces
  separated by `\<newline>`, not pieces that touch. This is a small fix for #113 and #114. It
  keeps the rest of the class open, and every new boundary still needs its own code.
  Worth doing first, as the bug fix for #113, whichever way this proposal goes.
- **Refuse any line with a continuation** (`ParseRefused`). Simple, but callers lose the facts
  of common multi-line commands written with `\`, which they can show in a confirmation today.
- **Patch the grammar.** tree-sitter-bash's scanner would need bash's reader semantics. That
  forks the pinned grammar (ADR-0006).

## Graduation criteria

- The #55 tests pass unchanged on the normalized path. So do the differential test and the
  existing linearity tests.
- The open follow-ups of this class (#103, #105, #108, #110, #113–#116) each get a test, and
  are closed or shown not to apply.
- The joining code listed under Motivation is gone.
- A linearity test for a line of many continuations.

## Security impact

The input that reaches the grammar changes: the second parse sees text with continuations
removed. The trust decision does not change (a continuation still makes the tree untrusted).
New risks to cover in the threat model (§14):
- **The two parses disagree about where a kept span is.** A `#` that the first parse reads as
  a comment, but that bash, after joining, reads inside a word (`a\<newline>#b`). Such a
  disagreement must make the tree untrusted, which it already is. The walk must not lose a
  command: the differential test covers this.
- **A wrong offset map.** That would show a fact against the wrong source text. Tests check
  that every reported span maps back to text that holds the same word.

## Backward compatibility

No API change. On lines with a continuation, the facts change toward what bash reads (more
words joined correctly, fewer lost). These lines are untrusted, so a caller relying on the
contract (#117) sees no change in what it may decide.

## Open questions

- **A continuation in a here-doc delimiter or on its line** (`<<\<newline>E`, a delimiter line
  ending in `\`). How does bash read these? The proposal needs a tested answer, or makes them
  untrusted.
- **Is the second parse always needed?** It could run only when the first tree has a
  continuation outside the kept spans, which is the usual case for scripts written without `\`.
- **A `\<newline>` at the very end of the input.** bash waits for more input. Today the line
  is untrusted. Keep that, or refuse?
