---
created: 13.12.2026 04:00
type: proposal
status: accepted
author: Eduard Ralph
tracking-issue: 118
supersedes:
tags:
  - proposal
  - walker
---
# Proposal: Remove line continuations before parsing, as bash does

> Implemented by #128 and released in 0.2.1. The design below describes what was built; where
> that differs from the first draft, the text was corrected (#171).

## Motivation

This section describes the walker before #128.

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

Its local review needed 13 rounds, each finding the next boundary. It left eight follow-ups
of this class (#103, #105, #108, #110, #113, #114, #115, #116).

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

1. **First parse** of the line as written. From its tree, take the spans where a
   backslash-newline is text, not a continuation. Tested on bash 5.3.9:

   | Where | bash |
   |---|---|
   | unquoted, in `"…"`, in an unquoted here-doc body, in `` `…` ``, `$(…)`, `$((…))`, `${…}`, a `=~` regex | removes it |
   | in `'…'` and in `$'…'` (not decoded either) | keeps it |
   | in a quoted here-doc body | keeps it |
   | in a here-doc's delimiter word (`<<\<newline>E`, `<<E\<newline>F`) | removes it: the delimiters are `E` and `EF` |
   | at the end of a line in an unquoted here-doc's body | removes it, before it compares the line with the delimiter: `E\<newline>` and an empty line join to `E`, which ends the body |
   | at the very end of the input (`bash -c 'printf ok\<newline>'`) | removes it and runs the rest |
   | in a comment | keeps it; the newline still ends the comment |
   | `\\<newline>` (an escaped backslash) | no continuation |

   The first tree is not always right about these spans, and copying bash's quoting to
   correct it is the kind of code this proposal removes. Four cases, tested on bash:
   - `"${v:-'a\<newline>b'}"`: the grammar reads `'a…b'` as a single-quoted string. In
     double quotes bash keeps those quotes as text and removes the continuation (`'ab'`).
     `_kept_quotes` already flags this line.
   - `a\<newline>#b\<newline>c`: the grammar reads `#b\` as a comment. bash joins the first
     continuation before it reads `#`, so it reads one word, `a#bc`.
   - `` `printf %s 'a\<newline>b'` ``: bash removes the continuation in a backtick
     substitution before it reads the single quotes inside, and passes `ab`. The grammar
     reads a `raw_string`. Before #127 this tree was even trusted (#122).
   - `[[ ab =~ a'\<newline>'b ]]`: the grammar keeps the regex as one text node, so no tree
     shows the single quotes that keep the continuation (bash: no match).

   So the rule is coarse. **The walker does not normalize when any unescaped
   `\<newline>` lies in:**
   - a span the first tree keeps (single quotes, `$'…'`, a comment);
   - a here-doc's body, delimiter word or delimiter line, quoted or not. bash removes the
     continuation in all but a quoted body, but the grammar does not always place these as
     bash does. The lines of a quoted body are taken from the source, since the grammar's
     body node may start after a continuation the body begins with (#131);
   - a `regex` node;
   - a backtick substitution, where bash removes one level of backslashes first, so the
     tree does not show what the inner command reads;
   - or `_kept_quotes` flags the line.

   `\\<newline>` in backticks holds no unescaped continuation, but bash hands the inner command
   `\<newline>`. That is the second instance of #122, and Rule 1 flags it with that issue's
   reason ("backslash bash removes in a backtick substitution before parsing it", #127), not
   with the fallback's.

   Instead, it walks the first tree as written. For the last three (a regex node, a backtick
   substitution, `_kept_quotes`), the tree does not show what bash keeps, so the fallback
   adds its own untrusted reason ("backslash-newline the walker could not remove"). It does
   not rely on the scan, whose masks hide the pairs there. A pair in single quotes, `$'…'`
   or a quoted here-doc body that the tree shows correctly is text, as before:
   `printf '%s' 'a\<newline>b'` stays trusted if nothing else flags it.

   **The fallback's facts are reduced.** Once the cross-field code is gone (step 5), a
   fallback walk no longer rejoins pieces across a continuation:
   `cat <<<al\<newline>pha 'a\<newline>b'` would report the grammar's split, `al` as the target and `pha`
   as an argument, where #112 reports `alpha`. The line is untrusted, so under #117 these
   facts are best-effort. A test pins the reduced facts, so a change to them is a choice. Continuations inside single quotes or comments
   are rare. The common case, a `\` at the end of an unquoted line, normalizes.
   A continuation at the very end of the input is normalized like any other. An interactive
   shell would wait for more input; that is out of scope.
2. **Normalize:** delete every unescaped `\<newline>`, in one pass. Keep a sorted list of the
   removed positions as the offset map.
3. **Second parse** of the normalized text, and the walk on that tree. The walk reads
   meaning from the normalized bytes: a descriptor's digits, a name, an operator
   (`cat 1\<newline>2>/x` gives descriptor `12`, as in bash). Only when it publishes a fact
   does it map spelling and offsets back through the offset map (`Word.source`,
   `Redirect.display`, `Redirect.start`, construct words). So the facts
   show the line as written (`al\<newline>pha`), and their text is what bash reads
   (`alpha`).

   **Word parts and the literal flag.** A word's parts are mapped back too, so the parts'
   sources still join into the word's source. The parts before the first removed
   continuation keep their flags; from there on, the rest of the word is one part that is
   not literal, and nor is the word. So `echo al\<newline>pha` gives `alpha`, not literal,
   with the parts `al` and `\<newline>pha`. `echo al\<newline>'pha'` gives `al` and
   `\<newline>'pha'`. Rule 3 holds: a word is literal only when all its parts are.

   **Check the second tree.** No removed position may fall inside a span of the second tree
   that step 1 lists, and it must have as many here-docs as the first. If the check fails,
   the walker falls back to the first tree and adds the fallback's reason. Both checks are
   linear.
4. **Normalization never makes a line more trusted.** The scan runs on the raw tree and
   bytes, as before, on both paths: a scan of the normalized text could not see the pairs it
   removed. A fallback may add reasons, and the backtick case does (it was once
   trusted, wrongly, #122). No reason the raw scan gives is dropped. The scan's
   "backslash-newline" reason is kept unchanged. It is coarse: it fires on any `\<newline>` outside single quotes, so also on
   pairs bash keeps as text (in a quoted here-doc body, after an escaped backslash
   `\\<newline>`). This proposal changes facts, not trust decisions: those lines stay
   untrusted. A test pins the verdict for each. A word that held a continuation stays
   non-literal.
5. **Remove the code that exists only for continuations.** That was:
   - the `continued` scan of `adjacent_token`, with its reason "redirect descriptor split by
     a line continuation";
   - the branch of `_touch` that joined pieces separated by a `\<newline>`;
   - the continuation guard in `_redirect_operands`.

   **Keep the assembly of pieces that only touch.** The grammar splits some words without
   any continuation, and the same functions recover them:
   - `declare A[1]=(x)y` is one operand to bash and two nodes to the grammar. The
     declaration rebuild reports `(x)y`.
   - `A=(x)y B=1 printf ok`: the grammar makes `y` the command name and `B=1` an argument.
     `tails` and `late_prefix` recover both prefix assignments and `printf`. Since the fix of
     #114 such a line is untrusted ("command name the parser took from the word before it");
     the other two are trusted.
   - `cat <<<a<(echo b)`: `herestring_ends` keeps the target one word.

   Normalization does not run on these lines, so that code stays.

   **Public helpers keep their behaviour.** `lex_word` and `make_word` take a raw word, which
   no normalization has touched, and the fallback walks raw words too. So their
   continuation handling stays (architecture §5, public helpers).

Rule 5: the normalization and the mapping are linear. The second parse runs only when the line
has a continuation the walker can remove, so a line without one takes one
`parse_source()` call. The second call reads at most the same number of bytes again. Each
call has the time limit `Limits.max_parse_seconds`.
The work budget counts walk nodes, as now; the extra parse, like the first, is not charged
(§8.4).

## Alternatives considered

- **Keep rejoining after the parse** (as before #128). Every grammar field is a boundary a continuation
  can cross. The code grows with each one found, and it is where the newest bugs are, some of
  them on trusted lines.
- **Fix #113 and #114 alone.** Targeted fixes for the trusted-line bugs: check that a word
  recovered as an assignment is one (#113), and recover the command name from words filed
  under redirects (#114). Each fix keeps the touching-node recovery that trusted lines
  need (`A=(x)y B=1 printf ok`, step 5). They leave the rest of the class open, and every new
  boundary still needs its own code. Worth doing first, as the bug fixes, whichever way this
  proposal goes.
- **Refuse any line with a continuation** (`ParseRefused`). Simple, but callers lose the facts
  of common multi-line commands written with `\`, which they can show in a confirmation.
- **Patch the grammar.** tree-sitter-bash's scanner would need bash's reader semantics. That
  forks the pinned grammar (ADR-0006).

## Graduation criteria

- The #55 tests keep their cases and their untrusted assertions. Their expected facts change
  where the normalized tree reads the line as bash does. `cat 1\<newline>2>/x` kept
  `12` as an argument and warned of a split descriptor. After normalization, `12` is the
  redirect's descriptor, as in bash, and the test expects that.
- Lines whose pieces only touch keep their facts: `declare A[1]=(x)y` gives
  `(x)y`; `A=(x)y B=1 printf ok` gives the prefix assignments `A` and `B` and the command
  `printf`.
- The trust verdict of every existing test is unchanged, including a `\<newline>` in a
  quoted here-doc body and after `\\` (both untrusted).
- The differential test and the existing linearity tests pass.
- The differential test skips untrusted walks, so a new test checks the facts on the
  normalized path against bash for lines with continuations: words, command names and
  redirect targets. It also checks the fallback cases (`a\<newline>#b\<newline>c`,
  `"${v:-'a\<newline>b'}"`, `` `printf %s 'a\<newline>b'` ``, `[[ ab =~ a'\<newline>'b ]]`):
  nothing is normalized, and each is untrusted. The last three carry the fallback's reason.
  The comment case carries the scan's existing "backslash-newline", which already fires
  there.
- For every normalized word, the part sources join into the word source, and the word is
  literal only when all its parts are. That includes a continuation at a part boundary
  (`echo al\<newline>'pha'`).
- In backticks, `'a\<newline>b'` takes the fallback and `'a\\<newline>b'` gets the reason of
  #122; both are untrusted.
- The follow-ups of this class (#103, #105, #108, #110, #113–#116) each get a test, and
  are closed or shown not to apply.
- The continuation-only code listed in step 5 is gone.
- A linearity test for a line of many continuations.

All are met. The tests, in `tests/test_core.py` unless named otherwise:

| Criterion | Test |
|---|---|
| Continued lines read as bash reads them, on every supported bash | `test_words_across_line_continuations_are_bash_s`, `test_a_redirect_target_across_a_line_continuation_is_bash_s`, `test_a_trailing_line_continuation_is_removed_by_bash_c` (`tests/test_differential.py`) |
| Fallback cases are walked as written and untrusted | `test_a_continuation_no_tree_shows_is_walked_as_written_and_untrusted`, `test_a_continuation_in_a_span_the_tree_keeps_is_walked_as_written` |
| A here-doc's delimiter | `test_a_continuation_in_a_heredoc_delimiter_is_untrusted` (#137) |
| No reason is dropped | `test_removing_continuations_drops_no_reason` |
| Parts join into the source, Rule 3 holds | `test_normalized_words_keep_their_spelling_and_rule3` |
| The follow-ups (#134) | `test_the_follow_ups_of_line_continuations_stay_untrusted` |
| Linear work | `test_rule5_continuation_removal_is_linear` |

## Security impact

The input that reaches the grammar changes: the second parse sees text with continuations
removed. The trust decision does not change (a continuation still makes the tree untrusted).
New risks to cover in the threat model (§14):
- **The grammar is wrong about a kept span** (`a\<newline>#b\<newline>c`, a single-quoted
  default word in double quotes). The walker then does not normalize: it walks the first
  tree, untrusted (step 1). The second-tree check catches a disagreement the first tree did
  not show (step 3).
- **A wrong offset map.** That would show a fact against the wrong source text. Tests check
  that every reported span maps back to text that holds the same word.

## Backward compatibility

No API change. On lines with a continuation, the facts change toward what bash reads (more
words joined correctly, fewer lost). These lines are untrusted, so a caller relying on the
contract (#117) sees no change in what it may decide.

## Open questions

None remain. The three of the first draft, and where the design answers them:

- **A continuation in a here-doc delimiter or on its line:** step 1, tested on bash (#137).
  The line is walked as written and stays untrusted.
- **Is the second parse always needed?** No, only when the line has a continuation the walker
  can remove (Rule 5, above).
- **A continuation at the very end of the input:** normalized like any other (step 1, #136).
