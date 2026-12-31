# Threat model: bashwalker

Reviewer-facing summary of what an attacker can reach and how bad each outcome is, for
security reviewers and scanners. The full, living threat model is
[architecture §14](../docs/design/architecture/14-threat-model.md). Where this file and §14
differ about what exists in code today, this file describes the code and §14 describes the
design it is growing into. A change that adds an untrusted input or moves a trust boundary
updates both in the same PR.

## What this project does

bashwalker is a Python library with one entry point: `walk(line)` parses a bash command
line with the pinned tree-sitter-bash grammar (`src/bashwalker/`) and returns a
`Walk`, one `Invocation` per simple command with its words (each marked literal or not),
assignments, redirects and stdin, plus the features that make the tree untrusted. Callers
make security decisions on these facts: nl-shell's policy gate decides whether a
model-proposed command runs, and pdca-harness's STOP guard whether an agent's `git` or
`gh` call is allowed. bashwalker itself runs nothing and decides nothing.

## Where untrusted input enters

Treat all of the following as attacker-controlled:

1. **The command line passed to `walk()`**, every byte of it. It is written by a language
   model, an agent or a person, any of whom may be trying to get a command past the
   caller's policy. It is parsed by tree-sitter-bash (third-party, native code) and then
   walked by `walker.py`.

2. **An issue's title and body**, in `.github/workflows/triage-priority.yml`. Anyone can
   open an issue. The `classify` job passes the text to a language model as data with a
   read-only token; the `apply` job holds `issues: write`, runs no model, checks every label
   in the model's plan against `labels.json` and writes only labels, an assignee and one
   comment. Issue text never reaches a shell. A way to make it write anything else, or
   reach a shell or a token, is in scope.

3. **The release path**, `.github/workflows/release.yml`, the only way to PyPI. PyPI trusts
   uploads from this repository, that workflow and its `pypi` environment (trusted
   publishing, no stored token). It runs only by hand from `main`, on a commit whose `ci`
   push run passed (with dependencies from a hash-locked file, `.github/ci/`), and refuses unless the `pypi` environment has a required reviewer and
   a branch rule (`.github/release/preflight.py`); the upload waits for the maintainer's
   approval. Each job holds only the permissions it needs: `attest` signs Sigstore
   build-provenance attestations, `publish` holds the PyPI identity token, `release` alone
   can write to the repository. A re-run uploads only files PyPI lacks and refuses one PyPI
   holds with another hash, and the GitHub release refuses a `vX.Y.Z` tag on another
   commit (`.github/release/release_steps.py`). The release is read, filled and published
   by the ID its creation returned, never by tag: uploads go to that draft's own upload URL,
   which must name this repository and that ID, so another draft with the same tag is never
   touched. A way to publish a file this workflow did
   not build and test, from a commit other than the one that passed `ci` on `main`, or
   without the environment approval, is in scope.

Trusted: the pinned grammar release (changed only by a reviewed pin), the `Limits` the
caller passes, and the caller's own handling of the facts.

Already in place from the template: `.github/workflows/welcome-first-time-contributor.yml`
runs on `pull_request_target`, so it holds a token with `pull-requests: write` (its only
permission) while handling a pull request from any fork. The PR's code, title, body and
branch name are attacker-controlled. The workflow never checks the PR out and never
interpolates the event payload into its script; it reads only the author's login and the
PR number from the payload and posts a fixed comment. A change that adds an
`actions/checkout` step or a `${{ github.event` expression to that workflow is in scope.

## What must hold

