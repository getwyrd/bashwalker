---
created: 13.11.2026 02:25
type: index
tags:
  - adr
---
# Architecture Decision Records

Numbered, immutable records of significant decisions and *why* they were made. An ADR is
never edited after acceptance; a later ADR supersedes it (ADR-0011). This index is the
authoritative record of each ADR's current status. Format: the lightweight Nygard template
(ADR-0001); start from `../templates/adr.md`.

**What deserves an ADR:** a decision that later work depends on and that would be expensive
to reverse: a language or core dependency, a data format, a trust boundary, a process rule.
Not every choice does; if reversing it touches one file, it doesn't need an ADR.
Example: wyrd's [ADR index](https://github.com/getwyrd/wyrd/blob/main/docs/design/adr/README.md).

## How an ADR is made

The rules are in ADR-0001 (lifecycle), ADR-0011 (approval after implementation,
supersession) and [GOVERNANCE.md](../../governance/GOVERNANCE.md) (who accepts). In order:

1. **Open an issue** that states the question. Every pull request needs one, and the
   discussion before there is a draft belongs there.
2. **Take the next number.** One more than the highest number in the index and in any open
   pull request that adds an ADR. Numbers are never reused, not even for an ADR that was
   dropped.
3. **Write it from the template.** Copy [`../templates/adr.md`](../templates/adr.md) to
   `NNNN-short-title.md`, keep `status: Proposed` with nothing after it on that line, and
   write Context, Decision and Consequences. Mark anything still undecided **[OPEN]**.
4. **Add it to the index** below, with status `Proposed`, in the same pull request.
5. **Open the pull request** with `Refs #N` for the issue. Discussion happens there; a
   Proposed ADR may be edited freely, before and after it merges.
6. **Implement it.** Once a maintainer agrees on the issue that the work can start, build it
   while the ADR is still Proposed, and correct the ADR where the two differ. A decision
   with no code to write is implemented when the project's documents and checks follow it.
7. **Accept it.** When it is implemented on `main`, the architecture board (GOVERNANCE.md)
   agrees and no **[OPEN]** items are left, change `status:` to `Accepted` and the index row
   to match, then merge. This edit is the act of acceptance; only a maintainer makes it,
   never an agent. From here the file is frozen (`docs-immutability`).
8. **Change it later only by superseding it** (ADR-0011): a new ADR with
   `supersedes: NNNN`. The old ADR stays in force until the new one is accepted; the pull
   request that accepts it also changes the old file's `status:` to `Superseded`
   (optionally with `superseded-by:`) and nothing else, and the old index row to
   `Superseded by NNNN`.

ADR-0001 has no Rejected status: if the board does not agree, close the pull request
without merging it.

`docs-check` keeps this index honest: every ADR is listed once, its status here matches its
frontmatter, and both sides of every supersession agree. Run
`python3 -I .github/docs-check/adr_index.py` before pushing.

## Index

| # | Title | Status |
|---|-------|--------|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-license-and-dco.md) | Apache License, Version 2.0 and DCO sign-off | Accepted |
| [0003](0003-proposal-and-spec-process.md) | Proposal and specification process, lifecycle, and immutability | Superseded by [0011](0011-approval-follows-implementation.md) |
| [0004](0004-supersession.md) | How a frozen document is superseded | Superseded by [0011](0011-approval-follows-implementation.md) |
| [0005](0005-issue-priority-and-automated-triage.md) | Issue priority: severity and reach set P0–P3, applied by hand or by a bot | Accepted |
| [0006](0006-parse-with-pinned-tree-sitter-bash.md) | Parse with tree-sitter-bash, pinned exactly | Proposed |
| [0007](0007-facts-only-no-policy.md) | Report facts only; policy belongs to the caller | Accepted |
| [0008](0008-unproven-means-worst-case.md) | A fact not proven is reported as the worst case | Accepted |
| [0009](0009-arithmetic-trusted-only-as-literal-numbers.md) | Arithmetic is trusted only when it is literal numbers | Accepted |
| [0010](0010-options-that-change-reading-are-untrusted.md) | Options that change how bash reads the line make the tree untrusted | Accepted |
| [0011](0011-approval-follows-implementation.md) | A design document is approved only once it is implemented | Accepted |

## ADR candidates

The walker's own decisions are ADR-0006 to ADR-0010. Support for several bash versions is
draft proposal 0001, not a candidate. These are settled in other places today:

| Candidate | Where it is decided now | Why it will need an ADR |
|-----------|-------------------------|-------------------------|
| Python 3.11 is the oldest supported Python | Architecture §2.1, `requires-python` in `pyproject.toml`, the `python-3-11` CI job | Raising it breaks callers that embed bashwalker on an older Python |
| How a release reaches PyPI: run by hand from `main`, approved on the `pypi` environment, trusted publishing, build-provenance attestations | Architecture §7.1, `.github/workflows/release.yml`, threat model §14.2 | It is a trust boundary with two separate guarantees: the attestation, signed before the approval, proves only that the workflow built the file; the `pypi` environment's approval is what gates the upload. Changing either changes what a caller can rely on |
| What a stable API promises across releases | SECURITY.md ("until a format or interface is marked stable"), architecture §9 (1.0, **[OPEN]**) | Callers pin exactly today; a stability promise is what would let them move a pin without rereading every change |

## Why not ...?

- **Why not ask bash itself?** bashwalker runs in the caller's process on every line, with
  no subprocess (architecture §2.1). `bash -n` checks syntax but gives no tree. bash is the
  oracle in the differential test instead (ADR-0006).
- **Why not shfmt's parser?** It is a Go program, so every line would cost a subprocess, and
  it disagrees with bash too. It is an oracle in the differential test instead (ADR-0006).
- **Why not return allowed or blocked?** Callers need different rules from the same facts
  (ADR-0007).
- **Why not prove a variable numeric from an earlier assignment?** That was v0.1.0's
  approach, and review kept finding ways around it (ADR-0009).
- **Why not a version range for tree-sitter-bash?** A grammar release changes the facts;
  only a reviewed pin change may do that (ADR-0006).
