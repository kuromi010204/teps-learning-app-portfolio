"""Synthetic builders for the DOCX Registry v2 tests. No source text: fingerprints are hashes of invented labels."""

import hashlib

from pipeline.docx_registry import DocxRegistry, census_sha256, make_docx_key
from pipeline.s4_registry import random_id

SRC = "src_docx_synthetic"
TS = "2026-11-20T00:00:00+00:00"
USER = "user:tester"


def h(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def doc_row(n: int, status: str = "accepted", *, sha=None, fp=None) -> dict:
    return {"doc_seq": n, "source_sha256": sha or h(f"file{n}"), "normalization": "docnorm/1",
            "document_fingerprint": fp or h(f"doc{n}"), "paragraph_count": 100, "parser_version": "test/1",
            "status": status, "first_run": random_id("s4run"), "first_seen_at": TS,
            "accepted_by_decision": random_id("dec") if status == "accepted" else None}


def obs(key, cfp, gfp, doc_seq=1, directive=None, answer_slot=None):
    return {"doc_seq": doc_seq, "item_key": key, "anchor": {"group_ordinal": 1}, "content_fingerprint": cfp,
            "group_fingerprint": gfp, "directive_class": directive, "answer_slot": answer_slot,
            "run": random_id("s4run"), "seen_at": TS}


def passage_entry(group: int, label: str, *, doc_seq=1) -> dict:
    iid = random_id("rdp")
    key = make_docx_key("rp", SRC, group)
    return {"item_id": iid, "kind": "reading_passage", "item_key": key,
            "key_history": [{"item_key": key, "run": random_id("s4run"), "via": "created"}], "parent_id": None,
            "content_fingerprint": h("p" + label), "directive_class": None, "options": [], "retired_option_ids": [],
            "anchor": {"group_ordinal": group}, "observations": [obs(key, h("p" + label), h("g" + label), doc_seq)],
            "presence": "present", "status": "active", "retired_reason": None, "created_at": TS,
            "created_by": "s4-docx-2"}


def question_entry(group: int, q: int, label: str, parent: str, *, doc_seq=1, directive="answer_each_question",
                   answer_slot=1) -> dict:
    iid = random_id("rdq")
    key = make_docx_key("rq", SRC, group, question=q)
    opts = [{"slot": s, "option_id": random_id("opt"), "text_fp": h(f"o{label}{s}"), "status": "active"}
            for s in range(1, 5)]
    return {"item_id": iid, "kind": "reading_question", "item_key": key,
            "key_history": [{"item_key": key, "run": random_id("s4run"), "via": "created"}], "parent_id": parent,
            "content_fingerprint": h("q" + label), "directive_class": directive, "options": opts,
            "retired_option_ids": [], "anchor": {"group_ordinal": group, "question_ordinal": q},
            "observations": [obs(key, h("q" + label), h("g" + label), doc_seq, directive, answer_slot)],
            "presence": "present", "status": "active", "retired_reason": None, "created_at": TS,
            "created_by": "s4-docx-2"}


def small_registry(n_groups: int = 2, *, baseline: dict | None = None) -> DocxRegistry:
    reg = DocxRegistry.new(SRC)
    reg.data["documents"].append(doc_row(1))
    for g in range(1, n_groups + 1):
        p = passage_entry(g, f"G{g}")
        q = question_entry(g, 1, f"G{g}", p["item_id"])
        for e in (p, q):
            reg.data["entries"][e["item_id"]] = e
            reg.data["keys"][e["item_key"]] = e["item_id"]
    if baseline is not None:
        reg.data["census_baseline"] = {"doc_seq": 1, "document_fingerprint": h("doc1"), "normalization": "docnorm/1",
                                       "census": baseline, "baseline_sha256": census_sha256(baseline),
                                       "set_by_decision": random_id("dec")}
    return DocxRegistry(reg.data)


CENSUS = {"run_properties_by_role": {"option": [], "passage": ["rFonts"]},
          "paragraph_properties_by_role": {"option": {"firstLine": [800]}},
          "per_question_option_property_counts": {}, "anomalies": 0, "tokens": 0}


# ------------------------------------------------------------------ synthetic run documents (no parser)

def group_spec(label, *, questions=1, directive="answer_each_question", answers=None, options=None):
    """One synthetic group. `options[q]` = list of 4 option labels (their text_fp is h(label)); default distinct."""
    answers = answers or [1] * questions
    options = options or [[f"o{label}{q}{s}" for s in range(1, 5)] for q in range(1, questions + 1)]
    return {"label": label, "questions": questions, "directive": directive, "answers": answers, "options": options}


def run_doc(specs, *, sha="file1", fp="doc1", census=None, src=SRC):
    """A run document as the future parser would deliver it. The group fingerprint changes with anything in the
    group (passage, directive, stems, options, markers), like docnorm/1, and not with the group's position."""
    import json as _json
    groups = []
    for n, s in enumerate(specs, start=1):
        qs = []
        for qi in range(1, s["questions"] + 1):
            opts = [{"slot": k, "text_fp": h(t)} for k, t in enumerate(s["options"][qi - 1], start=1)]
            qs.append({"item_key": make_docx_key("rq", src, n, question=qi),
                       "content_fingerprint": h(f"q{s['label']}{qi}|" + "|".join(s["options"][qi - 1])),
                       "options": opts, "answer_slot": s["answers"][qi - 1],
                       "anchor": {"group_ordinal": n, "question_ordinal": qi}})
        gfp = h(_json.dumps([s["label"], s["directive"], [q["content_fingerprint"] for q in qs], s["answers"]]))
        groups.append({"group_ordinal": n, "group_fingerprint": gfp, "directive_class": s["directive"],
                       "group_census": None,
                       "passage": {"item_key": make_docx_key("rp", src, n), "content_fingerprint": h("p" + s["label"]),
                                   "anchor": {"group_ordinal": n}},
                       "questions": qs})
    fpv = fp if len(fp) == 64 else h(fp)
    return {"source_sha256": h(sha), "normalization": "docnorm/1", "document_fingerprint": fpv,
            "paragraph_count": 10 * len(specs), "parser_version": "test/1",
            "census": census if census is not None else CENSUS, "groups": groups}


def bind_records(reg, pr, qr):
    """Give the committed 2.3 DOCX fixture records (tests.s4_helpers.docx_reading, keys g007 / g007|q01) the IDs the
    registry assigned to those keys."""
    import copy as _c
    pr, qr = _c.deepcopy(pr), _c.deepcopy(qr)
    pe = reg.entry(reg.owner(pr["ingest"]["item_key"]))
    qe = reg.entry(reg.owner(qr["ingest"]["item_key"]))
    pr["item"]["passage_id"] = pe["item_id"]
    old = [o["option_id"] for o in qr["item"]["options"]]
    ans_slot = old.index(qr["item"]["answer"]["option_id"])
    qr["item"]["question_id"] = qe["item_id"]
    qr["item"]["passage_id"] = pe["item_id"]
    for o, eo in zip(qr["item"]["options"], qe["options"]):
        o["option_id"] = eo["option_id"]
    qr["item"]["answer"]["option_id"] = qe["options"][ans_slot]["option_id"]
    return pr, qr


# ------------------------------------------------------------------ §7.4.2 confirmation in tests

class FakeTTY:
    """A stand-in for an interactive terminal stream (tests only)."""

    def __init__(self, answer: str = ""):
        import io
        self.buf = io.StringIO()
        self.answer = answer

    def isatty(self):
        return True

    def write(self, s):
        return self.buf.write(s)

    def flush(self):
        pass

    def readline(self):
        return self.answer + "\n"

    def getvalue(self):
        return self.buf.getvalue()


def confirm_superseding(w, plan, actor=USER):
    """Confirm a plan through the §7.4.2 procedure (display, one-time challenge, typed phrase), with an interactive
    terminal simulated for this call only. Plans without targets go through the same function unchanged."""
    import pipeline.docx_workspace as dw
    from pipeline.docx_confirm_cli import confirm_interactively
    saved = dw._interactive_terminal
    dw._interactive_terminal = lambda: True
    try:
        out = FakeTTY()
        return confirm_interactively(w, plan, actor=actor, stdin=out, stdout=out,
                                     read_answer=lambda: "supersede {} {}".format(plan["supersedes_count"],
                                                                                  plan["plan_sha256"][:12]))
    finally:
        dw._interactive_terminal = saved
