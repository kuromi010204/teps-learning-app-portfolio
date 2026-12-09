"""Backend review list: drafts and review-flagged records from a preview response, keys and codes only.
Synthetic data only; standard library only (runs in CI without the HTTP API dependencies)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from backend import docx_preview as B
from backend import review_list as R
from tests import docx_normalize_synth as Z
from tests import docx_structure_synth as T
from tests import docx_synth as S
from tests.test_backend_docx_preview import _body, _inputs
from tests.test_docx_normalize import d05_body


def _preview(tmp_path: Path, body: str):
    return B.preview_docx(*_inputs(tmp_path, body), Z.SOURCE_ID)


def test_drafts_and_flagged_records_are_listed_with_codes_only(tmp_path):
    body = _body() + d05_body().replace(T.directive(2), T.directive(2, 4))
    prev = _preview(tmp_path, body)
    assert prev["status"] == "ok" and prev["summary"]["groups"] == 4
    rl = R.build_review_list(prev)
    assert rl["status"] == "ok" and rl["api"] == R.API

    drafts = [i for i in rl["items"] if i["kind"] == "draft_group"]
    assert [(i["group_ordinal"], i["draft_stage"], i["reasons"]) for i in drafts] == [
        (2, "s2", ["parse_failure|missing_stem_label"]), (3, "s3", ["label_unresolved|d05_texted_options"])]
    for i, g in zip(drafts, (prev["groups"][1], prev["groups"][2])):
        assert i["reasons"] == [f"{r['code']}|{r['detail']}" for r in g["draft_reasons"]]
        assert i["group_fingerprint"] == g["group_fingerprint"]

    reviews = [i for i in rl["items"] if i["kind"] == "record_review"]
    q4 = prev["groups"][3]["questions"][0]
    assert q4["requires_human_review"] is True
    assert [(i["group_ordinal"], i["record"], i["item_key"]) for i in reviews] == [(4, "question", q4["item_key"])]
    assert reviews[0]["flags"][0] == "requires_human_review"
    assert rl["counts"] == {"items": 3, "draft_groups": 2, "record_reviews": 1}
    assert rl["reasons"] == {"label_unresolved|d05_texted_options": 1, "parse_failure|missing_stem_label": 1}

    text = json.dumps(rl)
    for g in prev["groups"]:
        for rec in ([g["passage"]] if g["passage"] else []) + g["questions"]:
            item = rec["item"]
            for s in [item.get("text"), item.get("stem")] + [o["text"] for o in item.get("options", [])]:
                if s and len(s) > 3:
                    assert s not in text, "record text leaked into the review list"


def test_non_pass_check_is_listed(tmp_path):
    prev = _preview(tmp_path, None)
    p2 = copy.deepcopy(prev)
    q = p2["groups"][0]["questions"][0]
    q["checks"] = q["checks"] + [{"check_id": "DX01", "category": "structure", "result": "warn"}]
    rl = R.build_review_list(p2)
    rev = [i for i in rl["items"] if i["kind"] == "record_review"]
    assert rev and rev[0]["flags"] == ["DX01|structure|warn"] and rl["flags"] == {"DX01|structure|warn": 1}
    assert R.build_review_list(prev)["counts"]["record_reviews"] == 0


def test_blocked_preview_gives_empty_list_with_error(tmp_path):
    docx, cfg, prof = _inputs(tmp_path)
    prev = B.preview_docx(S.write(tmp_path, b"not a zip", "bad.docx"), cfg, prof, Z.SOURCE_ID)
    rl = R.build_review_list(prev)
    assert rl["status"] == "blocked" and rl["items"] == [] and rl["error"] == prev["error"]


def test_rejects_foreign_or_inconsistent_input(tmp_path):
    with pytest.raises(R.ReviewListError):
        R.build_review_list({"api": "something-else", "status": "ok"})
    prev = _preview(tmp_path, None)
    bad = copy.deepcopy(prev)
    bad["groups"][1]["draft_reasons"] = []
    with pytest.raises(R.ReviewListError):
        R.build_review_list(bad)
    bad = copy.deepcopy(prev)
    bad["summary"]["draft_groups"] = 5
    with pytest.raises(R.ReviewListError):
        R.build_review_list(bad)


def test_input_is_not_modified_and_output_is_deterministic(tmp_path):
    prev = _preview(tmp_path, None)
    before = json.dumps(prev, sort_keys=True)
    a = R.build_review_list(prev)
    assert json.dumps(prev, sort_keys=True) == before
    assert json.dumps(a, sort_keys=True) == json.dumps(R.build_review_list(prev), sort_keys=True)
