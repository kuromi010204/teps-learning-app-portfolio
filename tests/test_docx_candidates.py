"""DOCX parser S5 (pipeline/docx_candidates.py): S3 result -> run document -> Registry v2 plan -> Schema 2.3
staging records written by the existing DocxWorkspace. Synthetic DOCX and a temporary workspace root only
(test_mode=True); drafts stay out of the run document and of staging (PD-06)."""

from __future__ import annotations

import json

import pytest

import pipeline.docx_workspace as dw
from pipeline.docx_candidates import build_staging_records, record_drafts, run_document
from pipeline.docx_normalize import normalize_groups, profile_from_bytes
from pipeline.docx_package import DocxParserInternalError, open_package
from pipeline.docx_parser import parse_package
from pipeline.docx_structure import build_structure, config_from_bytes
from pipeline.docx_workspace import DocxWorkspace
from tests import docx_normalize_synth as Z
from tests import docx_structure_synth as T
from tests import docx_synth as S
from tests.test_backend_docx_preview import _body
from tests.test_docx_normalize import d05_body

SRC = "src_docx_synthetic"
USER = "user:tester"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.delenv("TEPS_DATA_DIR", raising=False)
    monkeypatch.setattr(dw, "_git_config", lambda key: None)
    r = tmp_path / "docx_root"
    r.mkdir()
    return r


def _s3(tmp_path, body=None):
    """Groups: 1 normal, 2 S2 draft, 3 S3 draft (d05_texted_options), 4 normal not_belong (D-05)."""
    body = _body() + d05_body().replace(T.directive(2), T.directive(2, 4)) if body is None else body
    path = S.write(tmp_path, S.package(S.document(body)), "c.docx")
    pd = parse_package(open_package(path))
    sd = build_structure(pd, config_from_bytes(T.config_bytes()))
    nd = normalize_groups(pd, sd, profile_from_bytes(Z.profile_bytes()), SRC)
    return pd, nd


def test_run_document_leaves_drafts_out_and_passes_the_matching_contract(tmp_path):
    pd, nd = _s3(tmp_path)
    assert [g.draft is None for g in nd.groups] == [True, False, False, True]
    doc = run_document(pd, nd.groups)
    assert [g["group_ordinal"] for g in doc["groups"]] == [1, 4]                # gaps kept (PD-06)
    assert doc["document_fingerprint"] == pd.document_fingerprint and doc["census"] is None
    assert doc["source_sha256"] == pd.source_sha256 and doc["normalization"] == "docnorm/1"
    g4 = doc["groups"][1]
    assert g4["directive_class"] == "not_belong" and len(g4["questions"]) == 1
    q = g4["questions"][0]
    assert [o["slot"] for o in q["options"]] == [1, 2, 3, 4] and q["answer_slot"] == 3
    assert q["anchor"]["question_ordinal"] == 1 and len(q["anchor"]["option_paragraph_indices"]) == 4
    assert run_document(pd, nd.groups) == doc                                      # deterministic


def test_record_drafts_are_id_less_and_text_free(tmp_path):
    pd, nd = _s3(tmp_path)
    rd = record_drafts(nd.groups)
    assert [(r["record_type"], r["item_key"]) for r in rd] == [
        ("reading_passage", f"k2|rp|{SRC}|g001"), ("reading_question", f"k2|rq|{SRC}|g001|q01"),
        ("reading_passage", f"k2|rp|{SRC}|g004"), ("reading_question", f"k2|rq|{SRC}|g004|q01")]
    for r in rd:
        assert set(r) == {"item_key", "record_type", "directive_class", "paragraph_index_range",
                          "content_fingerprint"}


def test_end_to_end_into_a_temporary_workspace(tmp_path, root):
    pd, nd = _s3(tmp_path)
    with DocxWorkspace(root, SRC, test_mode=True) as w:
        w.confirm_plan(w.compute_plan(run_document(pd, nd.groups)), actor=USER)
        recs = build_staging_records(nd.groups, w.registry, 1, synthetic=True)
        assert [r["record_type"] for r in recs] == ["reading_passage", "reading_question"] * 2
        passages = {}
        paths = []
        for r in recs:
            if r["record_type"] == "reading_passage":
                passages[r["item"]["passage_id"]] = r["item"]
                paths.append(w.write_staging_record(r, 1))
            else:
                paths.append(w.write_staging_record(r, 1, passages[r["item"]["passage_id"]]))
        reg = w.registry
        for k in (f"k2|rp|{SRC}|g002", f"k2|rq|{SRC}|g002|q01", f"k2|rp|{SRC}|g003", f"k2|rq|{SRC}|g003|q01"):
            assert reg.owner(k) is None                                              # drafts: no entry (PD-06)
    assert len(paths) == 4 and all(p.exists() for p in paths)
    assert {p.parent.name for p in paths} == {"1"}
    stored = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    assert stored == recs
    for r in stored:
        assert r["schema_version"] == "2.3" and r["ingest"]["source_kind"] == "docx"
        assert r["ingest"]["approvals"] == {} and r["item"]["review"] == {"status": "needs_review"}
        if r["record_type"] == "reading_question":
            a = r["item"]["answer"]
            assert a["origin"] == "answer_key" and a["status"] == "review_required"            # PD-07
            assert r["ingest"]["answer_state"] == "present"
            assert r["ingest"]["answer_source"]["kind"] == "docx_marker"
            assert a["option_id"] in [o["option_id"] for o in r["item"]["options"]]
            assert "stem_polarity" not in r["item"]
    assert "verified" not in json.dumps(stored)
    nb = stored[3]["item"]
    assert nb["question_type"] == "irrelevant_sentence"
    assert stored[3]["ingest"]["requires_human_review"] is True


def test_staging_records_need_a_confirmed_plan(tmp_path, root):
    pd, nd = _s3(tmp_path)
    with DocxWorkspace(root, SRC, test_mode=True) as w:
        with pytest.raises(DocxParserInternalError, match="candidates_no_document"):
            build_staging_records(nd.groups, w.registry, 1)
        w.confirm_plan(w.compute_plan(run_document(pd, nd.groups)), actor=USER)
        with pytest.raises(DocxParserInternalError, match="candidates_no_document"):
            build_staging_records(nd.groups, w.registry, 2)
        a = build_staging_records(nd.groups, w.registry, 1)
        assert a == build_staging_records(nd.groups, w.registry, 1)                # deterministic
        assert all(r["synthetic"] is False and r["item"]["synthetic"] is False for r in a)


def test_records_of_another_document_are_refused(tmp_path, root):
    pd, nd = _s3(tmp_path)
    other_body = T.directive(0, 1) + Z.para("Other words.") + Z.para("Q: Which one?") + Z.opts()
    (tmp_path / "o").mkdir()
    pd2, nd2 = _s3(tmp_path / "o", other_body)
    with DocxWorkspace(root, SRC, test_mode=True) as w:
        w.confirm_plan(w.compute_plan(run_document(pd, nd.groups)), actor=USER)
        with pytest.raises(DocxParserInternalError, match="candidates_document_mismatch"):
            build_staging_records(nd2.groups, w.registry, 1)


def test_all_draft_document_gives_nothing(tmp_path):
    body = T.directive(0, 1) + Z.para("P.") + Z.para("no label stem") + Z.opts()
    pd, nd = _s3(tmp_path, body)
    assert [g.draft is not None for g in nd.groups] == [True]
    doc = run_document(pd, nd.groups)
    assert doc["groups"] == [] and record_drafts(nd.groups) == []
