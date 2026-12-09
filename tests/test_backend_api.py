"""Backend HTTP API: `POST /api/docx/preview` (multipart DOCX + source_id). Synthetic DOCX, configuration and
profile only, written below tmp_path. Skipped when the backend dependencies are not installed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("multipart")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from backend import api as A  # noqa: E402
from backend import docx_preview as B  # noqa: E402
from backend import review_list as R  # noqa: E402
from tests import docx_normalize_synth as Z  # noqa: E402
from tests import docx_structure_synth as T  # noqa: E402
from tests import docx_synth as S  # noqa: E402
from tests.test_backend_docx_preview import _body  # noqa: E402
from tests.test_docx_normalize import d05_body  # noqa: E402

DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _setup(tmp_path: Path, **kw):
    cfg = T.write_config(tmp_path)
    prof = Path(tmp_path) / "profile.json"
    prof.write_bytes(Z.profile_bytes())
    temp_root = Path(tmp_path) / "uploads"
    temp_root.mkdir()
    settings = A.Settings(cfg, prof, temp_root=temp_root, **kw)
    return TestClient(A.create_app(settings)), cfg, prof, temp_root


def _post(client, data: bytes, source_id: str = Z.SOURCE_ID, name: str = "any name.docx"):
    return client.post("/api/docx/preview", data={"source_id": source_id},
                       files={"file": (name, data, DOCX_TYPE)})


def test_ok_response_keeps_groups_drafts_and_reason_codes(tmp_path):
    client, cfg, prof, temp_root = _setup(tmp_path)
    docx_bytes = S.package(S.document(_body()))
    r = _post(client, docx_bytes)
    assert r.status_code == 200
    got = r.json()
    direct = B.preview_docx(S.write(tmp_path, docx_bytes, "direct.docx"), cfg, prof, Z.SOURCE_ID)
    review = got.pop("review_list")
    assert got == json.loads(json.dumps(direct))           # unchanged pass-through of preview_docx()
    assert review == json.loads(json.dumps(R.build_review_list(direct)))
    assert [(i["kind"], i["group_ordinal"], i["draft_stage"], i["reasons"]) for i in review["items"]] == [
        ("draft_group", 2, "s2", ["parse_failure|missing_stem_label"]),
        ("draft_group", 3, "s3", ["label_unresolved|d05_texted_options"])]
    assert [g["status"] for g in got["groups"]] == ["normal", "draft", "draft"]
    assert [g["draft_stage"] for g in got["groups"]] == [None, "s2", "s3"]
    assert got["groups"][1]["draft"] == {"code": "parse_failure", "detail": "missing_stem_label"}
    assert [(x["code"], x["detail"]) for x in got["groups"][2]["draft_reasons"]] == \
        [("label_unresolved", "d05_texted_options")]
    assert got["summary"]["draft_groups"] == 2 and got["summary"]["normal_groups"] == 1
    assert list(temp_root.iterdir()) == []                  # upload deleted after the request


def test_blocked_document_and_source_id_are_422_without_text(tmp_path):
    client, cfg, prof, temp_root = _setup(tmp_path)
    r = _post(client, b"not a zip file at all")
    assert r.status_code == 422
    body = r.json()
    assert body["status"] == "blocked" and body["error"]["stage"] == "s1" and body["groups"] == []
    assert body["review_list"]["status"] == "blocked" and body["review_list"]["items"] == []
    assert body["review_list"]["error"] == body["error"]
    r = _post(client, S.package(S.document(_body())), source_id="Bad Id")
    assert r.status_code == 422 and r.json()["error"] == {"stage": "input", "code": "source_id_invalid"}
    assert r.json()["review_list"]["error"] == {"stage": "input", "code": "source_id_invalid"}
    assert list(temp_root.iterdir()) == []


def test_upload_limits(tmp_path):
    client, _, _, temp_root = _setup(tmp_path, max_upload_bytes=100)
    r = _post(client, b"x" * 101)
    assert r.status_code == 413 and r.json()["error"] == {"stage": "upload", "code": "too_large"}
    assert r.json()["review_list"] == {"api": R.API, "status": "blocked", "error": {"stage": "upload", "code": "too_large"},
                                       "items": [], "counts": {"items": 0, "draft_groups": 0, "record_reviews": 0},
                                       "reasons": {}, "flags": {}}
    r = _post(client, b"")
    assert r.status_code == 422 and r.json()["error"] == {"stage": "upload", "code": "empty"}
    assert list(temp_root.iterdir()) == []


def test_server_settings_missing_or_refused_are_503_without_paths(tmp_path, monkeypatch):
    monkeypatch.delenv(A.ENV_CONFIG, raising=False)
    monkeypatch.delenv(A.ENV_PROFILE, raising=False)
    r = _post(TestClient(A.create_app()), S.package(S.document(_body())))
    assert r.status_code == 503 and r.json()["error"] == {"stage": "server", "code": "settings_missing"}
    assert r.json()["review_list"]["status"] == "blocked" and r.json()["review_list"]["items"] == []

    client, cfg, prof, temp_root = _setup(tmp_path)
    prof.write_bytes(b"{}")
    r = _post(client, S.package(S.document(_body())))
    assert r.status_code == 503 and r.json()["error"]["stage"] == "s3_profile"
    assert str(tmp_path) not in r.text and "profile.json" not in r.text
    assert list(temp_root.iterdir()) == []


def test_settings_from_env(tmp_path, monkeypatch):
    client, cfg, prof, _ = _setup(tmp_path)
    monkeypatch.setenv(A.ENV_CONFIG, str(cfg))
    monkeypatch.setenv(A.ENV_PROFILE, str(prof))
    r = _post(TestClient(A.create_app()), S.package(S.document(_body())))
    assert r.status_code == 200 and r.json()["summary"]["groups"] == 3


def test_missing_fields_are_rejected(tmp_path):
    client, *_ = _setup(tmp_path)
    assert client.post("/api/docx/preview", data={"source_id": Z.SOURCE_ID}).status_code == 422
    assert client.post("/api/docx/preview", files={"file": ("a.docx", b"x", DOCX_TYPE)}).status_code == 422


def test_review_flagged_record_reaches_the_response(tmp_path):
    client, *_ = _setup(tmp_path)
    r = _post(client, S.package(S.document(d05_body())))
    assert r.status_code == 200
    body = r.json()
    q = body["groups"][0]["questions"][0]
    assert q["requires_human_review"] is True
    items = body["review_list"]["items"]
    assert [(i["kind"], i["record"], i["item_key"], i["flags"][0]) for i in items] == \
        [("record_review", "question", q["item_key"], "requires_human_review")]
    review_text = json.dumps(body["review_list"])
    for s in [q["item"]["stem"]] + [o["text"] for o in q["item"]["options"]]:
        assert not s or len(s) <= 3 or s not in review_text   # no record text copied into the review list


def test_inconsistent_preview_fails_closed(tmp_path, monkeypatch):
    client, *_ = _setup(tmp_path)
    real = A.preview_docx

    def broken(*a, **kw):
        res = real(*a, **kw)
        res["summary"]["draft_groups"] += 1
        return res

    monkeypatch.setattr(A, "preview_docx", broken)
    r = _post(client, S.package(S.document(_body())))
    assert r.status_code == 500 and r.json()["error"] == {"stage": "backend", "code": "review_list_inconsistent"}
    assert r.json()["groups"] == []


def test_screen_routes_serve_the_fixed_files_with_strict_headers(tmp_path):
    client, *_ = _setup(tmp_path)
    for path, name, mime in (("/docx/preview", "index.html", "text/html"),
                             ("/docx/preview/app.js", "app.js", "text/javascript")):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith(mime)
        assert r.content == (A.FRONTEND_DIR / name).read_bytes()
        assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"
        csp = r.headers["content-security-policy"]
        assert "default-src 'none'" in csp and "script-src 'self'" in csp and "connect-src 'self'" in csp
    assert client.get("/docx/preview/../api.py").status_code == 404
