"""Practice service, first learning slice: solve the staged DOCX questions one by one.

Reads the Schema 2.3 staging records that `DocxWorkspace.write_staging_record` wrote under a DOCX data root
(`<root>/ingest/staging/<source_id>/<doc_seq>/*.json`). Read-only: nothing is written, no registry, decision log,
attempt or score is stored.

Rules:
- every record is checked with the existing validator (`contracts.validate`) before use; one invalid, unreadable or
  linked record refuses the whole set (fail-closed, fixed ASCII codes, no paths or text in errors);
- questions are ordered by document position (`source_ref.group_ordinal`, then `question_ordinal`);
- the answer state comes from the Registry v2 decision log: the existing carry-over rebuilds each record's approvals
  from the log (read-only), so an answer is `verified` only when the log holds the user's `answer_verified` decision
  for exactly this answer (hash-bound; the validator re-checks it). An answer is used for scoring ONLY then. Answers in `review_required` (everything the DOCX parser
  stages, PD-07) are never sent to the client and never scored: `check_answer` then reports `scored: false`.

The question view carries what the learner sees: passage, stem, options (id, label, text) and the answer status
word; never the unverified answer itself.

Provisional mode (`mode="provisional"`, user decision 2026-12-08 19:12), separate from the default mode above, which
is unchanged: a question whose answer is still `review_required` is scored against the parser's candidate, i.e. the
option the user's own DOCX answer mark (Tab / first-line indent) points to, ONLY when that candidate is well formed
(answer_state present, origin `answer_key`, answer_source kind `docx_marker`, option among the question's options).
Such a result always carries `provisional: true`, `basis: "docx_marker"` and the label `DOCX 표시 기준 · 정답 독립
검증 전`; it never changes any status, decision log, registry or staging file. A verified answer is still scored as
verified (`basis: "verified"`) in both modes, and the candidate is only revealed after a check, never in the listing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from contracts.validate import validate
from pipeline.docx_decisions import docx_log_path, read_docx_log
from pipeline.docx_registry import docx_registry_path
from pipeline.docx_workspace import carry_over_docx, checkpoint_problem
from pipeline.s4_registry import RegistryError, item_content_fingerprint, validate_source_id

API = "teps-backend-practice/1"
SCORED_STATUS = "verified"
MODES = ("verified", "provisional")
PROVISIONAL_BASIS = "docx_marker"
PROVISIONAL_LABEL = "DOCX 표시 기준 · 정답 독립 검증 전"


class PracticeError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class PracticeSet:
    source_id: str
    doc_seq: int
    passages: int
    questions: list[dict]
    _answers: dict[str, str] = field(default_factory=dict, repr=False)   # verified answers only
    _provisional: dict[str, str] = field(default_factory=dict, repr=False)  # DOCX-mark candidates (unverified)
    _human_review: set = field(default_factory=set, repr=False)
    _polarity: dict[str, str] = field(default_factory=dict, repr=False)      # stem_polarity when the record has it
    _fingerprints: dict[str, str] = field(default_factory=dict, repr=False)  # item_content_fingerprint per question

    def to_dict(self, mode: str = "verified") -> dict:
        _mode(mode)
        out = {"api": API, "status": "ok", "error": None, "source_id": self.source_id, "doc_seq": self.doc_seq,
               "counts": {"questions": len(self.questions), "passages": self.passages,
                          "scorable": len(self._answers)},
               "questions": self.questions}
        if mode == "provisional":
            prov = [q for q in self.questions if q["question_id"] not in self._answers
                    and q["question_id"] in self._provisional]
            out["mode"] = mode
            out["provisional_label"] = PROVISIONAL_LABEL
            out["counts"] = dict(out["counts"], provisional_scorable=len(prov))
            out["questions"] = [dict(q, provisional_scorable=q["question_id"] in self._provisional
                                     and q["question_id"] not in self._answers,
                                     requires_human_review=q["question_id"] in self._human_review)
                                for q in self.questions]
        return out


def _mode(mode: str) -> str:
    if mode not in MODES:
        raise PracticeError("mode_invalid")
    return mode


def _provisional_candidate(rec: dict) -> str | None:
    """The parser's DOCX-mark candidate of a review_required answer, or None when it is missing or not well formed."""
    item, ing = rec["item"], rec["ingest"]
    ans = item.get("answer") or {}
    src = ing.get("answer_source") or {}
    if (ans.get("status") != "review_required" or ans.get("origin") != "answer_key"
            or ing.get("answer_state") != "present" or src.get("kind") != PROVISIONAL_BASIS):
        return None
    oid = ans.get("option_id")
    return oid if oid in {o["option_id"] for o in item["options"]} else None


