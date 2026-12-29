# Security policy

bashwalker is early software (0.x). Its API isn't stable yet, but it makes one
security promise: a fact `walk()` reports as proven holds for bash, in the
supported versions (today 5.1–5.3 at the patch levels CI tests: 5.1.16, 5.2.37 and 5.3.20;
see architecture §1.5). Other patch levels of those releases are expected to agree but are
not tested; a disagreement on one is in scope. Also, the facts hold for a line run on its own in a new shell the caller starts for it, `env -i VAR=… bash --norc --noprofile -c "$line"`: a bash built without `--enable-strict-posix-default`, no other option flags, not started as `sh`, with messages in the C locale (`LC_ALL` unset or `C`, and `LC_MESSAGES=C`) so `$"…"` is not translated, and none of the caller's variables one bash runs as code or reads as options (`PS0`–`PS4`, `PROMPT_COMMAND`, `BASH_ENV`, `ENV`, `MAILPATH`, `FCEDIT`, `EDITOR`, `BASHOPTS`, `SHELLOPTS`, `POSIXLY_CORRECT`, `BASH_COMPAT`, `histchars`, `BASH_XTRACEFD`) or an exported function (`BASH_FUNC_…`). Such a shell has history expansion, POSIX mode, `keyword` and alias expansion off, `interactive_comments` on, every other option at bash's default, and no function, alias or trap. A shell that has already run another line carries that line's state into the next (functions, aliases, options, traps, `exec` redirections, variables, the working directory), which the next walk does not see; for such a shell, or an interactive one with startup files, the facts do not hold. `terminal` stdin means the stdin the caller gave bash
(architecture §3.2). The known exceptions, in the latest release and on `main`, are listed
in [§14.9](docs/design/architecture/14-threat-model.md#149-gaps-and-their-disposition),
each with its issue. Its callers
decide whether a command runs based on those facts; nl-shell and pdca-harness are the first,
with their integrations in progress. We want to hear about anything that breaks the
promise, including flaws in the design itself.

Versions before 0.1.1 can report a line as trusted while bash runs a command hidden in
arithmetic. Versions before 0.1.2 can report trusted facts for a line that changes how bash
reads its later commands (GHSA-hc72-48v8-pvg7). Versions before 0.1.3 can report a trusted
line in which `enable -n` makes a builtin's name run a program from `PATH` (#34). Versions
before 0.1.4 can report `terminal` stdin for a line whose write and `unset` of `BASH_XTRACEFD`
closes that stdin (#35). Versions before 0.2 can report an assignment as a one-command prefix
where bash keeps it, `PATH=… $(true)` (#28), or where bash runs that word as the command,
`сurl=1 ls` (#57); they give no invocation for a `[ … ]` test (#30) and wrong facts for a
`coproc` (#26). Versions before 0.2.1 can report a word as literal that bash
expands inside a backtick substitution (#122), and the wrong command for a line where an
assignment's name is not a bash identifier (#113). Versions before
0.3.0 can hide a command or report the wrong one in a trusted line: after a redirect to a lone
`$` (#143), after an assignment whose value the grammar splits, `A=(x)y cmd` (#114, #124,
#159), after a here-string on a descriptor, `0<<<w B=2 cmd` (#160), inside an expansion in a
pattern, a regex or a default word, `${x#$(cmd)}` (#165), after a repeated `!` or a `time`
before `!` or a compound command (#167), and in a variable's value that `read` or `mapfile`
(#168) or a redirect's descriptor after leading blanks (#185) evaluates as an index. Versions
before 0.3.1 can report the wrong stdin for a command after a pipeline of three or more
stages (`a | b | c && d`) or after a here-doc's command (#205), and for the commands after a
redirect that moves descriptor 0 away, `: 3<&0-` (#206). Versions before 0.4 can hang on a
short line, such as `[ a =~ b ]|` repeated 30 times (#226). Use the latest version, and until
0.4.0 is out run `walk()` with a time limit of your own if untrusted people choose the line.

The threat model (assets, trust boundaries, adversaries and the attacks the project must
withstand) is maintained with the design documentation: see
[architecture §14](docs/design/architecture/14-threat-model.md).

The project relies on **coordinated disclosure** and free, continuous tooling: Dependabot
security updates, GitHub secret scanning and CodeQL code scanning run on every push, and
[OpenSSF Scorecard](https://scorecard.dev) rates the repository's practices weekly. GitHub
Actions are pinned to commit hashes, and CI installs its dependencies from hash-locked
files. The walker is also checked against bash 5.1–5.3 itself:
the differential test compares it with `bash -n`, shfmt and bash's own reprint on
generated command lines in every pull request. Reporters are credited, and
we will work with you on a disclosure timeline.

**Safe harbor.** We will not pursue or support legal action against researchers acting in
good faith under this policy: accessing only their own data, avoiding privacy violations,
service disruption and data destruction, and giving us reasonable time to fix the problem
before public disclosure.

## Reporting a vulnerability

Please report suspected vulnerabilities **privately**, not in a public issue or pull
request. Use **Report a vulnerability** on the repository's
[Security tab](https://github.com/getwyrd/bashwalker/security/advisories/new), or
email **policy@getwyrd.dev**, with:

- a description of the issue and its impact,
- the steps or proof of concept needed to reproduce it, and
- the affected version or commit.

We will acknowledge your report and keep you informed as we investigate.

## Fuzzing

A weekly workflow ([`fuzz.yml`](.github/workflows/fuzz.yml)) fuzzes `walk()`. Its log and the
input it fails on are public, and anyone can run the same target, so a finding counts as
disclosed from the start. A maintainer treats a crash, a stall or a refusal that quotes the
input as a vulnerability: it gets at least priority P1, a fix with a test made from the input,
and an advisory for the releases it affects. If you find one by running the fuzzer yourself,
please report it privately, as above.

## Scope

Until a format or interface is marked stable, behavioural changes to it are expected and
are not in themselves security issues.

**In scope:**

- A command line where `walk()` reports a fact as proven that a supported bash version
  (5.1–5.3) doesn't agree with, and the tree isn't untrusted. Examples are a simple command missing from the invocations, a
  word marked literal that bash expands, or a stdin reported as `terminal`, `pipe` or
  `literal` that is something else. Hidden commands, including commands reached through
  arithmetic, are the most serious case.
- A crash, a hang, or time or memory far beyond `Limits` on some input. A memory-safety bug
  in tree-sitter or the pinned grammar that `walk()` reaches is in scope too: report it
  upstream and to us, so we can move the pin and publish an advisory.
- A `ParseRefused` message, or other error or diagnostic output, that carries the input.
  The facts themselves (word text, assignment values, redirect targets) carry the input on
  purpose.
- A workflow or CI weakness that lets a fork's pull request write to the repository or
  read secrets, or that lets an issue's text (which anyone can write) steer the triage
  workflow beyond its labels, assignee and one comment.

**Out of scope:** the documented residuals in
[§14.8](docs/design/architecture/14-threat-model.md#148-residual-and-accepted-risks):
- a disagreement with a bash version outside the supported ones (5.0 until #29 adds it, or a
  newer release not yet added): open a normal issue. Releases older than 5.0 are not
  supported;
- what `eval`, `source`, a script or a non-literal command word runs later;
- run-time shell state that exists before the line runs (§14.8). State the line itself
  changes (aliases, assignments, `hash -p`, arithmetic that writes a variable) is in scope.

A safe line reported as untrusted is a precision bug, not a vulnerability, and so is a wrong
fact in a line reported as untrusted (callers treat that whole walk as the worst case):
please open a normal issue.
