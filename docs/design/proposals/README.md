---
created: 13.11.2026 02:25
type: index
tags:
  - proposal
---
# Enhancement proposals

KEP/RFC-style proposals for larger changes and milestone plans. Start one by copying
`../templates/proposal.md` into `draft/` with the next free number. The work starts when a
maintainer agrees to it on the tracking issue, and the proposal stays a draft while it is
built. Once it is implemented on `main`, it can be accepted: it moves to `accepted/` and is
frozen (ADR-0011). This index is the authoritative record of each
proposal's current status and supersession (ADR-0011).

**What deserves a proposal:** work that spans several pull requests, changes how components
interact, or defines a milestone. A bug fix or a contained feature doesn't need one; an
issue is enough. [GOVERNANCE.md](../../governance/GOVERNANCE.md) states the same rule. The
first proposal is usually **0001, the implementation arc**: the milestones in build order, each with what it proves, the risk it retires, what it needs and
when it is done. Examples: wyrd's
[implementation arc](https://github.com/getwyrd/wyrd/blob/main/docs/design/proposals/accepted/0013-implementation-arc-rescoped.md)
and its [proposal index](https://github.com/getwyrd/wyrd/blob/main/docs/design/proposals/README.md).

## Index

| # | Title | Status |
|---|-------|--------|
| [0001](draft/0001-bash-versions.md) | Support several bash versions | draft |
| [0002](accepted/0002-remove-line-continuations-before-parsing.md) | Remove line continuations before parsing, as bash does | accepted |
