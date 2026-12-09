"""Wrong-answer analysis, first slice (PRD FR-30/FR-31, AI_DESIGN.md §4 "A2 — Reading error analysis").

After a checked WRONG answer the learner sees, side by side and labelled:
- the chosen option and the answer candidate, with the candidate's basis: `verified` (Registry v2 decision log) or
  `docx_marker` (provisional, "DOCX 표시 기준 · 정답 독립 검증 전", B13);
- the error categories of the fixed A2 taxonomy that are PLAUSIBLE for this question type under the A2 plausibility
  rules (AI_DESIGN.md §4, validation rule 4 and 5). They are candidates to examine, never an assigned diagnosis;
- the explanation state. The staged DOCX records carry no explanation text. Reasons come from a pre-generated AI
  analysis file (B16, `backend.ai_analysis`, "AI 작성 · 검토 전") or, as a secondary aid, a user evidence note (B15);
  without either the state is `explanation_source_missing` and the page says "설명 근거 추가 필요".

Read-only: nothing is written (no attempt, no analysis row, no registry, log or staging change). No answer is inferred:
the candidate is exactly the one `backend.practice.check_answer` scores against.
"""

from __future__ import annotations

from backend.practice import PROVISIONAL_BASIS, PROVISIONAL_LABEL, SCORED_STATUS, PracticeError, PracticeSet, \
    check_answer

API = "teps-backend-error-analysis/1"

# AI_DESIGN.md §4 "Error taxonomy (fixed enum)" — names unchanged; the Korean labels only translate the names.
TAXONOMY = {
    "vocabulary_gap": "어휘 이해",
    "syntax_parsing": "구문 해석",
    "connector_logic": "연결어 논리",
    "detail_mismatch": "세부 정보 불일치",
    "inference_overreach": "과도한 추론",
    "scope_error": "범위 오류",
    "distractor_word_match": "표면 단어 일치 함정",
    "negation_missed": "부정 발문 놓침",
    "coherence_flow": "글의 흐름(일관성)",
    "time_pressure": "시간 압박",
}
CONNECTOR_TYPES = {"blank_connector"}            # §4 rule 4: connector_logic needs a connector/blank type


def plausible_categories(question_type: str, stem_polarity: str | None) -> tuple[list[str], dict[str, str]]:
    """(categories allowed by the A2 plausibility rules for this question, {excluded category: reason code})."""
    excluded = {}
    if stem_polarity != "negative":
        excluded["negation_missed"] = "stem_polarity_not_negative" if stem_polarity else "stem_polarity_unknown"
    if question_type not in CONNECTOR_TYPES:
        excluded["connector_logic"] = "not_a_connector_blank_type"
    if question_type != "irrelevant_sentence":
        excluded["coherence_flow"] = "not_irrelevant_sentence"
    excluded["time_pressure"] = "no_time_data"         # §4 rule 5: only added by code from time data
    return [c for c in TAXONOMY if c not in excluded], excluded


def _option(q: dict, option_id: str | None) -> dict | None:
    o = next((x for x in q["options"] if x["option_id"] == option_id), None)
    return None if o is None else {"option_id": o["option_id"], "label": o["label"], "text": o["text"]}