- **No wrong fact looks proven.** Every simple command bash would run in the line appears
  as an `Invocation` (also inside substitutions, functions and here-doc command lines, and
  a `[ … ]` test as the command `[`); a
  word marked `literal` is one bash does not expand, also in `Walk.construct_words` (the
  words of `for` lists, `case`, `[[ … ]]`, array assignments and here-doc bodies; every
  word bash reads as a `[[ … ]]` operand is there, whatever the grammar labels it, #74), where a
  pattern word is literal only when it matches its own text (never under a possible
  `nocasematch`) and a regex word never is; a literal word part (`Word.parts`) is text
  bash puts in the word as written, never a variable name, a substitution's command text
  or a decoded escape, nor a `/` after a part that may glob (pathname expansion may drop
  or collapse it) or a quoted pattern character an expansion's trailing `\` may
  activate; a stdin other than `unknown` is where bash really reads from (a command after a
  pipeline, `a | b | c && d`, reads the shell's own, #205), and a literal
  feed holds exactly the bytes bash sends (a here-doc body with its leading blank lines
  and indentation, #70). When the walker cannot prove a fact it reports the worst case
  (`Walk.untrusted`, a non-literal word, `unknown` stdin) or raises `ParseRefused`.
  It raises nothing else, whatever characters the line holds (#214).
- **A reserved word is no command name.** Where the grammar takes one for the command
  (`! ! git push`, `time if a; then b; fi`), the tree is untrusted (#167).
- **`exec` changes stdin only where it reaches.** After an `exec` with a redirect that may touch
  descriptor 0, the commands after it in the same shell environment have `unknown` stdin; one
  in a subshell ends with it, one in a loop or a function body reaches further (#202). A redirect that
  moves descriptor 0 away (`: 3<&0-`) counts the same on any command (#206).
- **The shell's stdin is not closed unseen.** Any write or `unset` of `BASH_XTRACEFD`,
  whose `unset` closes the descriptor it names, makes the tree untrusted. A word that
  only spells the name (`echo BASH_XTRACEFD`) is no write (#39).
- **What a command name runs is not changed unseen.** `hash -p`, `enable` other than a
  listing (only `-a`, `-p`, `-s`, `-n` with no name and no `--`), and writes to
  `BASH_CMDS` or `BASH_ALIASES` make the tree untrusted.
- **Expansions the parser did not read are flagged.** The grammar keeps a pattern or a
  regex as text; a substitution, arithmetic or evaluating `${…}` in it makes the tree
  untrusted (`echo ${x#$(id)}`, #165). An expansion the walk reads is no finding, also after
  a blank in double quotes (`"$a $(date)"`, #203).
- **Grammar disagreements are flagged.** A line that tree-sitter-bash reads differently
  from bash gives a non-empty `Walk.untrusted`, never a clean tree.
  That includes the end of a `[[ … ]]` test bash reads elsewhere (`[[ -1 ]]#x`,
  `[[ ]] ]]`, `]]` as a command name) and a `#` comment where an operand belongs
  (#82). So does a `\$`, `\\` or backslash-newline inside a backtick substitution (and `\"`
  in one in double quotes):
  bash drops that backslash before it parses the inner command, also inside single
  quotes there, so `` `echo "\$HOME"` `` expands `$HOME` (#122).
  A lone `$` before a blank, which the grammar joins to the next word, is flagged too:
  `<<<$ echo ran` runs `echo` (#143).
  So is what follows an argument `==` or `=~` where the grammar reads it as a regex, up to a
  later `)`, `]` or `}`: `(echo == a; touch x)` and `echo == a; touch x ]` run `touch`
  (#250).
- **A `-` before a here-doc is an argument.** The grammar leaves it out of the tree or reads it
  as part of the operator; the walk gives it back (`python3 - <<E`, `cat a -<<E`, #254).
- **Text in no node is flagged.** Anything but blanks that the grammar leaves out between two
  nodes gives a non-empty `Walk.untrusted`: the escaped blank of `rm a \ b` (#255).
- **An empty brace group is flagged.** `{}` is a word to bash, which runs a command of that
  name (#256).
- **A `!` joined to the command is flagged.** `!"ls" a` runs `!ls`; the grammar reads a
  negated `ls` (#257).
- **Redirect words bash reads otherwise are flagged.** A word after a close (`>&-`,
  `<&-`), which has no target (`0>&- y` passes `y`), and a descriptor after an escaped
  metacharacter (`\;0>&-` is the word `;0` and a close of stdout) give a non-empty
  `Walk.untrusted` (#84). A line continuation is removed before parsing, as bash
  does (#118): a descriptor it runs through is read (`1\<newline>2>x` is descriptor
  12), and the line stays untrusted. Where the first tree cannot show what bash keeps
  (a `=~` regex, a backtick substitution), the line is walked as written and gets its
  own reason; the scan runs on the line as written, so no reason is dropped.
  The arithmetic checks read the joined line, a command's words included; a line walked as
  written, where no join is proven, gets their reason outright (#241).
- **Assignments to non-identifiers are flagged.** A `NAME=value` word whose name is not a
  bash identifier (`сurl=1 ls`, `1a=1 ls`), which bash runs as the command word, gives a
  non-empty `Walk.untrusted` (#57). So does such a word after a prefix the grammar split
  (`A=(x)y Aé=1 printf ok`), which stays the command, not a dropped prefix (#113). Any
  command after such a prefix is flagged: the grammar names the value's `y` as the command,
  so no check that reads the command from the tree holds (#114).
- **Variable writes are reported.** The name of a `for` or `select` loop (and `select`'s
  `REPLY`) and the name in any `${name=word}` or `${name:=word}` are in
  `Walk.assignments`, as `variable_assignment` nodes are; a write whose name the walker
  cannot read (`${!x:=y}`, one in a `=~` regex) gives a non-empty `Walk.untrusted` (#90).
  In text the grammar leaves unparsed, one coarse match finds these: `${`, an optional `!`,
  a parameter, then a subscript or `=` / `:=`. It ignores quoting, so it also flags text
  where bash writes nothing (`[[ a =~ '${A:=y}' ]]`, a subscript read in a regex,
  `$${A:=y}`); those fail closed (#119).
- **A descriptor read as the command name is flagged** when an assignment follows it:
  `0<<<w B=2 ls` runs `ls`, and the grammar files `B=2` as an argument of `0` (#160).
- **Quotes bash keeps as text are flagged.** Single quotes in the word of a double-quoted
  `${name:-word}` (`"${X:-'$(id)'}"`), which bash expands inside while the grammar reads
  them as quoting, give a non-empty `Walk.untrusted` (#90).
- **Options that change reading are flagged.** A line that sets history expansion, POSIX
  mode, `keyword` or turns off `interactive_comments` (by `set`, `shopt` or a mode variable
  such as `POSIXLY_CORRECT`), or runs unseen code (`eval`, `source`, a trap) before another
  command, gives a non-empty `Walk.untrusted` (ADR-0010).
- **Coprocesses are flagged.** A `coproc` where bash reserves the word (first in a command,
  or after a reserved `time`) gives a non-empty `Walk.untrusted` (#26).
- **Bounded work.** Input over the size cap is refused before it is parsed; a parse has a
  limit on its CPU time, since some short lines take the parser exponential time, and can
  overrun it by the one parser step it is in (#226); the walk has a
  node budget and a depth limit, which is checked before any scan of the tree, since the
  node budget does not count the scans (#173); the scans have a count of their own, 64
  nodes per byte of the line (#191). Updates to the walk's assignment list, which the node
  budget does not count, never reread the records earlier commands put there (a prefix
  made `standalone`, a `declare -p` dropping its records). Nested `declare -p` commands
  each reread their own substitutions' records, so that work is bounded by the records
  times the depth limit (#76).
- **Nested walks share a budget only if the caller keeps it.** Text walked again (`bash -c
  '…'`, `eval '…'`) is a new walk with its own limits. `Walk.work` reports the nodes a walk
  used, so a caller can pass what is left as the next walk's `max_work` (#91). The size cap
  and depth limit still apply per walk, and parsing is bounded by the size cap and the
  limit on its time, not charged to the node budget.

"bash" here means the supported releases, today bash 5.1, 5.2 and 5.3 (the ones the
differential test runs on).
- **Refusals never quote the input.**

A finding that breaks one of these is in scope even if no current caller is affected:
the facts are the contract.

## Components that matter most

In order: `untrusted_features` (Rule 1), the walk and its handlers including
`_check_walk` (Rule 2), `lex_word` and the stdin logic (`_stdin_after`,
`may_rewire_stdin`, Rule 3), descriptor and redirect handling, then `Limits` (Rule 5). All
are in `src/bashwalker/`.

Lower priority: `scripts/build_bash.py` (test tooling), the GitHub workflows.

Out of scope: tree-sitter and tree-sitter-bash themselves (report a grammar bug only if
bashwalker's use of it turns it into a wrong fact that looks proven, and a memory-safety bug
only if `walk()` reaches it); policy built on the
facts by a caller; a disagreement that shows only with a bash release outside the supported
ones (5.0 until #29 adds it, or a newer release not yet added), which is a version-support
request (draft proposal 0001). Releases older than 5.0 are not supported.

## Known gaps: do not report these on their own

- Misreads that are already filed are listed in architecture §14.9, both those in the latest
  release and any still open on `main`.
- The facts hold for a line run on its own in a new, non-interactive bash with no startup
  files and a clean environment, and `terminal` stdin means the stdin the caller gave that
  bash. The exact preconditions (build, flags, locale, excluded variables) are listed in
  [architecture §3.2](../docs/design/architecture/03-context-and-scope.md#preconditions-for-the-facts).
  A report that needs one of these settings changed, or that only says `terminal` may be a pipe, is a
  precondition the caller guarantees, not a broken fact. A line that changes one of these
  settings itself makes the tree untrusted from 0.1.2 (ADR-0010, GHSA-hc72-48v8-pvg7); a way
  past that rule within the line is in scope.
- The weekly fuzzer (`.github/workflows/fuzz.yml`, #196) publishes the line it fails on, in
  its log and an artifact, possibly before there is a fix. That is accepted, since anyone can
  run the same public target; SECURITY.md, "Fuzzing", says how a finding is handled. The
  workflow has a read-only token and takes no outside input.
- Rule 1 lists the grammar disagreements found so far; the differential test checks it
  against bash, `bash -n` and shfmt by sampling generated lines, not exhaustively. A new
  disagreement that gives a wrong fact without being flagged is in scope.
- Arithmetic is trusted only when it is literal numbers (#6, #12): any name, `$` or
  backtick in an arithmetic context or array index (compound-assignment keys and `{a[i]}>`
  descriptors included, also after blanks that start the line, #185), any `-i` declaration, any declared value bash may reparse as a
  compound assignment, any unquoted expansion in a `test`, any write to one
  of bash's integer variables (except by `wait -p`, which unsets it first), any declaration or destination name the walker cannot
  read, any indirect `${!name}` and any `coproc` are flagged. Arithmetic run by `eval`, `source` or a
  callback is the caller's (the walker reports those commands, not what they run); a
  hidden command reached through arithmetic in one line otherwise is in scope.
  An argument of `read` or `mapfile` that may give no word or several is flagged too, since
  it moves the name they write (`read -p $x -p 'a[X]'`, #168).
- An assignment before command words that may all expand to nothing (`PATH=… $(true)`,
  #28, first reported as nl-shell#212) is reported `standalone`, since bash then runs no
  command and keeps it in the shell; before 0.2 it was a `prefix`. Only a literal word
  proves a command runs. A `prefix` role bash does not agree with is in scope.
- What a command runs later (`eval`'s argument, `source`d files, `python -c`, aliases,
  functions defined elsewhere) is not in the line. The walker reports the command, not
  what it runs.
- The pre-commit secret guard (`.pre-commit-config.yaml`: machine-local Claude Code settings,
  credential files, gitleaks) runs only in clones where it was activated (the hook reads copies of the config
  and the gitleaks policy taken from the default branch) and is skipped by `git commit --no-verify`. The limits listed under "Known limits" in
  `.secret-guard/activate.sh` are known gaps too. A way to get a secret committed past an
  *active* guard is in scope.

## How to exercise it

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest
.venv/bin/python -c 'import bashwalker; print(bashwalker.walk("cat <<E | sh\nid\nE"))'
```

## How we rate severity

- **Critical:** a command bash runs is missing from `invocations`, or a word bash expands
  is marked literal, in a tree reported as trusted.
- **High:** another wrong fact that looks proven in a trusted tree (a stdin, a redirect's
  descriptor or target, an assignment's role), or an unflagged grammar disagreement.
- **Medium:** unbounded time or memory within the limits; a refusal that quotes the input.
- **Low:** a fact reported as worst case that could have been proven (a safe line reported
  as untrusted), or a wrong fact in a tree reported as untrusted: callers treat that whole walk as
  the worst case, so its other facts are best-effort (architecture §8.1).

A clean reproducer matters more than a severity label. The best form is a failing test in
the style of the existing ones.
