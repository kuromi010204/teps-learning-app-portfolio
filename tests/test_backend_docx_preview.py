"""Backend DOCX preview (first vertical slice): S1→S2→S3 results reach the backend response unchanged, and
draft groups keep their status and reason codes. Synthetic data only."""

from __future__ import annotations

import json
from pathlib import Path

from backend import docx_preview as B
from pipeline.docx_normalize import load_class_profile, normalize_groups
from pipeline.docx_package import open_package
from pipeline.docx_parser import parse_package
from pipeline.docx_structure import build_structure, load_directive_config
from tests import docx_normalize_synth as Z
from tests import docx_structure_synth as T
from tests import docx_synth as S

D05_TEXTED = "Lead words. (a) Sentence one here. (b) Sentence two here. (c) Sentence three here. (d) Last one."


def _body() -> str:
    normal = T.directive(0, 1) + Z.para("Alpha beta.") + Z.para("Q: What is it?") + Z.opts()
    s2_draft = T.directive(0, 2) + Z.para("P.") + Z.para("no label stem") + Z.opts()
    s3_draft = T.directive(2, 3) + Z.para(D05_TEXTED) + "".join(
        Z.opt(i, t, mark=(i == 2)) for i, t in enumerate(("", "Sentence two here.", "", "")))
    return normal + s2_draft + s3_draft


def _inputs(tmp_path: Path, body: str | None = None, profile: bytes | None = None):
    docx = S.write(tmp_path, S.package(S.document(_body() if body is None else body)), "preview.docx")
    cfg = T.write_config(tmp_path)
    prof = Path(tmp_path) / "profile.json"
    prof.write_bytes(Z.profile_bytes() if profile is None else profile)
    return docx, cfg, prof


def _direct(docx, cfg, prof):
    pd = parse_package(open_package(docx))
    sd = build_structure(pd, load_directive_config(cfg))
    return sd, normalize_groups(pd, sd, load_class_profile(prof), Z.SOURCE_ID)


def test_drafts_and_reason_codes_are_preserved(tmp_path):
    docx, cfg, prof = _inputs(tmp_path)
    res = B.preview_docx(docx, cfg, prof, Z.SOURCE_ID)
    assert res["status"] == "ok" and res["error"] is None and res["api"] == B.API
    assert [g["status"] for g in res["groups"]] == ["normal", "draft", "draft"]
    assert [g["draft_stage"] for g in res["groups"]] == [None, "s2", "s3"]

    sd, nd = _direct(docx, cfg, prof)
    assert sd.groups[1].draft is not None and sd.groups[2].draft is None
    for got, ng in zip(res["groups"], nd.groups):
        want = ng.to_dict()
        for k in ("group_ordinal", "directive_class", "paragraph_index_range", "group_fingerprint",
                  "draft", "draft_reasons", "passage", "questions"):
            assert got[k] == want[k], k

    s2g, s3g = res["groups"][1], res["groups"][2]
    assert s2g["draft"] == {"code": "parse_failure", "detail": "missing_stem_label"}
    assert [(r["code"], r["detail"]) for r in s3g["draft_reasons"]] == [("label_unresolved", "d05_texted_options")]
    for g in (s2g, s3g):
        assert g["passage"] is None and g["questions"] == []
    assert res["groups"][0]["passage"] is not None and len(res["groups"][0]["questions"]) == 1

    sm = res["summary"]
    assert (sm["groups"], sm["normal_groups"], sm["draft_groups"]) == (3, 1, 2)
    assert sm["draft_groups_by_stage"] == {"s2": 1, "s3": 1}
    assert sm["representative_draft_reasons"] == {"label_unresolved|d05_texted_options": 1,
                                                  "parse_failure|missing_stem_label": 1}
    assert sm["question_records"] == 1
    assert sm["questions"] == sum(len(g.questions) for g in sd.groups) == 3     # S2 count, drafts included
    assert [g["question_count"] for g in res["groups"]] == [len(g.questions) for g in sd.groups] == [1, 1, 1]
    assert res["document"]["profile_sha256"] == nd.profile_sha256
    assert res["document"]["config_sha256"] == sd.config_sha256


def test_response_is_json_round_trip_stable(tmp_path):
    res = B.preview_docx(*_inputs(tmp_path), Z.SOURCE_ID)
    text = json.dumps(res, sort_keys=True)
    assert json.loads(text) == res
    assert text == json.dumps(B.preview_docx(*_inputs(tmp_path), Z.SOURCE_ID), sort_keys=True)


def test_blocked_inputs_return_stage_and_code_only(tmp_path):
    docx, cfg, prof = _inputs(tmp_path)
    r = B.preview_docx(docx, cfg, prof, "not a source id")
    assert r["status"] == "blocked" and r["error"] == {"stage": "input", "code": "source_id_invalid"}
    assert r["groups"] == [] and r["summary"] is None

    bad_prof = Path(tmp_path) / "bad_profile.json"
    bad_prof.write_bytes(b"{}")
    r = B.preview_docx(docx, cfg, bad_prof, Z.SOURCE_ID)
    assert r["error"]["stage"] == "s3_profile" and r["error"]["code"].startswith("profile_invalid:")

    bad_cfg = T.write_config(tmp_path, raw=b"{}", name="bad_cfg.json")
    r = B.preview_docx(docx, bad_cfg, prof, Z.SOURCE_ID)
    assert r["error"]["stage"] == "s2_config" and r["error"]["code"].startswith("config_invalid:")

    not_zip = S.write(tmp_path, b"not a zip file at all", "broken.docx")
    r = B.preview_docx(not_zip, cfg, prof, Z.SOURCE_ID)
    assert r["status"] == "blocked" and r["error"]["stage"] == "s1"

    r = B.preview_docx(docx, cfg, prof, Z.SOURCE_ID, expected_sha256="0" * 64)
    assert r["error"] == {"stage": "s1", "code": "package_invalid:input:sha_mismatch"}


def test_cli_prints_drafts_and_exits_zero(tmp_path, capsys):
    docx, cfg, prof = _inputs(tmp_path)
    assert B.main([str(docx), str(cfg), str(prof), Z.SOURCE_ID]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["summary"]["draft_groups"] == 2
    assert B.main([]) == 2