def _is_link(p: Path) -> bool:
    j = getattr(p, "is_junction", None)
    return p.is_symlink() or bool(j and j())


def _staging_dir(root, source_id: str, doc_seq: int | None) -> tuple[Path, int]:
    try:
        validate_source_id(source_id)
    except RegistryError:
        raise PracticeError("source_id_invalid") from None
    base = Path(root) / "ingest" / "staging" / source_id
    if not base.is_dir() or _is_link(base):
        raise PracticeError("no_staging")
    seqs = sorted(int(p.name) for p in base.iterdir() if p.is_dir() and p.name.isdigit() and not _is_link(p))
    if not seqs:
        raise PracticeError("no_staging")
    seq = seqs[-1] if doc_seq is None else doc_seq
    if seq not in seqs:
        raise PracticeError("no_staging")
    return base / str(seq), seq


def _decision_lines(root, source_id: str) -> list[dict]:
    """The DOCX decision log of the source, read-only, after the same checks the workspace makes on open: the log
    chain is verified and the registry checkpoint must name a prefix of the log (E-28). No log: no decisions."""
    log = docx_log_path(root, source_id)
    reg = docx_registry_path(root, source_id)
    if not log.exists():
        return []
    try:
        lines = read_docx_log(log)
        cp = json.loads(reg.read_bytes().decode("utf-8"))["log_checkpoint"]
        if checkpoint_problem(cp, log.read_bytes()):
            raise ValueError("checkpoint")
    except Exception:  # noqa: BLE001 - fixed code only
        raise PracticeError("decision_log_invalid") from None
    return lines


def load_current(root, source_id: str, doc_seq: int | None = None) -> tuple[int, dict, list[dict]]:
    """(doc_seq, {passage_id: passage item}, question records in document order) with every question's approvals
    rebuilt from the decision log by the existing carry-over (read-only: invalidations are computed, never written).
    A question counts as verified only when the log holds a matching `answer_verified` decision."""
    d, seq = _staging_dir(root, source_id, doc_seq)
    recs = []
    for p in sorted(d.iterdir()):
        if p.suffix != ".json":
            continue
        if _is_link(p) or not p.is_file():
            raise PracticeError("record_unreadable")
        try:
            recs.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001 - fixed code only
            raise PracticeError("record_unreadable") from None
    passages = {r["item"]["passage_id"]: r["item"] for r in recs
                if isinstance(r, dict) and r.get("record_type") == "reading_passage"}
    questions = [r for r in recs if isinstance(r, dict) and r.get("record_type") == "reading_question"]
    if len(passages) + len(questions) != len(recs) or not questions:
        raise PracticeError("record_invalid")
    for r in recs:
        if validate(r, passages=passages) or r.get("ingest", {}).get("source_kind") != "docx":
            raise PracticeError("record_invalid")
    for q in questions:
        if q["item"]["passage_id"] not in passages:
            raise PracticeError("record_invalid")
    lines = _decision_lines(root, source_id)
    current = []
    for q in questions:
        passage = passages[q["item"]["passage_id"]]
        try:
            rec, _invalidations = carry_over_docx(q, lines, passage)
        except Exception:  # noqa: BLE001
            raise PracticeError("record_invalid") from None
        if validate(rec, passages=passages):
            raise PracticeError("record_invalid")
        current.append(rec)

    def order(r):
        ref = r["ingest"]["source_ref"]
        return ref["group_ordinal"], ref.get("question_ordinal", 0)

    return seq, passages, sorted(current, key=order)


