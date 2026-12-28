---
created: 28.12.2026 11:39
type: adr
status: Proposed
supersedes: 0003, 0004
tags:
  - adr
  - process
  - proposals
  - specs
---
# 0011. A design document is approved only once it is implemented

## Context

ADR-0003 has a proposal ratified as the plan of record first and implemented afterwards:
draft, accepted, implemented. The maintainer's rule is the other way round: a design is
approved after it has been implemented. The written process was misleading in practice.
#123 and #128 said to wait until proposal 0002 was accepted, and #128 was then merged and
released in 0.2.1 with the proposal still a draft, which is right under the actual rule.

An approved document is frozen. Freezing a plan before the work fixes details that the work
then changes, and each change needs a new document. Freezing it afterwards records what was
built.

Two things depend on approval coming first, and need another place: agreement that the work
should start, and a sign that a document is still only a plan.

ADR-0004 puts the new document, the stamp on the old one and the index edit in one pull
request. That cannot hold when the new document merges as a draft and is approved later.

ADR-0003 and ADR-0004 are Accepted, so changing them takes a new ADR. This one replaces both
whole and repeats the parts that stay.

## Decision

### The rule

An ADR, a proposal or a specification is approved only after what it describes has been
implemented on `main`. Approval is the edit of `status:` to `Accepted` (ADRs), `accepted`
(proposals) or `stable` (specifications). GOVERNANCE.md says who makes it. The document must
match what was built and have no open question left.

- For an ADR this adds a condition to the lifecycle in ADR-0001, which otherwise stands. A
  decision with no code to write, such as a process rule or a license, is implemented when
  the project's documents and checks follow it.
- Implementation does not approve a document by itself. A document may stay a draft after
  its work has been released.

### Agreement to start

Work on a draft starts when a maintainer agrees to it in a comment on the tracking issue.
Where GOVERNANCE.md gives the decision to the architecture board, the comment records the
board's agreement. It covers starting the work, not every detail of the draft.

- Merging a draft into `docs/design/` is not agreement to start.
- A pull request that implements a draft may merge while the document is still a draft. It
  updates the document wherever the two differ.

### Proposals

Proposals live in `docs/design/proposals/`, named `NNNN-kebab-title.md` with a number that is
never reused. Drafts live in `draft/`; all others live in `accepted/`. Valid `status:`
values:

- **draft**: a working proposal, before and during implementation; edit freely.
- **accepted**: the scoped work has landed and the proposal is approved as the record of
  it. The file moves from `draft/` to `accepted/` and `status:` becomes `accepted` in the
  same change.
- **superseded**: a later proposal replaces it (see Superseding).
- **withdrawn**: explicitly abandoned. Terminal.

There is no separate `implemented` status: `accepted` now says the same. No proposal has
used it.

After a proposal leaves `draft`, its body is not rewritten. Later changes go in a new
proposal, or in the living architecture when they are small facts. If only part of a
proposal gets built, narrow the draft to that part before approval and move the rest to a
new draft or an issue.

### Specifications

Specifications live in `docs/design/specs/<domain>/v<N>.md` and use
`../templates/spec.md`. Valid `status:` values:

- **draft**: under development; edit freely; must carry an instability marker.
- **stable**: a ratified contract for its `version:`. At least one implementation on `main`
  follows it and passes its conformance vectors, if it has any. `status:` and `stability:`
  both become `stable` in the same change.
- **superseded**: a later version or spec replaces it (see Superseding).
- **withdrawn**: abandoned before it became stable.

Any normative change to a stable spec (fields, wire behavior, bytes on disk, compatibility
guarantees, required errors, reader or writer behavior) needs a new version or a
superseding spec. Conformance vectors under a version directory are part of that spec:
changing, deleting or adding one for a stable version is a spec change.

### Superseding

A new document that supersedes an old one replaces it when it is approved, not while it is a
draft. Until then the old one stays in force and unchanged. Supersession is recorded in
three places:

1. The **new** document carries `supersedes: <old number or path>` in its frontmatter.
2. The **old** document receives a *supersession stamp*: its `status:` changes to
   `Superseded` (ADRs) or `superseded` (proposals, specs), optionally with a
   `superseded-by:` frontmatter field. Nothing else in the file may change, and a superseded
   document is frozen again.
3. The **class index** (`adr/README.md`, `proposals/README.md`, `specs/README.md`) marks the
   old entry *superseded by NNNN*. Each class MUST keep such an index; it is the place to
   look up a document's current status.

The stamp and the index edit are made in the pull request that approves the new document.

### CI enforcement

The frontmatter `status:` is the source of truth. `docs-immutability` covers ADRs, proposals
and specs with one rule: it reads `status:` from the pull request's base, lets
draft/Proposed documents be edited or approved, allows new documents and index/README edits,
and rejects modifying, deleting or renaming anything already accepted, implemented, stable,
superseded or withdrawn. The one exception is the supersession stamp: the body and every
other frontmatter line must stay byte-for-byte identical.

No check can tell whether a document has been implemented. The person who approves it
answers for that.

## Consequences

- An approved document describes something that exists, so a reader can rely on it.
- `draft` and `Proposed` no longer say whether the work has begun. The tracking issue does.
- Work can be built on a plan the board has not approved, and the board may then ask for
  changes to finished work. Agreement on the issue first keeps that rare.
- Drafts must be kept in step with the code while the work goes on.
- Going back to approval before implementation takes another ADR, but no document would have
  to change.
