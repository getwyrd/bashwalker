# Diagrams

Diagram source for the architecture overview: Mermaid (`.mermaid`) or D2 (`.d2`), never
binary image exports, so every change shows up in a diff and is reviewed in its PR.

Name files after what they show, for example `c4-context.mermaid`, `c4-container.mermaid`,
`write-path-sequence.mermaid`, and reference them from the section that explains them.
Example: wyrd's
[diagrams](https://github.com/getwyrd/wyrd/tree/main/docs/design/architecture/diagrams).

`c4-context.mermaid` is the C4 context diagram: bashwalker, its callers and the pinned
grammar. §3.1 shows the same context, with the test oracles added.
