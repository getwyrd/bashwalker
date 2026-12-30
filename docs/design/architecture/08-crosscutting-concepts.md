---
created: 13.11.2026 02:25
type: architecture
status: living
tags:
  - architecture
---
# 8. Cross-cutting concepts

> Living document. The core ideas the rest of the design is built on. Terms are also in the glossary (section 12). Open questions are marked **[OPEN]** inline.

One principle runs through all of them: **nothing is proven until it is proven.** Each fact
starts as the worst case and becomes proven only through a short list of forms that tests
cover. A form that isn't on a list stays the worst case. That keeps the walker sound
(goal 1) at the cost of some precision (goal 3) (ADR-0008). The rules keep the numbers of
the policy specification the walker was first written for. Rule 4 there decides which
redirects are safe; that is policy, so it belongs to callers (ADR-0007), and bashwalker only
records the redirect facts it needs.

## 8.1 Rule 1: trusting the tree

tree-sitter-bash is a grammar for editors, not a reimplementation of bash, and it reads some
forms differently. Each such form found adds a reason to `Walk.untrusted`, and one reason
is enough to make the whole tree untrusted.

An untrusted tree is itself the worst-case fact (ADR-0008): the walk still reports the
invocations, words, assignments and redirects it finds, as well as it can, but those
facts are best-effort: one may be wrong, and one may be missing (`coproc` reports
`coproc` as the command word, not the command bash runs). A caller must not base a decision on them; refusing the line, or asking about
it, is the expected use. So the walker's promise is about trusted trees: there, every fact
is proven or reported as the worst case. A wrong fact in an untrusted tree is a precision
bug (rated Low, like a safe line reported as untrusted; threat model "How we rate
severity"), and so is an untrusted reason on a line the walker could have proven.

The reasons come from two places:

- `untrusted_features()` checks the parse itself: `ERROR` and `MISSING` nodes, extglob,
  backslash-newline, unusual here-docs (also a body the grammar places elsewhere than
  bash: after `|` or `&&` and a line break, or ended on a line that is not exactly the
  delimiter; bash starts the body after the newline that ends the operator's command
  line, which is not one inside a word or a substitution on that line, nor an escaped
  one: `: <<E "a⏎b"` reads it after `b"`, #74), backtick forms the grammar merges, a
  `!` after a pipe (`a | ! b`, a bash syntax error), words read across
  whitespace, and the other parser-level forms in §14.5. A backslash-newline still gives
  the words as bash reads them: the walker removes the line continuations before it
  parses, as bash's reader does, and walks the joined line (§6.1, #118). A word keeps its
  source as written and is not literal (`al\<newline>pha` is `alpha`); a descriptor a
  continuation runs through is read (`1\<newline>2>x` is descriptor 12); a prefix value,
  a here-string's word or a declaration keyword is one word with what follows it
  (`export\<newline>foo` runs `exportfoo`). Where the first tree cannot show what bash
  keeps, the line is walked as written, with best-effort facts. So is a line with a
  continuation in a here-doc's delimiter, which bash removes: `<<\<newline>E` and
  `<<E\<newline>F` have the delimiters `E` and `EF`, and in an unquoted here-doc a line
  `E\<newline>` joined to an empty one ends the body (#137). Pieces that only touch
  (`A=(x)y`, which the grammar splits) are still joined after the parse.
- `walk()` adds the reasons that need the whole walk: arithmetic (below), a variable bash
  runs as code (`PS4`, `PROMPT_COMMAND`, …), an option that changes how bash reads the
  line (`set -H`, `set -o posix`, `set -k`, `shopt -u interactive_comments`, a write to
  `POSIXLY_CORRECT`; only listed options are trusted) or code the walker does not see
  running before another command (`eval`, `source`, a trap, an unreadable command word)
  (ADR-0010), assigned text holding a substitution, words after a redirect with no command
  to take them, and the forms the walker meets while
  visiting (a command after a prefix whose value the grammar splits, which takes the
  value's `y` for the command name in `A=(x)y ls`, #114; a declaration or `unset` operand
  with a subscript, a construct word the
  grammar splits where bash does not, such as `a\|b)` or a carriage return, a
  `[[ … ]]` comparison with no word right after its operator, a `[[ … ]]` test bash
  rejects as the walker reads its words (`[[ -a -a -a ]]`, `[[ -q x ]]`, a line break
  inside a term, #74), a `]]` bash does not read as the test's end (`[[ -1 ]]#x`,
  where `]]#x` is one word; a bare `]]` word inside the test, which bash takes for its
  end; `]]` as a command name, a reserved word, #82), a word starting with `#` where
  an operand belongs (`=~ #c`: a comment to bash, #82), and a `[[ … ]]` word the
  walker cannot prove bash splits the same way: a comparison side not between blanks
  (`"b"|c`, a newline or comment after the operator), a token the grammar reads where
  bash does not end a word, or a word holding an unquoted blank or operator character; in
  a regex only a blank, `;`, `&`, or a `<` or `>` outside its parentheses and `${…}` counts, and
  parentheses bash does not pair make it unproven too).

So `untrusted_features()` alone is not a full trust verdict (§3.2).

Arithmetic is part of Rule 1. Bash evaluates a variable's run-time value as an arithmetic
expression in many places, and a subscript in that value runs its command substitutions, so
`$((X))` with `X='a[$(id)]'` runs `id`. Since #12, arithmetic is trusted only when it is
literal numbers. Any of these makes the tree untrusted:
- a name, `$` or backtick in an arithmetic context or an array index;
- a `-i` declaration or a write to one of bash's integer variables (but not `wait -p`,
  which unsets the variable first, #16);
- a value bash may reparse as a compound assignment;
- an indirect `${!name}`, or a `coproc`.

## 8.2 Rule 2: no node skipped

The `Walker` has a handler for every named node kind in the pinned grammar (`HANDLERS`):
a specific one where the kind matters, otherwise one that walks the node's children.
After each walk, `_check_walk()` confirms two things:
- every named node was visited exactly once;
- every `command`, `declaration_command` and `unset_command` produced exactly one
  `Invocation`.

A miss raises `ParseRefused`. Tests remove each handler in turn and check that the walk
refuses. A node kind that a grammar update adds is walked through its children at run time.
The test suite fails until its corpus has a line with that kind
(`test_rule2_removed_handler_is_refused`), so a pin move can't add one unreviewed.

## 8.3 Rule 3: literal words and proven stdin

`lex_word()` removes quotes as bash does. It marks a word literal only when bash would expand
nothing in it: no `$`, backtick, glob, brace, tilde, `$'…'` or `$"…"`. The decoded text is
what bash would see.

One function, `_piece_at()`, knows bash's quoting: what a `\` escapes in and out of double
quotes, and where `'…'` and `$'…'` end (#193). `lex_word()`, `word_parts()` and the scanners
that check a word's text read their pieces from it. Each keeps its own rules for what a piece
means and when to give up. The shared reader adds no precision: where a scanner is coarse, it
stays coarse.

`word_parts()` splits a word as written into `Word.parts` (#56): `WordPart`s in order, each
a literal fragment or an unresolved part, with its source (the parts' sources join to the
word's) and its quoting (`unquoted`, `single`, `double`, `ansi-c`, `locale`). A literal
part's `text` is text bash puts in the word as written. An unresolved part has no text: a
variable name, a substitution's command text or an escape bash decodes is never given as
literal. It runs nothing and reads no shell state, and a part is unresolved wherever
`lex_word()` finds a cause in it, so a word is literal exactly when all its parts are.
The hard cases:
- quoting: each quoted string is its own part, its quote marks in the part they open or
  close; `"pre$x"` is the literal `"pre` and the unresolved `$x"`;
- `$'…'` and `$"…"` are unresolved: the decoded or translated text is not proven;
- unquoted `*` and `?` are unresolved. A bracket expression matches one character, so the
  text in it is not output, and an unquoted expansion may give a `[` or `]`
  (`a='[' b=']'; echo ${a}mid${b}` prints `m`): everything from the first unquoted `[` or
  unquoted unresolved part to the last unquoted `]` or unquoted unresolved part after it is
  one unresolved part;
- a brace expression is one unresolved part; its alternatives are not split out. bash
  reads the words brace expansion makes again, so when a brace holds `$`, a backtick, `~`,
  `=`, `:` or `\`, or follows a `$name` or a tilde-prefix, the rest of the word is
  unresolved (`$y{a,b}c` reads `$yac`, `{a,$}'x'` is `$'x'`);
- a tilde-prefix where `lex_word()` finds one (`~user`, `a=~`), or right after a brace,
  whose empty alternative may leave it at the start of a word (`{,}~/z`), is unresolved,
  the `/…` after it literal;
- pathname expansion does not keep the slashes after a part that may glob (#73): under
  `globstar`, `**/` also matches no directory, however the `/` is quoted or whatever empty
  brace alternative stands before it (`parent/**/leaf`, `parent/**"/leaf"` and
  `parent/**{,}/leaf` give `parent/leaf`), and bash collapses repeated slashes after a
  directory a glob matched, globstar off too (`p?//leaf` gives `pa/leaf`, `p?/sub//f`
  gives `pa/sub/f`). Rather than model when, every `/` after an unquoted `*`, `?`, `[`,
  an unquoted expansion or substitution, or a brace holding one is unresolved, quoted or
  not. A tilde-prefix and a quoted expansion do not glob, so `~/x`, `"$x"/y`, `a/b` and
  `src/*.py` keep all their literal text; the cost falls on paths after an unquoted
  expansion or a glob directory (`$HOME/.config/app` gives the literals `.config` and
  `app`, its slashes unresolved; `src/*/x.py` gives `src/` and `x.py`);
- an unquoted expansion whose value ends in `\` turns the quoted character after it into a
  pattern character (#73: with `x='\'`, `a$x"*b"` matches the file `a\b`). After an
  unquoted expansion or substitution, the first quoted or escaped character, with any
  quoted backslashes before it, is unresolved when it is a pattern character (`*?[]`,
  extglob's `+@!()|`) or a backslash; a `""`, a quoted expansion or a brace before it,
  which may give nothing, does not stop this. Any other character stays literal (`\s`
  matches `s`: `$x"suffix"` keeps `suffix`);
- arithmetic, parameter, command and process substitutions are unresolved, their inner
  text included. Where the scanner does not prove where one ends (quotes in `${…}`, `$[…]`
  or backticks, a subscript in `${…}`, which may hold a `}` (`${a[foo}bar]}`), a bash 5.3
  `${ cmd; }` or `${| cmd; }`, whose command may hold a `}` (#73), a comment,
  here-doc or `case` in `$(…)`, more than 50 levels of nesting), or meets an unclosed
  quote, a line continuation (bash removes it first, so `$HO\<newline>ME` is `$HOME`), a
  stray `(` or a metacharacter, the rest of the word is one unresolved part.

Literal parts are not a final word, and do not prove that any word is left: bash may split
the word at what an unquoted unresolved part gives, make several words of a brace, or
replace the word with matching file names, or remove it, literal text and all (under
`nullglob`, `missing*` with no match gives no word). None of these changes a literal part's
text: when bash leaves a word, the words it makes, joined, hold every literal part in
order, except that under `nocaseglob` a file name may differ in case. `tests/test_word_parts.py` checks this against bash. A word the walker
builds itself rather than from its source (the `[` of a test, a declared value taken from
quoted text) has `parts` None, which a caller treats as one unresolved part.

The same flag covers the words outside simple commands, which `Walk.construct_words` gives
as `ConstructWord`s with their role (#58): `for_word` (a `for` or `select` list),
`case_word`, `case_pattern`, `test_operand`, `test_pattern` (right of `==`, `=`, `!=` in
`[[ … ]]`), `test_regex` (right of `=~`), `array_element` and `heredoc_body`. A word with
an expansion is published, as not literal. In a pattern a glob character is pattern
syntax, so a literal word there must match only its own text: an unquoted `*`, `?` or `[`
makes it not literal, as everywhere, and a quoted one is literal (`'*'` matches only `*`).
When the line may turn on `nocasematch` (`shopt -s nocasematch`, a `shopt` word the walker
cannot read, or code it does not see), no `case_pattern` or `test_pattern` is literal;
nocasematch changes no other fact, so the tree stays trusted (ADR-0010 is about options
that change how bash reads the line). A `test_regex` is never literal: a regex matches
anywhere in the string. The right side of a comparison is the word right after its
operator, as bash reads it, not what the grammar nests under the operator (it may hang a
following `&&` or `||` there). Whether a `[[ … ]]` word is an operator or an operand is
decided by its position, as bash's `[[` parser decides it, not by the grammar's node type:
a unary operator only where a term starts, a binary one only right after a term's first
word (`[[ -foo -nt bar ]]` compares the files `-foo` and `bar`; `[[ -nt ]]` tests the
word `-nt`, #74). A glob character also makes a `case_word` or `test_operand` not
literal, though bash does no pathname expansion there; that is the worst case. A
`heredoc_body` is literal by the same forms as a literal here-doc feed: a quoted
delimiter, or an unquoted one with no `$`, backtick or `\` in the body, with `<<`. Its
text, and the value of a literal here-doc feed (`Stdin`, `Redirect.feed`), is the body from
the line after the operator's line, which the walker takes from the source: the grammar's
body node starts at its first non-blank character, so leading blank lines and the first
line's indentation would be lost (#70). These words are
not in `Walk.words`, so the checks that read it are unchanged.

Stdin is one of four kinds:
- `terminal`;
- `pipe`;
- `literal`, for the command's own here-doc or here-string, when nothing may read it first;
- `unknown`.

There is no file kind: a path can name any descriptor at run time, so `<path` gives
`unknown`, and its redirect stays in `redirects` for the caller.

## 8.4 Rule 5: bounded work

`Limits` sets four bounds: `max_input_bytes` (8 KiB), `max_work` (4096 nodes),
`max_depth` (100 levels) and `max_parse_seconds` (0.5). tree-sitter-bash's parse time
normally grows with the square of the input, so the size cap is checked before encoding and
again before parsing. Callers can pass their own limits.

For some short lines the parser takes exponential time (`[ a =~ b ]|` 30 times, #226), and
inside it no other limit applies. So `parse_source()` limits its CPU time to
`max_parse_seconds`. It parses once under half of that, which the parser checks between its
steps, and raises `ParseRefused("parse budget exceeded")` when the half runs out; otherwise
it parses again for the tree it returns, which is the same work. The step the parser is in
is finished first: in our tests the refusal came at up to about twice the limit. This is
the one limit that depends on the machine: a line near it can be refused on one run and
walked on the next. The slowest ordinary line at the size cap we found needs about 0.08 s for both parses.

`Walk.work` is the number of nodes the walk visited, the count `max_work` bounds: walking
the same line again under the same limits with only `max_work` lowered to `w.work`
(`dataclasses.replace(limits, max_work=w.work)`) succeeds, and one node less raises
`ParseRefused("work budget exceeded")`. A caller that walks text found inside a line again
(the text of `bash -c '…'` or `eval '…'`) shares one budget across the outer walk and every
nested one: it passes each nested walk its own limits with `max_work` set to what is left,
`replace(limits, max_work=remaining)`, and subtracts that walk's `work` (#91). Building a
fresh `Limits(max_work=remaining)` would reset `max_input_bytes`, `max_depth` and `max_parse_seconds` to their
defaults. Those three still apply per walk, and parsing is not charged to the budget: the size
cap and `max_parse_seconds` bound each parse.

The budget does not cover the scans of the whole tree either: `untrusted_features()` and the
arithmetic rule run before and after the walk, not in it. Some do work at each level for all
that is inside it, so `walk()` checks `max_depth` in one pass right after parsing, before any
scan (#173). The scans have a count of their own (#191): every pass over tree nodes outside
the walk's visits, and every climb from a node to those above it, spends from one `_Scan` per `walk()`, and more than 64 nodes per byte of
the line raise `ParseRefused("scan budget exceeded")`. An ordinary line needs up to 28 per
byte; tests and arithmetic nested in each other dozens of times need over 200. The limit is
no option: it grows with the line, so a caller who raises `max_input_bytes` needs nothing
else. It counts nodes, not the bytes a check reads from a node. A new scan must spend from
it, and it should not start over from every match or look back over the whole
line for every node: the depth limit does not bound that, only the size cap does. A caller of `untrusted_features()` itself
gets no depth check and no count (§3.2).

## 8.5 The differential test

Rule 1's list is checked by sampling, not proven complete. `tests/test_differential.py`
generates command lines and compares the walker with three oracles:
- `bash -n`;
- shfmt's syntax tree;
- bash's own reprint of the line as a function body, run in bubblewrap with markers that
  catch a line that escapes the wrapper.

For each line bash accepts and the walker trusts, every simple command an oracle sees must
be among the walker's invocations, and every command word the walker calls literal must
match. Words in assignments and redirect targets are not compared. A `[ … ]` test is
compared like any other command: the walker reports it as an invocation of `[` (#30), and
the generator adds `[ … ]` lines from a stream of their own. Accepted differences
are listed with a reason in `tests/differential/known.toml`. CI runs
it on bash 5.1, 5.2 and 5.3.

## 8.6 Policy stays with the caller

bashwalker reports facts and the worst case; it never says "allowed" or "blocked". Callers
differ: an interactive shell may confirm anything that changes the system, and an agent's
guard may block only pushes to protected branches. The same facts serve both (ADR-0007). The helpers `command_head()` and
`may_rewire_stdin()` are facts too: what runs, and whether it can change the shell's own
stdin.

`Walk.assignments` holds the variables the line names for writing in shell syntax, so a
caller can refuse a write to a name it protects: a `variable_assignment` (`prefix`,
`declaration`, `standalone`), the name of a `for` or `select` loop and `select`'s `REPLY`
(`loop`), and the name in `${name=word}` or `${name:=word}` in any word (`default`), with
no value for the last two (#90). Variables bash sets itself as a side effect are not
reported: `BASH_REMATCH` after `=~`, `PIPESTATUS`, `_`, `?` and the other variables bash
maintains, which a line cannot set to a value of its choosing this way (a line's own
`${_:=x}` is reported; bash refuses `${1:=x}`, so it is not). A write whose name the walker cannot read (`${!x:=y}`, a `${name:=word}` in
a `=~` regex, which the grammar reads as text; one coarse rule finds it, also where quoting
hides it from bash, which fails closed, #119) makes the tree untrusted. Writes a command
makes by its meaning (`read X`, `printf -v X`, `mapfile`, `getopts`) are the caller's to
judge from the command's words.

## 8.7 Errors never quote the input

`ParseRefused` carries fixed text only. The input may hold secrets or terminal control
characters, and a caller logs or prints the refusal.

## 8.8 Security

The threat model is [§14](14-threat-model.md), with a scanner-facing copy in
[`.oss-scanner/threat_model.md`](../../../.oss-scanner/threat_model.md). Update both in the
same pull request when a change touches any of these:
- a rule or a proven form;
- the facts or their meaning;
- the limits;
- the pins;
- a workflow's permissions.

A form found that the grammar misreads becomes a test and an entry in §14.5.
