---
created: <DD.MM.YYYY HH:MM>
type: proposal
# status: draft | accepted | superseded | withdrawn (ADR-0011). Keep comments off the status
# line: the immutability check reads the whole value.
status: draft
author:
tracking-issue:
supersedes:
tags:
  - proposal
---
# Proposal: <title>

> Enhancement proposals (KEP/RFC-style) are how larger changes and milestone plans are
> proposed. Copy this file to `../proposals/draft/NNNN-short-title.md` (next free number) and
> add a row to `../proposals/README.md`. It stays a draft while it is built; correct it where
> the work differs. Once it is implemented and the board accepts it, it moves to `accepted/`
> with `status: accepted`, and from then on it is never edited (ADR-0011). If the decision is
> foundational rather than a change, it may instead warrant an ADR.

## Motivation

What problem does this solve? Why now? What is the user- or operator-visible need?

## Design

The proposed change. Be concrete about interfaces, the affected components
(architecture §5), and any effect on the headline promise (§1.2) or on a stable
specification — those carry the highest bar.

## Alternatives considered

What else was weighed, and why this over those?

## Graduation criteria

How do we know it is done and correct? Which tests, which quality scenarios
(architecture §10), and what definition of done?

## Security impact

Which untrusted inputs from the threat model (architecture §14) does this touch? Does it
add a new one, or change what is trusted? Update the threat model in the same change if so.

## Backward compatibility

Effect on existing data, configuration, deployments, and the public interface.

## Open questions

Mark unresolved points explicitly. A proposal is accepted only once it is
implemented and none remain open (ADR-0011; see `../../governance/GOVERNANCE.md`).
