"""Minimal DOCX preview screen (frontend/docx_preview): static safety checks and the contract between the
script and the B5 API response. Standard library only (runs in CI). Synthetic data only."""

from __future__ import annotations

import json
import re
from pathlib import Path

from backend import docx_preview as B
from backend import review_list as R
from pipeline.s4_registry import SOURCE_ID
from tests.test_backend_docx_preview import _body, _inputs
from tests.test_docx_normalize import d05_body
from tests import docx_normalize_synth as Z
from tests import docx_structure_synth as T

DIR = Path(__file__).resolve().parents[1] / "frontend" / "docx_preview"
HTML = (DIR / "index.html").read_text(encoding="utf-8")
JS = (DIR / "app.js").read_text(encoding="utf-8")


def test_page_loads_only_its_own_script_and_no_external_resource():
    assert re.findall(r"<script[^>]*>", HTML) == ['<script src="/docx/preview/app.js">']
    for text in (HTML, JS):
        assert "http://" not in text and "https://" not in text and "//cdn" not in text
    assert "<link" not in HTML and "@import" not in HTML


def test_script_stores_nothing_and_writes_text_only():
    for forbidden in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches.",
                      "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert forbidden not in JS, forbidden
    assert JS.count("fetch(") == 1 and 'fetch("/api/docx/preview", { method: "POST"' in JS
    assert 'cache: "no-store"' in JS


def test_source_id_rule_matches_the_backend():
    m = re.search(r"const SOURCE_ID = /(.+)/;", JS)
    assert m and m.group(1) == SOURCE_ID.pattern


def test_fields_read_by_the_script_exist_in_a_real_response(tmp_path):
    prev = B.preview_docx(*_inputs(tmp_path, _body() + d05_body().replace(T.directive(2), T.directive(2, 4))),
                          Z.SOURCE_ID)
    resp = {**prev, "review_list": R.build_review_list(prev)}
    resp = json.loads(json.dumps(resp))
    for key in ("status", "groups", "summary", "review_list", "error"):
        assert key in resp
    for key in ("groups", "normal_groups", "draft_groups", "questions", "question_records"):
        assert key in resp["summary"] and f"s.{key}" in JS
    g_keys = ("group_ordinal", "directive_class", "status", "question_count", "draft_stage", "draft_reasons")
    for g in resp["groups"]:
        assert all(k in g for k in g_keys)
    assert all(f"g.{k}" in JS for k in g_keys)
    items = resp["review_list"]["items"]
    kinds = {i["kind"] for i in items}
    assert kinds == {"draft_group", "record_review"}
    for it in items:
        assert all(k in it for k in ("kind", "group_ordinal", "directive_class"))
        need = ("draft_stage", "group_fingerprint", "reasons") if it["kind"] == "draft_group" \
            else ("record", "item_key", "flags")
        assert all(k in it for k in need) and all(f"it.{k}" in JS for k in need)
    assert '"draft_group"' in JS and "body.review_list.counts" in JS and "counts" in resp["review_list"]


def test_error_messages_cover_the_backend_error_codes():
    for key in ("upload|too_large", "upload|empty", "input|source_id_invalid", "server|settings_missing"):
        assert f'"{key}"' in JS
    for stage in ("s1", "s2", "s3", "s2_config", "s3_profile", "backend", "server"):
        assert re.search(rf"\b{stage}: \"", JS), stage


def test_detail_fields_read_by_the_script_exist_and_answer_marker_meaning(tmp_path):
    prev = B.preview_docx(*_inputs(tmp_path, _body() + d05_body().replace(T.directive(2), T.directive(2, 4))),
                          Z.SOURCE_ID)
    for snippet in ("g.passage.item.text", "item.stem", "item.question_type", "item.options", "o.label", "o.slot",
                    "o.text", "q.answer_slot", 'q.answer_source.kind === "docx_marker"', "q.requires_human_review",
                    "g.passage.requires_human_review", "g.draft_reasons", "g.question_count"):
        assert snippet in JS, snippet
    normal = [g for g in prev["groups"] if g["status"] == "normal"]
    assert normal and all(isinstance(g["passage"]["item"]["text"], str) for g in normal)
    for g in normal:
        for q in g["questions"]:
            assert isinstance(q["item"]["stem"], str) and isinstance(q["item"]["question_type"], str)
            slots = [o["slot"] for o in q["item"]["options"]]
            assert all(set(o) >= {"slot", "label", "text"} for o in q["item"]["options"])
            # answer_slot is the option marked in the source DOCX (ARCH §7.8): kind docx_marker, one of the slots
            assert q["answer_source"]["kind"] == "docx_marker" and q["answer_slot"] in slots
    drafts = [g for g in prev["groups"] if g["status"] == "draft"]
    assert drafts and all(g["passage"] is None and g["questions"] == [] for g in drafts)
    for forbidden in ("explanation", "rationale"):
        assert forbidden not in json.dumps(prev)        # no explanation field exists, so none is shown


def test_detail_view_writes_text_nodes_only():
    body = JS[JS.index("function groupDetails"):JS.index("async function submit")]
    assert "el(" in body and "innerHTML" not in body and "createTextNode" not in body.replace("el(", "")
    assert '"원문 정답 표시 (미검증)"' in body


def test_review_items_link_to_exactly_one_detail_target(tmp_path):
    prev = B.preview_docx(*_inputs(tmp_path, _body() + d05_body().replace(T.directive(2), T.directive(2, 4))),
                          Z.SOURCE_ID)
    items = R.build_review_list(prev)["items"]
    kinds = {(i["kind"], i.get("record"), i.get("draft_stage")) for i in items}
    assert kinds == {("draft_group", None, "s2"), ("draft_group", None, "s3"), ("record_review", "question", None)}
    for it in items:
        groups = [g for g in prev["groups"] if (g["group_ordinal"], g["group_fingerprint"]) ==
                  (it["group_ordinal"], it["group_fingerprint"])]
        assert len(groups) == 1
        g = groups[0]
        if it["kind"] == "draft_group":
            assert g["status"] == "draft" and g["passage"] is None and g["questions"] == []
        else:
            recs = [g["passage"]] if it["record"] == "passage" else g["questions"]
            assert sum(1 for r in recs if r and r["item_key"] == it["item_key"]) == 1
    # the script links by exactly these keys and shows "연결 없음" otherwise
    for snippet in ("groupKey(it.group_ordinal, it.group_fingerprint)", "groupKey(g.group_ordinal, g.group_fingerprint)",
                    "entry.questions.get(it.item_key)", "entry.passageKey === it.item_key", '"연결 없음"',
                    "q.item_key", "g.passage.item_key"):
        assert snippet in JS, snippet
