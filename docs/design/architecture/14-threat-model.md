---
created: 13.11.2026 02:25
type: architecture
status: living
tags:
  - architecture
  - security
  - threat-model
---
# 14. Threat model

> Living document. What is worth attacking, where the trust boundaries are, who the
> adversaries are, and which attacks bashwalker must withstand, each mapped to what
> mitigates it and the test that checks it. Open questions are marked **[OPEN]** inline.

## 14.1 Assets

- **The integrity of the facts.** A caller allows or blocks a command on what `walk()`
  reports: which simple commands there are, their words, whether each word is literal,
  their assignments, redirects and stdin. A wrong fact that looks proven (a hidden
  command, a word marked literal that bash expands, a stdin reported as a literal feed
  that the command does not read in full) lets the caller's policy pass a command it would have blocked.
  "Bash" means the supported releases, today 5.1, 5.2 and 5.3, which the differential test
  runs on. A disagreement that shows only with another release (5.0 until #29 adds it, or a
  newer release not yet added) is a version-support gap (§14.9), not a broken fact.
  For nl-shell that is a command run without confirmation; for pdca-harness's STOP guard
  a push to a protected branch.
- **The caller's availability.** `walk()` runs inside the caller's process on every
  command line, so its time and memory on hostile input must stay bounded.
- **The caller's logs.** A refusal's message must never carry the input, which may hold
  secrets or terminal control characters.

## 14.2 Trust boundaries

