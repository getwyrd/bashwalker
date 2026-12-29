---
created: 13.11.2026 02:25
type: architecture
status: living
tags:
  - architecture
---
# 9. Build order and roadmap

> Living document. bashwalker has no implementation-arc proposal; this section and the issue tracker hold the plan. Open questions are marked **[OPEN]** inline.

## The order

| Step | What it proves | Release |
|---|---|---|
| Extraction and hardening | The walker works as a package that reports facts only (ADR-0007) and agrees with bash, shfmt and bash's reprint on generated lines (§8.5) | |
| Python 3.11 support | Tools on older supported Pythons can embed it | v0.1.0 |
| Arithmetic rule (ADR-0009) | No command hidden in arithmetic is reported as trusted | v0.1.1 |
| Line-reading options (ADR-0010) | No line that changes how bash reads its later commands is reported as trusted | v0.1.2 |
| `enable` rule (#34) | No line that changes what a builtin's name runs is reported as trusted | v0.1.3 |
| `BASH_XTRACEFD` rule (#35) | No line that can close the shell's stdin unseen is reported as trusted | v0.1.4 |
| PyPI publishing (#24) | Callers install it with `pip` and pin it exactly (§7) | v0.1.5 |
| `coproc` facts (#26) | `coproc` lines give correct facts or come back untrusted (Rule 1 now flags every `coproc`) | v0.2.0 |
| `[ … ]` invocation (#30) | A `[ … ]` test is reported as the command `[`, which a caller can judge | v0.2.0 |
| `Word.parts` (#56) | A caller can use the literal fragments of a word that holds an expansion | v0.2.0 |
| `Walk.construct_words` (#58) | The words of `for` lists, `case`, `[[ … ]]`, arrays and here-doc bodies are published with their role | v0.2.0 |
| Line continuations (proposal 0002, #118) | A command written over several lines gives the words bash reads, still untrusted | v0.2.1 |
| `Walk.work` (#91) | A caller that walks nested text can share one work budget | v0.2.1 |
| Writes outside assignments (#90) | A variable written by a loop or `${name:=word}` is reported | v0.2.1 |
| Hidden commands (#143, #165, #167, among others) | None of the forms found so far hides a command in a trusted line, or names the wrong one | v0.3.0 |
| Stdin with `exec` (#202, #206) | Each command's stdin is reported on lines with `exec`, and never as `terminal` after descriptor 0 is moved away | v0.3.1 |
| Bash versions (proposal 0001, #27) | Facts hold for every supported bash version a caller names | **[OPEN]** |
| Bash 5.0 (#29) | Facts hold for 5.0 as well; nothing older is supported | **[OPEN]** |
| Stable API | Callers can rely on the facts' meaning across minor releases (SECURITY.md) | **[OPEN]** 1.0 |

## Where to start contributing

- **Find a misread.** A bash command line where `walk()` reports a fact that bash doesn't
  agree with is the most useful finding. Report it privately if it hides a command
  (SECURITY.md). The differential test's generator (`tests/test_differential.py`) is a good
  place to add forms.
- **Precision.** A safe line that comes back untrusted costs callers a confirmation or a
  block. A form can be made proven only with a test that runs it in bash.

## Later

- **[OPEN]** Running `ARITHMETIC_SINKS` in bash in CI (§13).
- **[OPEN]** Moving the grammar pins when tree-sitter-bash releases, with the differential
  test on every supported bash version as the gate (ADR-0006).
