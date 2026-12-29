"""The checks the fuzz target makes (#196), on every text of the suite. They keep the target
true to the code in every pull request; the fuzzer itself runs on a schedule."""

from __future__ import annotations

import pytest

import bashwalker
import invariants


def test_every_text_of_the_suite_gives_facts_that_fit_together():
    texts = invariants.suite_texts()
    assert len(texts) > 1000
    walked = list(map(invariants.check_walk, sorted(texts)))
    assert any(w is not None and w.untrusted == () for w in walked)


def test_the_fuzzer_reads_every_seed_as_the_text_it_was():
    texts = invariants.suite_texts()
    assert any("\ud800" <= c <= "\udfff" for text in texts for c in text)
    assert all(invariants.to_text(invariants.to_bytes(text)) == text for text in texts)
    assert invariants.to_text(b"echo \xff") == "echo \udcff"  # no text encodes to these bytes


def test_the_checks_notice_a_refusal_that_quotes_the_input(monkeypatch):
    def refuse(line):
        raise bashwalker.ParseRefused(f"cannot read {line}")

    assert "nesting too deep" in invariants.REFUSALS
    monkeypatch.setattr(bashwalker, "walk", refuse)
    with pytest.raises(AssertionError, match="a text of its own"):
        invariants.check_walk("ls")