- **The command line passed to `walk()`.** Every byte of it is attacker-controlled: the
  line comes from a language model's proposal (nl-shell), an agent's tool call
  (pdca-harness's STOP guard) or a person typing. bashwalker parses it with the pinned
  tree-sitter-bash, a third-party grammar compiled to native code, and hands the resulting
  `Walk` to the caller as facts. The caller makes a security decision on those facts (run,
  confirm, block), so the boundary is between the untrusted line and the facts: a fact
  the walker reports as proven must hold for bash. Whatever the walker cannot prove it
  reports as the worst case (an untrusted tree, a non-literal word, `unknown` stdin) or
  refuses (`ParseRefused`), and a caller MUST treat each of those as the worst case for
  its own rules. An untrusted tree is the worst case for the whole walk: its other facts
  are best-effort, and no decision may rest on them (§8.1). bashwalker makes no policy
  decision itself.
- **Pull requests from forks, in GitHub Actions.** A PR's code, title, body and branch name
  are attacker-controlled: anyone can open one. The checks run on `pull_request`, where the
  token is read-only and `actions/checkout` keeps no credentials, so PR-supplied code runs
  without write access. One workflow, `welcome-first-time-contributor.yml`, runs on
  `pull_request_target` instead, because a fork PR's `pull_request` token cannot comment;
  it holds `pull-requests: write` (its only permission) while handling a PR from anyone.
  That boundary holds only while the workflow neither checks the PR out nor interpolates
  the event payload into its script. It reads the author's login and the PR number through
  `context.payload` at run time and posts a fixed comment. The template checks both rules
  before the workflow ships (`test_pull_request_target_never_touches_pr_content` in its
  `template-test`): no `actions/checkout` step and no `${{ github.event` expression in a
  `pull_request_target` workflow. That test is not copied into this project, so a change
  to the workflow is reviewed by hand against the same two rules.
- **The release workflow.** `release.yml` is the only path to PyPI: PyPI trusts uploads
  from this repository, this workflow and its `pypi` environment (trusted publishing), and
  no token is stored. It runs only by hand from `main`, on a commit whose `ci` run passed,
  refuses unless the `pypi` environment has a required reviewer and a branch rule, and the
  upload waits for the maintainer's approval on the environment. A re-run uploads only what
  PyPI lacks, and the release refuses a tag that points at another commit. The GitHub
  release is worked on by the ID its creation returned: reads, uploads (to that draft's
  own upload URL, which must name this repository and that ID) and the publish never look
  it up by tag again, and each read checks it is still a draft of this tag on the built
  commit, so another draft with the same tag is never filled or published. Reads that
  follow a write are retried a few times, since GitHub shows a write a moment later; only a
  late state is retried (an asset or digest not shown yet), and a wrong one (another
  target, an asset this run did not build, a different digest, a tag on another commit)
  refuses at once. After publishing, the release is read by ID again and its files checked. Its build tools
  are hash-pinned, so are the dependencies the tests run with, here and in `ci` (#195), and
  every action is pinned to a commit. Each file gets a Sigstore
  build-provenance attestation, so a caller can check that a wheel was built by this
  workflow from a given commit. Release tags can't be moved or deleted. A way to publish
  a file this workflow didn't build, or from a commit that didn't pass `ci`, crosses this
  boundary.
- **Issue text, in the triage workflow.** An issue's title and body are attacker-controlled:
  anyone can open one. `triage-priority.yml` passes them to a language model as data, so
  the model's answer is untrusted too. The boundary is between the two jobs: `classify`
  runs the model with a read-only token and writes a plan; `apply` holds `issues: write`,
  runs no model, checks every label in the plan against `labels.json`, and writes only
  labels, an assignee and one comment. Issue text never reaches a shell (no
  `${{ github.event.issue.* }}` in a run step). A way for issue text to make the workflow
  write anything else, or to reach a shell or a token, crosses this boundary.

## 14.3 Adversaries

- **A model or agent that writes the command line**, whether confused or steered by a
  prompt injection. It can write any bytes, retry freely, and learn which forms a policy
  lets through, so it will find a form tree-sitter-bash reads differently from bash if
  one exists.
- **A person typing a command** who wants a form past the caller's policy (for nl-shell,
  past the confirmation). Same capabilities, fewer attempts.
- **A compromised or buggy grammar release.** tree-sitter and tree-sitter-bash are pinned
  exactly, so a new release reaches bashwalker only through a reviewed pin change.

## 14.4 STRIDE, per boundary

For the command-line boundary:

- **Tampering / elevation of privilege:** a line that tree-sitter-bash parses differently
  from bash, so a fact reported as proven is wrong and the caller's policy allows what it
  should block. The main threat; §14.5 lists the forms.
- **Denial of service:** a line that makes the parse or the walk slow or deep
  (tree-sitter-bash's parse time grows with the square of the input).
- **Information disclosure:** a refusal message that quotes the input into the caller's
  log or terminal.

For the GitHub Actions boundary, see the bullet in §14.2.

## 14.5 Attack catalog

Rule 1 covers forms the grammar reads differently from bash, or that change what the rest of
the line does. The walk names each one in `Walk.untrusted`, with the text a row below gives as
its **Reason**, and reports every stdin as `unknown`; the caller treats the tree as untrusted.
`untrusted_features()` finds the parse-level forms, the `Walker` and `walk()` the rest
(§8.1). `test_every_reason_is_in_the_attack_catalog` checks that every reason is named here.

| Attack | Mitigation |
|---|---|
| A line the grammar cannot parse, or bash rejects: an `ERROR` or `MISSING` node (`if true; then`), a `!` after a pipe (`a \| ! b`, which the grammar reads as a negated stage) | Rule 1. **Reasons:** `syntax error`, `missing token`, `` `!` after a pipe `` |
| Words or commands the grammar joins where bash does not: a word across whitespace (`inside [ ]`), a command or a redirect continued across a line break (`HOME=/dev <<<$x` then a line `if …`), a lone `$` before a blank joined to the next word (`<<<$ echo ran` runs `echo`, `>$ ls` runs `ls`, #143), what follows an argument `==` or `=~`, which the grammar may read as one regex up to a later `)`, `]` or `}` (`(echo == a; touch x)` and `echo == a; touch x ]` run `touch`, #250) | Rule 1. The last rule is coarse: a regex there that is one plain word (`(echo == a)`) is flagged too. **Reasons:** `argument after == or =~ the parser read as a regex, past where bash ends it`, `word the parser read across whitespace`, `command the parser continued across a line break`, `redirect the parser continued across a line break`, ``lone `$` the parser joined to the word after it`` |
| Text that the grammar leaves out of the tree, so that a word is missing or lacks its start: an escaped blank where a word starts (`rm a \ b`, `\ ls`, `rm "a"\ b`), or a `-` before a here-doc that is itself the command (`A=1 - <<E`) (#255) | Rule 1: any text between two nodes other than blanks makes the tree untrusted, whatever it is, so forms not found yet are covered too. Not counted: a here-doc body, which is read from the source, and a `-` the walk gives back (#254). **Reason:** `text the parser left out of the tree` |
| A command named `{}` (`{}; ls`), which the grammar reads as a group with no command in it, so no invocation reports it (#256) | Rule 1: a brace group that holds no command makes the tree untrusted. `{}` as an argument (`find . -exec ls {} +`) is a word. **Reason:** `{}, which bash reads as a word and the parser as an empty group` |
| A `!` joined to a quoted word or an expansion (`!"ls" a`, `!$x`), which the grammar reads as a negation of the rest, while bash runs a command whose name starts with `!` (#257) | Rule 1: a negation whose `!` does not end at a blank or an operator makes the tree untrusted. **Reason:** `` `!` joined to the word after it, which bash reads as one word `` |
| An extended pattern (`ls @(a)`), which bash reads only with `extglob` on, or inside `[[ … ]]` | Rule 1. **Reason:** `extglob pattern` |
| A here-doc the grammar delimits or places otherwise than bash: a delimiter that is not a plain or fully quoted word, `<<-`, two here-docs on one line, a body elsewhere (`cat <<E \|` then a line break), a delimiter line `E ` or ` E`, a word after the delimiter split where bash does not (`<<E a<CR>b`), a backtick in an unquoted body | Rule 1. bash starts the body after the newline that ends the operator's command line, not one inside a quoted word or a substitution on it (`: <<E "a⏎b"`), nor one inside a substitution the here-doc is in (#74). **Reasons:** `here-doc delimiter is not a plain or fully quoted word`, `here-doc with <<-`, `more than one here-doc on one line`, `here-doc the parser did not place`, `here-doc body the parser did not place where bash reads it`, `here-doc delimiter line bash does not end the body on`, `here-doc argument the parser split where bash does not`, `backtick in an unquoted here-doc body` |
| A backtick substitution whose command the grammar reads as written, while bash first removes a level of backslashes, also in single quotes there: an escaped backtick, a `\$`, `\\` or backslash-newline, or `\"` in double quotes (`` `echo "\$HOME"` `` expands `$HOME`, #122); or two substitutions merged into one (`` a `id` `rm x` ``) | Rule 1. **Reasons:** `backtick substitution nested in a backtick substitution`, `backslash bash removes in a backtick substitution before parsing it`, `backtick substitutions the parser merged into one` |
| An expansion that runs what its value holds, or that the grammar does not know: `${…@P}`, which runs the value's substitutions, and bash 5.3's `${ cmd; }` | Rule 1. **Reasons:** `${…@P} prompt expansion, which runs the value's substitutions`, `bash 5.3 ${ } substitution` |
| A `[ … ]` test the grammar reads as an expression, while bash reads a command's words: `<` or `>` inside it is a redirect, a `(`, `&&` or `;` ends the command, and `[` or `]` may be joined to a word | Rule 1. **Reasons:** `'<' or '>' inside [ ], which bash reads as a redirection`, `operator inside [ ], which bash reads as ending the command`, `word joined to the [ or ] of a [ ] test`, `[ … ] test the walker cannot split into words` |
| A `[[ … ]]` test bash splits or parses otherwise: a comparison with no word right after its operator (`[[ a == ( b ) ]]`) or whose side is not one word between blanks (`[[ c =~ "b"\|c ]]`, `[[ b = b&&c ]]`, a newline after `==`, a regex with an unquoted `<` or `>` outside its parentheses, or with parentheses bash does not pair), a word starting with `#` where an operand belongs (`[[ -1 =~ #c`), a `]]` that does not end a word or stands inside the test (`[[ -1 ]]#x`, `[[ ]] ]]`), `]]` as a command name (`true && ]]`), or a test bash rejects as the walker reads its words by position (`[[ -a -a -a ]]`, `[[ -x == -y ]]`, `[[ -q x ]]`, a line break inside a term) (#74, #82) | Rule 1. **Reasons:** `[[ ]] comparison with no word on its right`, `[[ ]] comparison side the walker cannot split`, `[[ ]] test the walker cannot split into words`, `[[ ]] test with a ]] that does not end a word`, `]] as a command name, a reserved word in bash`, `[[ ]] test bash does not parse as the walker reads it` |
| A construct word the grammar splits where bash does not (`case x in a\|b)`, a carriage return in a `for` list) | Rule 1. **Reason:** `construct word the parser split where bash does not` |
| An assignment whose name is not a bash identifier (`сurl=1 ls` with a Cyrillic `с`, `1a=1 ls`, `export сurl=1`, also a word after a prefix the grammar split, `A=(x)y Aé=1 ls`, #113), which bash runs as the command word or refuses | Rule 1. For a non-ASCII name bash's reading depends on the locale's character type, which the preconditions leave open: a single-byte locale such as CP1251 makes those bytes letters. **Reason:** `assignment to a name that is not a bash identifier` |
| Quoted text with a subscript whose index bash evaluates later, once the text is taken for a name (`printf -v`, `read`, `test -v`, `[[ -v ]]`, `let`, `local`, `declare -n`, `${!v}`, `$((v))`): quoted or escaped text holding a subscript with `$(`, a backtick or `${`, a declaration operand with a subscript other than a number (`declare -a 'x[$(id)]=1'`, also after a redirect target), an `unset` operand with one (`unset 'a[$(id)0]'`), quoted text in `$(( ))`, `(( ))` or `for (( ))` that decodes to a substitution, or assigned text holding a `$` or a backtick, whose pieces may be joined (`x='a[$'; x+='(id)0]'; : $((x))`) | Rule 1. The text is read as bash decodes it: `$'…'` with the low byte of octal escapes and cut at NUL, `$"…"` as in the C locale, a subscript's index taken whole. Harmless text such as `echo 'a[$(x)]'` and `x='$5'` is flagged too. **Reasons:** `quoted text holding a subscript with a substitution bash may evaluate`, `declaration operand with a subscript bash evaluates`, `unset operand with a subscript bash evaluates`, `quoted text in an arithmetic context holding a substitution`, `assigned text holding a substitution bash may evaluate` |
| A write to a variable bash runs as code (`PS0`–`PS4`, `PROMPT_COMMAND`, `BASH_ENV`, `ENV`, `MAILPATH`, `FCEDIT`, `BASH_ALIASES`, `BASH_CMDS`): by assignment, as a loop variable, by naming it to a command that may write it (`PS4='$(id)'; set -x; :`, `for PS4 in …`, `read PS4`, `read -aPS4`, `env BASH_ENV=x bash`), or through a nameref (`declare -n r=PS4`) | Rule 1. The operands of `read`, `printf`, `mapfile`, `wait` and `getopts` count where they are a destination, those of any other builtin always, except a few that write none, such as `echo` and `test`, and those of a program only as `NAME=value`. A word that only spells the name, `echo PS4` or `x=PS4`, is no write, but any such word counts in a line that runs code the walker does not see (`x=PS4; eval "read $x"`), or where bash expands an operand of a builtin that may write, which may give the name or move the other operands (`read -p $x -p PS4`, #39). **Reasons:** `a variable bash runs as code (PS4, PROMPT_COMMAND, …) is set`, `nameref, which may alias a variable bash runs as code` |
| A write or `unset` of `BASH_XTRACEFD`, which can close the shell's stdin (`BASH_XTRACEFD=0; unset BASH_XTRACEFD`) | Rule 1. **Reason:** `BASH_XTRACEFD, which can close the shell's stdin, is set` |
| A command that changes what a later name runs: an alias definition, `hash -p`, or `enable` with a builtin's name (`enable -n command`) | Rule 1. Of `enable`, only a listing is trusted (`-a`, `-p`, `-s`, `-n` with no name and no `--`). **Reasons:** `alias definition, which changes how later lines are read`, `hash -p, which changes what a command name runs`, `enable with a builtin name, which changes what a command name runs` |
| A command hidden behind a prefix or a `coproc`: a `command` or `builtin` with an option the walker cannot read (`command -"$opt" let X`), or any `coproc` where bash reserves the word (#26) | Rule 1. **Reasons:** `command or builtin prefix with an option the walker cannot read`, `coproc, whose command runs in a subshell the walker does not model` |
| A command that changes how bash reads or runs the commands after it: history expansion (`set -H` then `!!` on a later line), POSIX mode (`set -o posix` then `time -p cmd`, which runs an external `time`), `set -k` (`a=b` becomes an assignment), `shopt -u interactive_comments`, a write to `POSIXLY_CORRECT`, `BASH_COMPAT`, `SHELLOPTS`, `BASHOPTS` or `histchars` (also as a loop variable, by `${VAR:=…}` or as a named descriptor), or the same through code the walker does not see (`eval 'set -k'`, a sourced file, a trap, `enable -f`, `jobs -x`, `$c -k`) | Rule 1 (ADR-0010): `set` and `shopt` are trusted only with listed options, by direction; any write to those variables, and unseen code that another command may run after (later in the line, or again through a loop or function), make the tree untrusted. `MODE_PROBES` checks each danger in bash 5.1–5.3. A caller that runs several lines in one shell treats a line ending in unseen code (any command ADR-0010 counts as unseen code: `eval`, `source`, `.`, `fc`, `trap`, `alias`, a code option (`mapfile`/`readarray -C`, `complete`/`compgen -C`/`-F`, `bind -x`, `enable -f` or `jobs -x`), or an unreadable command word) as able to change these options for its next line. **Reasons:** `a shell option that changes how bash reads the line is set`, `shell code the walker does not see may change how bash reads the line` |
| A node or simple command the walk skips, so a command is never reported | Rule 2: one handler per named node kind of the pinned grammar; every walk checks that each named node was visited exactly once and each simple command gave one invocation, else `ParseRefused`. A here-string's descriptor the grammar takes for the command name, with an assignment after it (`0<<<w B=2 ls`), makes the tree untrusted: the walk would report `B=2` as the command (#160). **Reason:** `assignment after a descriptor the parser took for the command` |
| A `[[ … ]]` operand the grammar labels an operator, so it is missing from `Walk.construct_words` while the tree looks trusted (`[[ -foo -nt bar ]]`, where bash compares the file `-foo`) | Each word of the test is classed by its position, as bash's `[[` parser classes it: a unary operator only where a term starts, a binary one only right after a term's first word, every other word an operand; a test bash would reject is untrusted (Rule 1, #74) |
| A word that looks literal but bash expands (`$x`, backticks, globs, braces, `~`, `$'…'`, `a=~/b`), also a construct word (a `for` list, `case`, `[[ … ]]`, array element or here-doc body), or a pattern or regex word whose text is not all it matches (`case x in a*)`, `[[ xfoo =~ foo ]]`, a pattern under `shopt -s nocasematch`) | Rule 3: `lex_word` marks a word literal only with none of these, as bash quote-removes it; a construct word gets the same flag, a `test_regex` is never literal, no pattern is literal when the line may turn on `nocasematch`, and a here-doc body is literal only by the forms of a literal feed (§8.3) |
| An argument of `read` or `mapfile` that gives no word or several, so a later word is the name it writes (`x=; read -p $x -p 'a[X]'`) and bash evaluates its index | Rule 1: an argument there that may split makes the tree untrusted; `read -p "$prompt" name` stays trusted (#168) |
| A word part reported literal whose text bash does not put in the word (a variable name or a substitution's command text, `$'…'` escapes, a glob bracket that an expansion may open or close (`${a}mid${b}`), text brace expansion joins to a name, a tilde-prefix or a quoted string (`$y{a,b}c`, `{a,$}'x'`), a tilde a brace leaves at the start of a word (`{,}~/z`), a `/` that `**/` matches away under `globstar`, quoted or after an empty brace alternative (`parent/**/leaf`, `parent/**"/leaf"`, `parent/**{,}/leaf`), repeated slashes bash collapses after a directory a glob matched (`p?//leaf`), a quoted pattern character an expansion's trailing `\` turns into a pattern (`a$x"*b"` with `x='\'`), a `}` inside a subscript (`"${a[foo}bar]}post"`) or a bash 5.3 `${ cmd; }` (`"${ printf %s foo}bar; }tail"`), a name joined across a line continuation (`"$HO\<newline>ME"`)) | Rule 3: `word_parts` marks a part literal only where `lex_word` finds no cause, takes a possible bracket expression and everything in it as one unresolved part, takes a tilde right after a brace as unresolved, every `/` after a part that may glob (an unquoted `*`, `?`, `[`, expansion, substitution or brace holding one), quoted or not, and the first quoted pattern character (with the quoted backslashes before it) after an unquoted expansion, and leaves the rest of the word unresolved wherever it does not prove where a part ends (a subscript in `${…}`, a bash 5.3 `${ cmd; }`, a line continuation) or brace expansion may join text; a word is literal exactly when all its parts are. A literal part does not prove that the word survives (`nullglob`) |
| A stdin that looks proven but is a pipe, the terminal or other bytes (`<path` through a symlink or `/dev/fd` to the pipe, function bodies, `exec <x` elsewhere, `eval`, `trap`, a dynamic command word, a literal feed that another command or a substitution may read part of first: a compound command's commands, a substitution in a later redirect, a redirect the grammar hangs under a here-doc; a substitution in a function's redirect, which runs at call time; a substitution in a redirect, which reads what earlier redirects set; a word after a redirect target, which is expanded before any redirect; a command after a pipeline or a here-doc's command, which the grammar puts inside them: `a \| b \| c && d`, `a <<<x <<E && b`) | Rule 3: stdin is proven only as `terminal`, `pipe`, or `literal` for the simple command's own here-doc or here-string with nothing that may read it first, a here-doc's value being its body as bash reads it, taken from the source, not from the grammar's body node, which drops leading blank lines and indentation (#70); every `<path` is `unknown` (its redirect stays in `Invocation.redirects` for a caller that resolves the path at run time); a command run with `&` has `unknown` stdin unless its own redirects set one, and so has one whose redirects move fd 0 away (`3<&0-`); code the walker does not see (`eval`, `trap`, `"$cmd"`, `fc`, which re-runs history lines, `alias`, and `mapfile -C`, `complete -C`/`-F`, `bind -x`, which run code from an option) makes every command's stdin `unknown`, its own included; an `exec` with a redirect that may touch descriptor 0 makes it `unknown` for every command after it in its shell environment, in its loop, or anywhere if it is in a function body, also when bash may reject or fail to run that `exec`, since bash 5.1 and 5.2 then keep the redirect and 5.3 does not (#202). "After" is judged by source position, since the walk visits what the grammar hangs under a here-doc first, and only a pipeline whose stages are all single commands counts as subshells. A redirect that moves descriptor 0 away on any command (`: 3<&0-`) counts like such an `exec`: bash leaves it closed after a builtin, a function or a compound command (#206) |
| A reserved word the grammar takes for the command name (`! ! git push`, `time ! git push`, `time if a; then b; fi`), so the walk reports `!` or `if` as the command and the real one as its arguments | Rule 1: an unquoted reserved word as the command word, also after `time` and its options, makes the tree untrusted (#167). **Reason:** `reserved word the parser took for a command name` |
| A token taken for a redirect descriptor, so an argument disappears (`rm {a,b}>x`, `rm ١>x`, `rm 0&>x`) | Only ASCII digits and `{name}` / `{name[subscript]}`, as in bash, are descriptors, only after a real word boundary (after an escaped metacharacter bash reads the digits as the end of a word, `\;0>&-`, `a\ 2>x`, which the grammar splits, so the tree is untrusted, #84); line continuations are removed before parsing, as bash does, so a descriptor one runs through is read as bash reads it (`1\<newline>2>x` is descriptor 12; in a comment bash keeps it, `# 2\<newline>>x`, and the line is walked as written), and the tree stays untrusted (#118); and `&>` / `&>>` take none. **Reason:** `redirect descriptor after an escaped metacharacter` |
| A line continuation removed where bash keeps it, or kept where bash removes it, so the joined line is not bash's (`a\<newline>#b`, single quotes bash keeps as text in `"${v:-'…'}"`), or a fact shown against the wrong text | Continuations are removed before parsing, as bash's reader does (#118). The scan runs on the line as written and its reasons stay, so every line with a continuation is untrusted. The arithmetic checks read the joined line, a command's words included; a line walked as written gets their reason outright (#241). A continuation in a span the first tree keeps, or where no tree shows what bash keeps (a `=~` regex, a backtick substitution, a line `_kept_quotes` flags), makes the walker walk the line as written; so does a removed pair the second tree puts in a kept span, and one in a here-doc's delimiter word or delimiter line, which bash removes (`<<E\<newline>F` ends at `EF`, #137). Spelling and offsets are mapped back through the offset map, so word parts join to the source as written. **Reasons:** `backslash-newline`, `backslash-newline the walker could not remove` |
| A word written after a redirect target or a here-doc delimiter, which the grammar files under the redirect, so it disappears from the command (`git push origin >/dev/null HEAD:main`, `cat <<E x y`, #74), or a `-` before a here-doc, which the grammar leaves out of the tree (`python3 - <<E`, #254) | A `-` that is a whole word right before a redirect and in no other part of the command is one of its words. The first word after the operator is the target (a close, `>&-` or `<&-`, has none: a word the grammar hangs under it, which bash passes to the command or reads as an assignment, makes the tree untrusted, #84) and every later one goes back to the command's words, in source order (after a here-doc delimiter, every word), except one written right before a redirect operator, which is that redirect's descriptor (`y 0</x`); with no simple command to take them, split where bash does not split (`y<CR>z`), or with a descriptor bash reads as a word (a number past INT_MAX, `2147483648>&2`) or as the target of the redirect before it (`>&2>f`, `>& 2>f`), or a target the grammar ends where bash does not (`</x<CR> y`), the tree is untrusted (#82). So is one where the grammar skips, as a blank before a target or a descriptor, a character bash reads as a word (a carriage return, vertical tab, form feed or escaped blank: `> <CR> /x`, `3>&1 <CR> 0<x`, #84). **Reasons:** `word after a redirect close, which has no target`, `words after a redirect target with no command to take them`, `redirect operand the parser split where bash does not`, `redirect descriptor bash reads as a word`, `redirect descriptor that is the target of the one before`, `redirect target the parser ends where bash does not`, `redirect target the parser starts where bash does not` |
| A prefix assignment whose command words all expand to nothing, so bash runs no command and keeps the assignment in the shell (`PATH=/tmp/x $(true)`, `LD_PRELOAD=/x.so $e`, `"$@"`, a glob under `nullglob`) | An assignment before a command is a `prefix` only when a word of the command is literal, which always gives a command name; with every word non-literal it is `standalone`. The non-literal command word already means any command with any environment, so `standalone` is the worst case of the two. A command after a prefix whose value the grammar splits (`A=(x)y > /dev/null ls`) makes the tree untrusted: the grammar names the value's `y` as the command, and files the real one under the redirect (#114). An assignment after `time` makes it untrusted too, since the walk does not record it. **Reasons:** `command name the parser took from the word before it`, `assignment after time, which the walker does not record` |
| A variable written through syntax that is no `variable_assignment` node, so a caller that refuses writes to a protected name sees none (`for SUDO_PROMPT in x`, `select SUDO_PROMPT in x`, `: ${SUDO_ASKPASS:=/x}`) | The loop's name, `select`'s `REPLY` and the name in every `${name=word}` or `${name:=word}` expansion, wherever it sits (quoted, nested, in a here-doc body that expands), are reported as assignments (`loop`, `default`). One whose name the walker cannot read (`${!x:=y}`), a `${name:=word}` the grammar reads as text (in a `=~` regex) and a loop name that is not an identifier make the tree untrusted (#90). The scan of text the grammar leaves unparsed is one coarse rule with no copy of bash's quoting: a `${`, an optional `!`, a parameter, then a subscript or `=` / `:=` makes the tree untrusted, also where quoting means bash assigns nothing (`[[ a =~ '${A:=y}' ]]`, `$${A:=y}`, any subscript in a regex). Those fail closed (#119). **Reasons:** `${!name:=word}, which assigns a variable the walker cannot name`, `${name:=word} the parser did not read as an expansion` |
| Single quotes in the word of a double-quoted `${name:-word}` (also `=`, `+`, `?`, with or without `:`, and in a here-doc body that expands), which bash keeps as text and expands inside, while the grammar reads them as quoting, so a substitution or write in them is no node (`echo "${X:-'$(id)'}"`) | Rule 1: a single-quoted part, or a `$'…'` part that may decode to a `$` or backtick (bash decodes it, then expands; `$'a\tb'` cannot, nor can a `\\` before an ordinary character, `$'C:\\Temp'`, but one before anything else may escape what follows, `"${X:-$'\\'\$(id)}"` runs `id`, #106), of such an expansion's word (alone or in a concatenation, `"${X:-a'…'}"`) in double quotes or an expanding here-doc body makes the tree untrusted; unquoted, in a pattern or replacement word (`${X#'…'}`, `${X/a/'…'}`, also around a default nested there) or in a fresh `$(…)` the quotes quote, as in bash (#90). **Reason:** `single quotes in a double-quoted ${name:-word}, which bash expands` |
| A declaration hidden behind a prefix or quoting, so its assignment is not reported (`command export 'PATH=/x'`, `builtin readonly 'X=y'`, `"export" 'PATH=/x'`) | `command`/`builtin` prefixes and quoting of the command name are looked through (`command -v`/`-V` only looks up, so it gives no head; `declare -p`/`-f`/`-F` only display, so they record no assignment, options ending at `--` or the first operand); `declare`, `typeset`, `local`, `export`, `readonly` and `unset` behind them get the same checks and facts as without |
| Arithmetic on a run-time value (environment, argument, `read`, a command's output, or a variable changed by a function, `eval`, `cd` or `[[ =~ ]]` before the read) whose text holds a subscript with a substitution (`echo $((X))` with `X='a[$(id)]'`) | Rule 1, ultra-strict: arithmetic is trusted only when it is literal numbers. Any name, `$` or backtick in an arithmetic context (`$(( ))`, `$[ ]`, `(( ))`, `for (( ))`, `let`, `[[ ]]` numeric tests, `${…:off:len}`, also of `$#` and `$!`, which is read from the source because the grammar has no node for it, #17) or an array index (also compound-assignment keys, `{a[i]}>` descriptors, read from the source at its own offsets so that blanks before the first command don't hide one (#185), and element names given to builtins and `-v` tests, or that an unquoted expansion in a `test` may split into), any `-i` declaration, any declared value bash may reparse as a compound assignment (`declare -a "a=$X"`), any write to one of bash's integer variables (`RANDOM`, `OPTIND`, …), any declaration, destination or `unset` whose name the walker cannot read, any indirect `${!name}`, and any `coproc` (the walker does not look into the command it runs) make the tree untrusted. `$((RANDOM % 6))`, `${a[i]}` and `export "$x"` are untrusted too. **Reason:** `arithmetic on a value the walker cannot prove is a number` |
| A redirect on an `&&` or `\|\|` list the grammar takes for the whole list (`x && bash 0<f`), or a command behind `time` | The walk gives a list's redirect to its last command, as bash does; `command_head` looks through `time` |
| A huge or deeply nested line | Rule 5: `Limits` (8 KiB checked before encoding and parsing, a 4096-node work budget, 100 levels, 0.5 s of CPU time for a parse), else `ParseRefused`; the walk's assignment list is never reread per command, which the node count would not see: a prefix made `standalone` is swapped in place, and a `declare -p` dropping its records reads only the part of the list it and its substitutions added, never records of earlier commands. That part is read again by each enclosing `declare -p`, so this work is bounded by the line's records times the depth limit (#76). Text the caller walks again (the text of `bash -c '…'` or `eval '…'`) is a new walk with its own limits; `Walk.work` reports the nodes a walk used, so the caller can share one node budget across the outer walk and every nested one by passing what is left as `max_work` (#91, §8.4). That aggregate bound is the caller's to keep: `max_input_bytes`, `max_depth` and `max_parse_seconds` still apply per walk, and parsing is not charged to the budget: the size cap and the time limit bound it. The time limit is for short lines that take the parser exponential time (`[ a =~ b ]\|` 30 times); it overruns by the parser step it is in (#226, §8.4). The scans of the whole tree are not charged either: the depth limit is checked before the first one (#173), and they have a count of their own, 64 nodes per byte of the line, so nesting cannot make them quadratic (#191, §8.4) |
| A character the parser cuts in two (a lone surrogate, which Python makes from bytes that are not UTF-8), so that decoding a node raises something a caller does not catch | A check that only searches text decodes it leniently; a fact is decoded exactly or the line refused with `ParseRefused` (#214). Tests: `test_a_lone_surrogate_does_not_make_the_walk_raise`, `test_a_word_cut_inside_a_character_is_refused` |
| Input echoed through an error | `ParseRefused` messages are fixed text |
| An expansion in a pattern, a regex or a `${x:-word}` that the grammar keeps as text (`${x#$(id)}`, `` ${x:-`id`} ``, `[[ a =~ ${x:Y} ]]`), so the walk reports neither its command nor its arithmetic | Rule 1: a substitution, arithmetic, or a `${…}` that may evaluate something makes the tree untrusted when no node holds it. The scan does not read quoting inside such text, so a quoted one (`${x#'$(id)'x}`) may be flagged too, which fails closed (#165). The scan and the arithmetic rule find an expansion by its `$` or backtick, not by its node's start: in double quotes the node may begin with the blanks before it (`"$a ${!x}"`), and an expansion the walk reads there is no finding (#203). **Reason:** `expansion in text the parser did not read` |

## 14.6 Abuse-case tests

In `tests/test_core.py`: every Rule 1 form (`test_rule1_*`); removing any one handler or
skipping a node's children must refuse the walk, for every node kind in the pinned
grammar (`test_rule2_removed_handler_is_refused`, `test_rule2_skipped_children_are_refused`);
inputs at and over the size cap, deep nesting and long chains (`test_rule5_*`); and
inputs that hold control characters in refused lines (`test_refusals_never_quote_the_input`).

## 14.7 Threat → test map

| Threat | Mitigation | Test |
|---|---|---|
| A line the grammar cannot parse, words it joins, an extended pattern | Rule 1 | `test_rule1_names_each_feature`, `test_every_reason_has_a_line_that_gives_it`, `test_rule1_a_lone_dollar_joined_to_the_next_word_is_untrusted`, `test_a_lone_dollar_hides_no_command`, `test_a_command_after_an_operator_argument_is_not_hidden`, `test_an_operator_the_grammar_reads_as_bash_does_stays_trusted` |
| Text the grammar leaves out | Rule 1 | `test_text_the_grammar_leaves_out_is_untrusted`, `test_text_the_walk_reads_elsewhere_is_not_left_out` |
| A command named `{}` | Rule 1 | `test_a_command_named_by_empty_braces_is_not_missed`, `test_braces_the_grammar_reads_as_bash_does_stay_trusted` |
| A `!` joined to the command | Rule 1 | `test_a_bang_joined_to_the_command_is_not_dropped`, `test_a_bang_that_negates_stays_trusted` |
| A here-doc read from the wrong place | Rule 1 | `test_rule1_names_each_feature`, `test_heredoc_body_starts_after_the_line_its_operator_is_on` |
| A backtick substitution read as written | Rule 1 | `test_rule1_names_each_feature`, `test_backticks_without_a_removed_backslash_stay_trusted` |
| `${…@P}`, `${ cmd; }` | Rule 1 | `test_rule1_names_each_feature` |
| A `[ … ]` test read as an expression | Rule 1 | `test_rule1_shell_operator_inside_a_bracket_test`, `test_rule1_bracket_edges_and_split_redirects`, `test_rule2_bracket_test_the_walker_cannot_split_fails_closed`, `test_rule1_test_operands_inside_a_bracket_test_are_trusted` |
| A `[[ … ]]` test or construct word bash splits otherwise | Rule 1 | `test_rule1_names_each_feature`, `test_common_regexes_with_expansions_stay_trusted` |
| An assignment to a name that is no identifier | Rule 1 | `test_rule1_assignment_to_a_non_identifier_is_untrusted`, `test_assignment_to_a_non_identifier_is_a_command_and_untrusted`, `test_a_name_with_a_letter_outside_ascii_is_not_proven` |
| Quoted text bash evaluates later | Rule 1 | `test_rule1_names_each_feature`, `test_quoted_substitutions_in_arithmetic_are_untrusted`, `test_rule1_quoted_text_is_trusted` |
| A write to a variable bash runs as code, or to `BASH_XTRACEFD` | Rule 1 | `test_rule1_names_each_feature`, `test_every_write_to_a_named_variable_is_untrusted`, `test_a_word_that_only_names_a_variable_writes_nothing`, `test_a_write_the_words_do_not_show_is_untrusted`, `test_a_special_variable_set_by_a_loop_or_a_default_is_untrusted`, `test_bash_xtracefd_closes_a_terminal_stdin_and_is_untrusted` |
| A command that changes what a later name runs | Rule 1 | `test_rule1_names_each_feature`, `test_rule1_enable_listing_stays_trusted` |
| A command behind an unreadable prefix or a `coproc` | Rule 1 | `test_rule1_names_each_feature`, `test_rule1_coproc_is_untrusted`, `test_rule1_coproc_only_where_bash_reserves_it` |
| A command that changes how bash reads the rest | Rule 1 (ADR-0010) | `test_rule1_options_that_change_reading_are_untrusted`, `test_rule1_harmless_options_stay_trusted`, `test_rule1_unseen_code_before_other_commands_is_untrusted`, `test_option_changes_are_real_and_untrusted` |
| A stdin fact in an untrusted tree | Rule 1 | `test_rule1_untrusted_tree_proves_no_stdin` |
| A `[[ … ]]` operand lost, or a here-doc body read from the wrong line | position classing, here-doc start | `test_construct_words_are_published_with_their_role`, `test_rule1_names_each_feature`, `test_heredoc_body_starts_after_the_line_its_operator_is_on` |
| A command the walk never reports | Rule 2 | `test_rule2_one_invocation_per_simple_command`, `test_rule2_every_kind_has_a_handler`, `test_rule2_removed_handler_is_refused`, `test_rule2_skipped_children_are_refused`, `test_walk_reaches_every_simple_command`, `test_rule2_bracket_test_is_an_invocation_of_bracket`, `test_rule2_bracket_test_in_any_position`, `test_rule2_bracket_test_the_walker_cannot_split_fails_closed`, `test_an_assignment_after_a_descriptor_read_as_the_command_is_untrusted`, `test_a_here_string_descriptor_hides_no_command` |
| A non-literal word reported literal | Rule 3 | `test_rule3_literal_flag`, `test_declaration_operands`, `test_construct_words_with_an_expansion_are_not_literal`, `test_construct_words_are_published_with_their_role`, `test_patterns_are_not_literal_when_the_line_may_set_nocasematch` |
| A name moved by an empty argument | arguments that may split | `test_an_argument_that_may_move_a_destination_is_arithmetic`, `test_bash_evaluates_a_name_an_empty_argument_moved` |
| A word part reported literal that bash does not output as written | Rule 3 | `test_word_parts_examples`, `test_word_parts_invariants`, `test_literal_parts_appear_in_what_bash_makes` (also with `globstar`; the #73 forms, generated paths over files it creates and expansions that end in `\`), `test_literal_parts_do_not_prove_the_word_survives` (in `tests/test_word_parts.py`, against the bash on `PATH`) |
| A wrong stdin fact | Rule 3 | `test_rule3_stdin_sources`, `test_rule3_path_stdin_keeps_its_redirect`, `test_unreadable_targets_are_marked`, `test_command_head_and_stdin_rewiring`, `test_literal_heredoc_feed_keeps_leading_blank_space`, `test_literal_heredoc_feed_is_what_bash_sends`, `test_a_command_after_a_pipeline_reads_the_shell_s_stdin`, `test_exec_changes_the_stdin_of_what_runs_after_it`, `test_moving_descriptor_0_away_closes_the_shell_s_stdin`, `test_stdin_is_where_bash_reads_from` (differential) |
| A reserved word read as the command | reserved command words | `test_a_reserved_word_read_as_the_command_is_untrusted`, `test_bash_runs_the_command_after_a_reserved_word` |
| A word lost to a descriptor | descriptor syntax | `test_words_next_to_redirects_are_kept`, `test_a_word_split_by_a_line_continuation_is_one_word` |
| A line continuation removed where bash keeps it | continuations removed before parsing | `test_a_continuation_in_a_heredoc_delimiter_is_untrusted`, `test_a_continuation_no_tree_shows_is_walked_as_written_and_untrusted`, `test_a_continuation_in_a_span_the_tree_keeps_is_walked_as_written`, `test_removing_continuations_drops_no_reason`, `test_normalized_words_keep_their_spelling_and_rule3`, `test_words_across_line_continuations_are_bash_s` |
| A word lost under a redirect | operands after the target | `test_words_after_a_redirect_target_stay_operands`, `test_words_after_a_heredoc_delimiter_stay_the_commands`, `test_a_dash_before_a_heredoc_is_an_argument`, `test_words_after_a_heredoc_delimiter_with_no_command_are_untrusted`, `test_redirect_operands_leave_out_descriptors`, `test_redirect_closes_and_escaped_boundaries_are_untrusted`, `test_plain_closes_and_descriptors_stay_trusted` |
| A prefix assignment kept in the shell | prefix only before a literal word | `test_prefix_before_words_that_may_expand_to_nothing_is_standalone`, `test_a_command_filed_under_a_redirect_after_a_split_prefix_is_found` |
| A variable write that is no assignment node | loop and default-expansion writes | `test_writes_through_loops_and_default_expansions_are_reported`, `test_writes_the_walker_cannot_name_are_untrusted` |
| Single quotes kept as text in a double-quoted default word | kept quotes | `test_writes_the_walker_cannot_name_are_untrusted`, `test_a_decoded_backslash_that_may_escape_what_follows_is_untrusted` |
| A prefixed declaration | prefix look-through | `test_declarations_behind_command_and_builtin` |
| Arithmetic on a run-time value | unproven arithmetic reads | `test_arithmetic_on_unproven_values_is_untrusted`, `test_a_substring_of_a_special_parameter_is_arithmetic`, `test_arithmetic_on_literal_numbers_is_trusted` |
| Command splits and literal words that bash, shfmt or bash's reprint read differently | differential test | `test_generated_lines_agree_with_the_oracles`, `test_escape_is_detected` (with `BASHWALKER_DIFFERENTIAL=1`) |
| Wrong redirect facts | redirect facts | `test_redirect_facts` |
| Slow or deep input | Rule 5 | `test_rule5_inputs_at_the_cap_are_walked`, `test_rule5_over_cap_is_never_parsed`, `test_rule5_a_line_the_parser_needs_exponential_time_for_is_refused`, `test_rule5_the_parse_budget_is_the_callers`, `test_rule5_work_and_depth_budgets`, `test_rule5_limits_are_the_callers`, `test_rule5_walk_reports_the_work_it_used`, `test_rule5_prefix_reclassification_is_linear`, `test_rule5_deep_nesting_is_refused_before_any_scan`, `test_rule5_the_scans_outside_the_walk_are_bounded`, `test_rule5_repeated_brackets_are_linear`, `test_rule5_repeated_time_is_linear` |
| Input in a refusal | fixed messages | `test_refusals_never_quote_the_input` |
| An expansion the grammar keeps as text | unread expansions | `test_an_expansion_in_text_the_parser_did_not_read_is_untrusted`, `test_a_blank_before_an_expansion_hides_no_finding` |

## 14.8 Residual and accepted risks

- **What a line runs later is not in the line.** A non-literal command word (`"$cmd" x`, which may be any command, `eval` or `let` included), a script file, `python -c '…'`, `eval`'s
  argument, an alias, or a function defined outside the line: the walker reports the
  command (`eval`, `source`, `.` and `trap` are listed in `SHELL_RUNNERS` and
  `CODE_LATER`) but not what it will run. A caller that must know treats these commands
  as opaque.
- **tree-sitter itself.** A memory-safety bug in tree-sitter or the compiled grammar is
  fixed upstream; the exact pin limits exposure to reviewed releases. One that `walk()`
  reaches is still reported to this project (SECURITY.md), which moves the pin and
  publishes an advisory.
- **The fuzzer's findings are public.** `fuzz.yml` fuzzes `walk()` weekly (#196) with a
  read-only token and no outside input. The line it fails on is in the log and an artifact,
  which anyone can read, possibly before there is a fix. This is accepted: the target is
  public, so anyone can run it and find the same. Such a finding is handled as disclosed
  ([SECURITY.md](../../../SECURITY.md#fuzzing)); one found outside the workflow is reported
  privately.
- **Run-time state.** The walker sees text, not the shell it will run in: the cwd,
  `HOME`, the current branch, defined functions and aliases are the caller's to check. For
  arithmetic this includes an integer attribute an earlier command gave a variable (every
  value assigned to it is then evaluated) and `RANDOM`, `SECONDS` and the like unset
  earlier, which lose their numeric meaning: a persistent session has no guarantee (§3.2).
- **Machine-local Claude Code settings can leak secrets.** Claude Code saves each command
  approved with "don't ask again" verbatim, tokens included, to `.claude/settings.local.json`.
  The repository ignores it at any depth, and `.pre-commit-config.yaml` refuses to commit it
  (or a suffixed copy), `CLAUDE.local.md`, `.credentials.json` or `.env` in any letter
  case even when force-added, and runs gitleaks on staged content. Activation
  (`.secret-guard/activate.sh`) refuses unless every worktree resolves `core.hooksPath` the
  same way, so a per-worktree setting or an `includeIf` cannot route a worktree around the
  hook; `.secret-guard/test-activate.sh` exercises these scenarios. Residual: git hooks are not cloned, so
  the guard runs only in a clone where it was activated (the header of `.pre-commit-config.yaml`: the hook reads copies of the
  config and the gitleaks policy taken from the default branch and refuses a checked-out or
  staged `.gitleaksignore` and ignores `gitleaks:allow` comments, so a checked-out branch cannot redefine them), and
  `git commit --no-verify` skips it. The remaining accepted limits are listed in the
  header of `.secret-guard/activate.sh`, among them a conditional include that starts to
  match only after activation, and gitleaks rules that need a file's path, which do not
  fire on the staged-blob pass. GitHub push protection is the backstop for a public
  repository; a private repository on a personal account has none.

## 14.9 Gaps and their disposition

- **Rule 1 is checked by sampling, not proven complete.** The differential test
  (`tests/test_differential.py`, CI job `differential` on bash 5.1–5.3) compares the
  walker with `bash -n`, shfmt and bash's own `declare -f` reprint (in bubblewrap) on
  generated lines: command splits and literal words. It finds forms by sampling, so one
  its generator does not produce can still be missing, and on
  generated lines it does not compare stdin, redirect or assignment facts; stdin is compared
  on a fixed list of lines, the others only by the unit tests.
- **Execution preconditions.** The facts hold for a line run on its own in a new shell the
  caller starts for it, under the preconditions listed in
  [§3.2](03-context-and-scope.md#preconditions-for-the-facts). A caller that runs lines in a
  shell that outlives them, or in an interactive one, or with a piped stdin it does not
  account for, gets no guarantee. A line that changes one of these settings itself is
  untrusted (ADR-0010).
- **Bash releases outside 5.1–5.3 are not covered.** Their facts can differ (architecture
  §1.5); a caller whose bash is older or newer gets no guarantee. Bash 5.0 is planned (#29);
  releases older than 5.0 will not be supported. Draft proposal 0001
  (#27) designs support for several versions. When it is implemented, the caller's statement
  of which bash runs the line becomes a trusted input, and this section gains an entry for it.
- **Known misreads in the latest release, 0.4.1.** In a trusted tree, 0.4.1 gives a wrong fact
  for these lines:

  | Issue | Example | What bash does |
  |---|---|---|
  | #254 | `cat - <<E` | Passes `-`; the walk reports `cat` with no argument |
  | #255 | `rm a \ b` | Passes ` b`, with the blank; the walk reports `b` |
  | #256 | `{}; ls` | Runs a program named `{}`; the walk reports only `ls` |
  | #257 | `!"ls" a` | Runs `!ls`; the walk reports `ls` as the command |
  | #258 | `echo ${v:-$((1))}` | Computes a number; the walk also reports a command `1` |

- **Known misreads on `main`:** #258.

  Both lists name only misreads that make a trusted tree wrong. A misread is listed here
  when its issue is filed, and in a table under the latest release if that has it
  too, with an example of each. It leaves this list when its fix merges, and the table with
  the release that has the fix (CONTRIBUTING.md, "Releasing"). SECURITY.md then says which
  versions it affects.