def load_practice_set(root, source_id: str, doc_seq: int | None = None) -> PracticeSet:
    """The questions of one staged document (default: the highest doc_seq), in document order."""
    seq, passages, questions = load_current(root, source_id, doc_seq)
    views, answers = [], {}
    for n, r in enumerate(questions, start=1):
        item, ref = r["item"], r["ingest"]["source_ref"]
        p = passages[item["passage_id"]]
        ans = item.get("answer") or {}
        status = ans.get("status") or "absent"
        if status == SCORED_STATUS and ans.get("option_id"):
            answers[item["question_id"]] = ans["option_id"]
        views.append({"number": n, "question_id": item["question_id"], "group_ordinal": ref["group_ordinal"],
                      "question_ordinal": ref.get("question_ordinal"), "question_type": item["question_type"],
                      "passage": {"passage_id": p["passage_id"], "format": p["format"], "text": p["text"]},
                      "stem": item["stem"],
                      "options": [{"option_id": o["option_id"], "label": o["label"], "text": o["text"]}
                                  for o in item["options"]],
                      "answer_status": status, "scorable": item["question_id"] in answers})
    provisional = {r["item"]["question_id"]: c for r in questions if (c := _provisional_candidate(r))}
    review = {r["item"]["question_id"] for r in questions if r["ingest"].get("requires_human_review")}
    polarity = {r["item"]["question_id"]: r["item"]["stem_polarity"] for r in questions if r["item"].get("stem_polarity")}
    fps = {r["item"]["question_id"]: item_content_fingerprint(r["item"]) for r in questions}
    return PracticeSet(source_id, seq, len(passages), views, answers, provisional, review, polarity, fps)


def check_answer(ps: PracticeSet, question_id: str, option_id: str, mode: str = "verified") -> dict:
    """Result of one choice. Default mode: scored only for a verified answer, otherwise `scored: false` and no answer
    is shown. Provisional mode: see the module docstring; every result there says which basis it used."""
    _mode(mode)
    q = next((v for v in ps.questions if v["question_id"] == question_id), None)
    if q is None:
        raise PracticeError("question_unknown")
    if option_id not in {o["option_id"] for o in q["options"]}:
        raise PracticeError("option_unknown")
    if question_id in ps._answers:
        right = ps._answers[question_id]
        out = {"api": API, "status": "ok", "question_id": question_id, "option_id": option_id, "scored": True,
               "correct": option_id == right, "correct_option_id": right, "answer_status": SCORED_STATUS}
        if mode == "provisional":
            out.update(mode=mode, provisional=False, basis=SCORED_STATUS)
        return out
    if mode == "provisional" and question_id in ps._provisional:
        cand = ps._provisional[question_id]
        return {"api": API, "status": "ok", "question_id": question_id, "option_id": option_id, "scored": True,
                "correct": option_id == cand, "correct_option_id": cand, "answer_status": q["answer_status"],
                "mode": mode, "provisional": True, "basis": PROVISIONAL_BASIS, "label": PROVISIONAL_LABEL,
                "requires_human_review": question_id in ps._human_review}
    out = {"api": API, "status": "ok", "question_id": question_id, "option_id": option_id, "scored": False,
           "correct": None, "correct_option_id": None, "answer_status": q["answer_status"]}
    if mode == "provisional":
        out.update(mode=mode, provisional=False, basis=None)
    return out


_CACHE: dict = {}


def cached_practice_set(root, source_id: str) -> PracticeSet:
    """`load_practice_set` with a one-entry cache keyed by the staging files' names, sizes and mtimes, so a changed
    or added record is always re-read and re-validated."""
    d, seq = _staging_dir(root, source_id, None)
    extra = [docx_log_path(root, source_id), docx_registry_path(root, source_id)]
    sig = (str(Path(root).resolve()), source_id, seq,
           tuple((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in sorted(d.iterdir())),
           tuple((p.stat().st_size, p.stat().st_mtime_ns) if p.exists() else None for p in extra))
    hit = _CACHE.get("set")
    if hit is not None and hit[0] == sig:
        return hit[1]
    ps = load_practice_set(root, source_id, seq)
    _CACHE["set"] = (sig, ps)
    return ps
