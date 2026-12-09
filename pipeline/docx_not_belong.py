"""D-05 Method A: derived options for label-only NOT-belong questions (REGISTRY_V2_FINAL_SPEC.md rev. 2, §5.6).

A pure rule on already-extracted paragraph texts; it reads no file and is not the DOCX parser. Either every one of
the five preconditions holds and the four options are derived, or the whole group becomes a draft
`label_unresolved` (no partial reconstruction):

1. Exactly one token of each label (a)-(d), in order, all in ONE passage paragraph, each followed by whitespace.
2. Every sentence is non-empty, contains no further (x) token, and the four sentences are pairwise distinct
   (text_fp).
3. The option paragraphs are label-only, or their text equals the sentence after normalisation.
4. Exactly one answer marker on the option paragraphs.
5. The sentence copy is exact (the `para` span reproduces it) and never contains U+000A.
"""

from __future__ import annotations

import re

from pipeline.s4_registry import norm_text, text_fp

__all__ = ["LABELS", "reconstruct_method_a"]

LABELS = ("a", "b", "c", "d")
_TOKEN = re.compile(r"\(([a-d])\)(?=\s)")
_ANY_TOKEN = re.compile(r"\([a-d]\)")
_OPTION = re.compile(r"^\s*\(([a-d])\)(.*)$", re.S)


def _draft(detail: str) -> dict:
    return {"ok": False, "draft": "label_unresolved", "detail": detail}


def reconstruct_method_a(passage_paragraphs: dict[int, str], option_paragraphs: list[str],
                         markers: list[bool]) -> dict:
    """`passage_paragraphs`: {paragraph index: text} of the group's passage; `option_paragraphs`: the four option
    paragraph texts in order; `markers`: the answer-marker flag of each option paragraph.
    Returns {"ok": True, "token_paragraph", "passage_text", "options": [{slot, label, text, para, chars}],
    "answer_slot"} or {"ok": False, "draft": "label_unresolved", "detail"}."""
    if len(option_paragraphs) != 4 or len(markers) != 4:
        return _draft("four option paragraphs and markers are required")
    # 1
    hits = {i: list(_TOKEN.finditer(t)) for i, t in passage_paragraphs.items()}
    with_tokens = [i for i, ms in hits.items() if ms]
    if len(with_tokens) != 1:
        return _draft(f"label tokens in {len(with_tokens)} paragraphs (precondition 1)")
    para = with_tokens[0]
    ms = hits[para]
    stray_outside = sum(len(_ANY_TOKEN.findall(t)) for i, t in passage_paragraphs.items() if i != para) + \
        len(_ANY_TOKEN.findall(passage_paragraphs[para][:ms[0].start()]))
    if [m.group(1) for m in ms] != list(LABELS) or stray_outside:
        return _draft("labels must be (a),(b),(c),(d) exactly once each, in order, each followed by whitespace "
                      "(precondition 1)")
    text = passage_paragraphs[para]
    # 2 and 5
    options = []
    for k, m in enumerate(ms):
        start = m.end()
        end = ms[k + 1].start() if k + 1 < len(ms) else len(text)
        raw = text[start:end]
        lead = len(raw) - len(raw.lstrip())
        sent = raw.strip()
        a, b = start + lead, start + lead + len(sent)
        if not sent:
            return _draft(f"sentence ({LABELS[k]}) is empty (precondition 2)")
        if _ANY_TOKEN.search(sent):
            return _draft(f"sentence ({LABELS[k]}) contains another label token (precondition 2)")
        if text[a:b] != sent or "\n" in sent:
            return _draft(f"sentence ({LABELS[k]}) is not an exact single-line copy (precondition 5)")
        options.append({"slot": k + 1, "label": LABELS[k], "text": sent, "para": para, "chars": [a, b]})
    if len({text_fp(o["text"]) for o in options}) != 4:
        return _draft("the four sentences are not pairwise distinct (precondition 2)")
    # 3
    for k, ot in enumerate(option_paragraphs):
        m = _OPTION.match(ot)
        if not m or m.group(1) != LABELS[k]:
            return _draft(f"option paragraph {k + 1} is not labelled ({LABELS[k]}) (precondition 3)")
        rest = m.group(2).strip()
        if rest and norm_text(rest) != norm_text(options[k]["text"]):
            return _draft(f"option ({LABELS[k]}) text differs from its sentence (precondition 3)")
    # 4
    if sum(bool(x) for x in markers) != 1:
        return _draft("exactly one answer marker is required (precondition 4)")
    passage_text = _TOKEN.sub(lambda m: f"[[{m.group(1)}]]", text)
    return {"ok": True, "token_paragraph": para, "passage_text": passage_text, "options": options,
            "answer_slot": markers.index(True) + 1}