def analyse(ps: PracticeSet, question_id: str, option_id: str, mode: str = "verified", *, notes_path=None,
            ai_path=None) -> dict:
    """The analysis of one wrong choice. Refused (fixed codes) when the choice was not scored or not wrong.
    Reasons come first from a VALID AI analysis (`backend.ai_analysis`, labelled "AI 작성 · 검토 전"), and only where
    it has none from a VALID user evidence note (`backend.analysis_notes`, a secondary review aid). Each part says
    its source and checks; without either the reasons stay empty and the missing evidence is named."""
    from backend.ai_analysis import LABEL as AI_LABEL, analysis_for, view
    from backend.analysis_notes import note_for
    result = check_answer(ps, question_id, option_id, mode)
    if not result["scored"]:
        raise PracticeError("not_scored")
    if result["correct"]:
        raise PracticeError("not_wrong")
    q = next(v for v in ps.questions if v["question_id"] == question_id)
    provisional = bool(result.get("provisional"))
    basis = PROVISIONAL_BASIS if provisional else SCORED_STATUS
    cats, excluded = plausible_categories(q["question_type"], ps._polarity.get(question_id))
    human_review = question_id in ps._human_review
    cand_id = result["correct_option_id"]
    ai = analysis_for(ai_path, ps, question_id)
    ai_view = view(ps, question_id, ai, provisional=provisional, chosen=option_id)
    ai_ok = ai["state"] == "valid" and ai["agrees_with_candidate"] is not False
    ai_opts = ai["options"] if ai_ok else {}
    ai_dist = ai_opts.get(option_id) if (ai_opts.get(option_id) or {}).get("assessment") == "does_not_fit" else None
    ai_key = ai_opts.get(cand_id) if (ai_opts.get(cand_id) or {}).get("assessment") == "fits" else None
    note = note_for(notes_path, ps, question_id)
    valid = note["state"] == "valid"
    n_key = note["key"] if valid else None
    n_dist = (note["distractors"].get(option_id) if valid else None)
    n_checks = {"quotes_found_in_question": True, "category_plausible_for_type": True,
                "bound_to_question_and_candidate": True, "reasoning_independently_verified": False}
    ai_checks = {"quotes_found_in_question": True, "traps_plausible_for_type": True,
                 "bound_to_question_and_candidate": True, "reviewed_by_human": False}

    def note_part(p):
        return None if p is None else {"text": p["reason"], "evidence": p["evidence"], "source": "user_note",
                                       "author": note["author"], "updated_at": note["updated_at"],
                                       "checks": n_checks, "answer_basis": basis, "provisional": provisional}

    def ai_part(p):
        return {"text": p["explanation"], "evidence": p["evidence"], "absence": p.get("absence", False),
                "source": "ai", "label": AI_LABEL,
                "author": "ai", "updated_at": (ai.get("generator") or {}).get("created_at"), "checks": ai_checks,
                "answer_basis": basis, "provisional": provisional}

    dist = ai_part(ai_dist) if ai_dist else note_part(n_dist)
    key = ai_part(ai_key) if ai_key else note_part(n_key)
    missing = ([] if key else ["key_reason_with_quote"]) + ([] if dist else ["chosen_option_reason_with_quote"])
    sources = {p["source"] for p in (key, dist) if p}
    if key and dist:
        rstate = {frozenset({"ai"}): "ai_analysis", frozenset({"user_note"}): "user_note_evidence"}.get(
            frozenset(sources), "mixed_evidence")
    elif key or dist:
        rstate = "partial_ai_analysis" if sources == {"ai"} else "partial_user_note_evidence"
    else:
        rstate = "explanation_source_missing"
    if "ai" in sources:
        evidence_reasons = ["ai_analysis_unreviewed"]
    else:
        evidence_reasons = ["reasoning_not_independently_verified" if (key or dist) else "explanation_source_missing",
                            "ai_analysis_not_enabled" if ai["state"] == "not_configured" else "ai_analysis_not_shown"]
    if ai["state"] == "valid" and ai["status"] == "needs_review":
        evidence_reasons.append("ai_needs_review")
        evidence_reasons += [f"ai_review_{r}" for r in ai["review_reasons"]]
    elif ai["state"] in ("stale", "invalid", "unavailable"):
        evidence_reasons.append(f"ai_{ai['state']}_{ai['problem']}")
    traps = [{"code": t, "label": TAXONOMY[t], "source": "ai"} for t in (ai_dist or {}).get("traps", [])]
    n_cat = n_dist["category"] if (n_dist and not ai_dist) else None
    if not traps and not n_cat:
        evidence_reasons.append("category_not_assigned")
    if provisional:
        evidence_reasons.append("answer_not_independently_verified")
    if human_review:
        evidence_reasons.append("parser_requested_human_review")
    if note["state"] in ("stale", "invalid"):
        evidence_reasons.append(f"note_{note['state']}_{note['problem']}")
    assigned = None if not n_cat else {"code": n_cat, "label": TAXONOMY[n_cat], "source": "user_note"}
    cstate = "suggested_by_ai" if traps else ("assigned_by_user_note" if assigned else "candidates_not_assigned")
    return {
        "api": API, "status": "ok", "question_id": question_id, "mode": mode,
        "question_type": q["question_type"],
        "chosen": _option(q, option_id),
        "answer_candidate": dict(_option(q, cand_id), basis=basis, provisional=provisional,
                                 label_text=PROVISIONAL_LABEL if provisional else "검증된 정답"),
        "reasons": {"state": rstate, "chosen_is_wrong_because": dist, "candidate_is_right_because": key,
                    "missing": missing},
        "error_categories": {"state": cstate, "source": "AI_DESIGN.md §4 A2 taxonomy", "assigned": assigned,
                             "ai_traps": traps,
                             "plausible": [{"code": c, "label": TAXONOMY[c]} for c in cats],
                             "excluded": [{"code": c, "label": TAXONOMY[c], "reason": r} for c, r in excluded.items()]},
        "evidence": {"sufficient": bool(key and dist), "needs_review": True, "reasons": evidence_reasons},
        "note": {"state": note["state"], "problem": note["problem"]},
        "ai": ai_view,
        "requires_human_review": human_review,
    }
