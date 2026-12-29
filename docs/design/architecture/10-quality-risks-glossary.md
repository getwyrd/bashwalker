---
created: 13.11.2026 02:25
type: architecture
status: living
tags:
  - architecture
---
# 10–13. Quality, risks, glossary, and testing strategy

> Living document. Combines arc42 sections 10 (quality scenarios), 11 (risks and technical debt) and 12 (glossary), plus the testing strategy (section 13). Open questions are marked **[OPEN]** inline.

## 10. Quality scenarios

| Scenario | Measurable outcome | Goal |
|---|---|---|
| A line hides a command in a form the grammar misreads | `walked.untrusted` is not empty, or the command is among the invocations | 1 Sound |
| A run-time value reaches arithmetic (`echo $((X))`) | The tree is untrusted for every `ARITHMETIC_SINKS` entry | 1 Sound |
| A grammar update adds a node kind | The test suite fails until the corpus covers the kind, so the pin can't move unreviewed | 1 Sound |
| An 8 KiB line of nested substitutions | Refused or walked within the work budget, in under 1 second on a developer machine; nothing over the cap is parsed | 2 Bounded |
| A refused line holds a secret or escape codes | The `ParseRefused` message has none of the input | 2 Bounded |
| `cd /tmp && git push origin HEAD:main 2>/dev/null` | Trusted; two invocations; every word literal | 3 Useful |
| A caller's recorded command lines (for example an interactive shell's 21,539-line corpus) through its policy | No verdict looser than before a change; no internal errors | 1, 3 |

## 11. Risks and technical debt

| Risk | Nature | Mitigation |
|---|---|---|
| A misread the generator doesn't produce | Rule 1 is complete only as far as it has been sampled | The differential test, review of each grammar pin change, abuse-case tests; §14.9 |
| The grammar changes under a pin move | Facts change silently | Exact pins; Rule 2's exhaustive handlers; the differential test before any pin moves |
| Too strict for ordinary lines | Callers ask for confirmation more often, and users learn to click through | Corpus comparison against a caller's policy; precision issues like #16 |
| `coproc` facts are wrong | Fixed in 0.2 (#26) | Rule 1 makes the tree untrusted for any `coproc` where bash reserves the word |
| The differential test compares only command splits and literal words | Stdin, redirect and assignment facts are checked by unit tests only | §14.9 |
| `ARITHMETIC_SINKS` are run in bash by hand, not in CI | An entry that no longer runs its payload would not prove its rule | **[OPEN]** in §13 |
| `walker.py` is one large module (about 1,900 lines) | Harder to review | It was split from the rest (#184); shorten `_simple` (#192) and share its repeated loops (#189) |

## 12. Glossary

| Term | Meaning |
|---|---|
| **Walk** | The result of `walk()`: invocations, assignments, redirects, words, construct words and the untrusted reasons |
| **Invocation** | One simple command: words, assignments, redirects, stdin |
| **Simple command** | A command name and its words, as in bash; `command`, `declaration_command` and `unset_command` nodes |
| **Construct word** | A word outside a simple command (a `for` list, `case`, `[[ … ]]`, array element or here-doc body), published with its role as a `ConstructWord` |
| **Literal word** | A word bash would expand nothing in; its text is what bash sees |
| **Word part** | A `WordPart` of `Word.parts`: a literal fragment, text bash puts in the word as written, or an unresolved part (an expansion, substitution, glob, brace, tilde-prefix or decoded string) that carries no text |
| **Proven** | Shown to hold for bash through a listed form with a test; anything else is the worst case |
| **Worst case** | An untrusted tree, a non-literal word, or `unknown` stdin: what a caller must assume |
| **Untrusted tree** | A walk with at least one reason in `Walk.untrusted`; no fact in it may allow a command |
| **ParseRefused** | The walk could not prove its facts or exceeded a limit |
| **Command head** | The word that runs after `command`, `builtin` and the reserved `time` |
| **Rule 1–3, 5** | The walker's rules, numbered as in the policy specification it was first written for: trusting the tree, no node skipped, literal words and stdin, bounded work (§8) |
| **Differential test** | Generated lines compared with bash, shfmt and bash's reprint (§8.5) |
| **Oracle** | A tool whose reading of a line the walker is compared against |
| **Arithmetic sink** | A place where bash evaluates a value as arithmetic |

## 13. Testing strategy

**The principle:** a form is proven only by a test, and a security fix starts with a test
that fails without it.

| Tier | What | When |
|---|---|---|
| Unit and abuse-case | `tests/test_core.py`: every rule, every proven form, every flagged form, refusals and limits (§14.6) | Every pull request, Python 3.11 and 3.14 |
| Bash-run sinks | Each `ARITHMETIC_SINKS` entry should be a line that really runs a payload in bash; the unit test checks only that it is flagged | By hand when an arithmetic rule changes. **[OPEN]** Run them in bash in CI, as the differential job does for its lines |
| Differential | `tests/test_differential.py` against bash 5.1–5.3, shfmt and bash's reprint | Every pull request |
| Fuzzing | `fuzz/fuzz_walk.py`: text the fuzzer makes up, from the suite's lines on, for crashes, stalls, refusals that quote the input and facts that contradict each other (#196). Not for commands the walk misses: only the differential test compares with bash | Weekly, 30 minutes; its checks on the suite's lines on every pull request |
| Caller corpus | A caller's policy over its recorded command lines, compared with the last release | Before a release that changes facts |
