"""Backend HTTP API (FastAPI). First endpoint: `POST /api/docx/preview`.

The endpoint takes one DOCX as a multipart upload plus a `source_id` form field, writes the upload to a fresh
temporary directory, runs the existing `backend.docx_preview.preview_docx()` on it (S1 -> S2 -> S3) and deletes
the temporary directory before the response is returned. The response body is the preview response unchanged:
groups, question records, draft status and reason codes are exactly what the pipeline produced. One field is
added: `review_list`, the result of `backend.review_list.build_review_list()` on that same preview (draft groups
with their stage and reason codes, review-flagged records; keys and codes only). Every error response carries it
too, in its blocked form (empty items plus the same error).

Server settings (never taken from the request):
    TEPS_DOCX_CONFIG    path of the S2 directive configuration
    TEPS_DOCX_PROFILE   path of the S3 class profile
They are read when a request arrives (or passed to `create_app`). Paths, configuration wording, document text and
uploaded file names never appear in responses or log messages; errors carry fixed ASCII codes only.

Screen: `GET /docx/preview` serves the minimal upload page (frontend/docx_preview/index.html, plain HTML + JS,
no framework) and `GET /docx/preview/app.js` its script; both are fixed files, sent with `no-store` and a
Content-Security-Policy that allows only this origin.

Practice (first learning slice, `backend.practice`): `GET /practice` (+ `/practice/app.js`) serves the practice
page; `GET /api/practice/questions` returns the staged questions of one DOCX source in document order and
`POST /api/practice/check` ({question_id, option_id[, mode]}) the result of one choice. `mode=provisional` (query
parameter of the listing, field of the check) adds the separate DOCX-mark provisional scoring. Read-only; scored only when the
answer is `verified`, otherwise `scored: false` and the unverified answer is never sent. Settings:
    TEPS_PRACTICE_DOCX_ROOT   the DOCX data root holding ingest/staging/<source_id>/<doc_seq>/
    TEPS_PRACTICE_SOURCE_ID   the source to practise
Errors: 503 settings missing, 404 no staged questions, 422 unknown question/option, 500 invalid records.
`POST /api/practice/analysis` ({question_id, option_id[, mode]}) returns the wrong-answer analysis of a scored wrong
choice (`backend.error_analysis`, read-only); 409 when the choice was not scored or not wrong. With
TEPS_ANALYSIS_NOTES set, `POST /api/practice/notes` ({question_id, key?, distractor?}) saves the user's own evidence
note for one question after the deterministic checks of `backend.analysis_notes` (422 with the failing check's code).
With TEPS_AI_ANALYSIS set (a pre-generated local file, `backend.ai_analysis`), the wrong-answer analysis uses its
checked option analysis first, and `POST /api/practice/explanation` ({question_id, option_id[, mode]}) returns the
option-by-option analysis after any scored check, correct or wrong ("AI 작성 · 검토 전"; 409 when not scored).
With TEPS_PRACTICE_RECORDS set (a directory outside the repository and the DOCX data root,
`backend.practice_records`), `POST /api/practice/records/session` starts a session (회차), `POST
/api/practice/records/attempt` records one scored check (recomputed on the server), and `GET
/api/practice/records/sessions[/{id}]` and `GET /api/practice/records/wrong` return the records by date and session
and the wrong-answer note; the page `/records` shows them. `GET /api/practice/records/options` counts the scorable
questions never attempted; `POST .../session` with `count` starts a planned session of that many random unattempted
questions (fewer when fewer remain, 409 `no_unattempted_questions` when none), and `GET
.../sessions/{id}/plan` returns its fixed question order. For a recorded WRONG attempt, `GET/POST
/api/practice/records/reason` offers and appends the learner's own main reason (an AI-offered category or a hold),
and `GET /api/practice/records/stats` counts learner-picked categories only, verified apart from provisional.
`GET /api/practice/records/sessions/{id}/result` gives one session's result (verified apart from provisional,
unanswered apart) and `POST /api/practice/records/retry` starts a new session of that session's wrong questions.
The learner vocabulary list (`backend.vocabulary`, same directory and location checks as the records):
`GET /api/vocabulary` (search `q`, filter `status`), `POST /api/vocabulary/add|update|delete`, page `/vocabulary`.

Answer review (`backend.answer_review`): `GET /review` (+ `/review/app.js`) serves the review page;
`GET /api/review/questions` lists the questions with their answer status and, while unverified, the candidate
answer; `POST /api/review/verify` ({question_id, option_id, confirm: true}) records ONE user verification through
the existing Registry v2 workspace (`answer_verified` decision line). Same two settings; the actor is
`TEPS_REVIEW_ACTOR` (default `user:owner`). The workspace's real-data checks apply (WS-2a: TEPS_DOCX_DATA_DIR must
name the same root). Errors: 409 already verified / candidate changed / workspace busy, 422 bad request or not
confirmed, 503 settings or workspace refused, 500 write failed.

HTTP status: 200 ok (drafts included) | 422 document or source_id refused | 413 upload too large |
503 server settings missing or refused | 500 unexpected internal failure.
Run (with the backend dependencies installed): `uvicorn backend.api:app --host 127.0.0.1 --port 8000`.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from backend.docx_preview import API as PREVIEW_API
from backend.docx_preview import preview_docx
from backend.practice import PracticeError, cached_practice_set, check_answer
from backend.practice import API as PRACTICE_API
from backend.error_analysis import analyse
from backend.analysis_notes import NotesError, save_note
from backend.ai_analysis import explanation as ai_explanation
from backend.vocabulary import add_word, delete_word, list_words, update_word
from backend.practice_records import RecordsError, list_sessions, plan_options, reason_options, reason_stats, \
    record_attempt, record_reason, session_detail, session_plan, session_result, start_retry_session, start_session, \
    wrong_note
from backend.answer_review import API as REVIEW_API
from backend.answer_review import ReviewError, review_items, verify
from backend.review_list import ReviewListError, build_review_list
from pipeline.docx_package import DEFAULT_LIMITS

ENV_CONFIG = "TEPS_DOCX_CONFIG"
ENV_PROFILE = "TEPS_DOCX_PROFILE"
MAX_UPLOAD_BYTES = DEFAULT_LIMITS.max_input_bytes      # same limit S1 applies to the file itself
_CHUNK = 64 * 1024
_SERVER_STAGES = {"s2_config", "s3_profile"}
FRONTEND_DIR = Path(__file__).resolve().parents[1] / "frontend" / "docx_preview"
PRACTICE_DIR = Path(__file__).resolve().parents[1] / "frontend" / "practice"
ENV_PRACTICE_ROOT = "TEPS_PRACTICE_DOCX_ROOT"
ENV_PRACTICE_SOURCE = "TEPS_PRACTICE_SOURCE_ID"
ENV_REVIEW_ACTOR = "TEPS_REVIEW_ACTOR"
ENV_NOTES = "TEPS_ANALYSIS_NOTES"
ENV_AI = "TEPS_AI_ANALYSIS"
ENV_RECORDS = "TEPS_PRACTICE_RECORDS"
RECORDS_DIR = Path(__file__).resolve().parents[1] / "frontend" / "records"
VOCAB_DIR = Path(__file__).resolve().parents[1] / "frontend" / "vocabulary"
REVIEW_DIR = Path(__file__).resolve().parents[1] / "frontend" / "review"
_REVIEW_HTTP = {"settings_missing": 503, "source_id_invalid": 503, "workspace_refused": 503, "no_staging": 404,
                "question_unknown": 422, "request_invalid": 422, "not_confirmed": 422, "not_reviewable": 422,
                "already_verified": 409, "candidate_changed": 409, "workspace_busy": 409}
_PRACTICE_HTTP = {"records_location_invalid": 503, "records_unreadable": 500, "session_unknown": 404,
                  "mode_mismatch": 409, "count_invalid": 422, "no_unattempted_questions": 409,
                  "session_not_planned": 409, "question_not_in_session": 409, "attempt_unknown": 404,
                  "attempt_not_wrong": 409, "reason_invalid": 422, "word_invalid": 422, "note_invalid": 422,
                  "status_invalid": 422, "query_invalid": 422, "entry_unknown": 404, "nothing_to_update": 422,
                  "vocabulary_unreadable": 500, "vocabulary_full": 409, "no_wrong_answers": 409,
                  "settings_missing": 503, "source_id_invalid": 503, "no_staging": 404, "question_unknown": 422,
                  "option_unknown": 422, "request_invalid": 422, "mode_invalid": 422, "not_scored": 409,
                  "not_wrong": 409, "not_configured": 503, "notes_unreadable": 500, "no_answer_candidate": 409,
                  **{c: 422 for c in ("part_invalid", "reason_invalid", "evidence_required", "quote_invalid",
                                      "quote_not_in_question", "category_not_plausible", "option_invalid",
                                      "nothing_to_save", "author_invalid")}}
_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
}


@dataclass(frozen=True)
class Settings:
    config_path: Path
    profile_path: Path
    max_upload_bytes: int = MAX_UPLOAD_BYTES
    temp_root: Path | None = None          # parent of the per-request temporary directory (None: system temp)

    @classmethod
    def from_env(cls) -> "Settings | None":
        cfg, prof = os.environ.get(ENV_CONFIG), os.environ.get(ENV_PROFILE)
        if not cfg or not prof:
            return None
        return cls(Path(cfg), Path(prof))


@dataclass(frozen=True)
class PracticeSettings:
    root: Path
    source_id: str
    actor: str = "user:owner"
    test_mode: bool = False                 # tests with temporary roots only (WS-2a exemption)
    notes_path: Path | None = None          # user evidence notes for the wrong-answer analysis (no default)
    ai_path: Path | None = None             # pre-generated AI option analysis, outside repo and data root (no default)
    records_path: Path | None = None        # practice records directory, outside repo and data root (no default)

    @classmethod
    def from_env(cls) -> "PracticeSettings | None":
        root, sid = os.environ.get(ENV_PRACTICE_ROOT), os.environ.get(ENV_PRACTICE_SOURCE)
        if not root or not sid:
            return None
        notes, ai, rec = os.environ.get(ENV_NOTES), os.environ.get(ENV_AI), os.environ.get(ENV_RECORDS)
        return cls(Path(root), sid, os.environ.get(ENV_REVIEW_ACTOR) or "user:owner",
                   notes_path=Path(notes) if notes else None, ai_path=Path(ai) if ai else None,
                   records_path=Path(rec) if rec else None)


def _practice_error(code: str) -> JSONResponse:
    return JSONResponse(status_code=_PRACTICE_HTTP.get(code, 500),
                        content={"api": PRACTICE_API, "status": "blocked", "error": {"code": code}})


def _review_error(code: str) -> JSONResponse:
    return JSONResponse(status_code=_REVIEW_HTTP.get(code, 500),
                        content={"api": REVIEW_API, "status": "blocked", "error": {"code": code}})


def _error(http: int, stage: str, code: str) -> JSONResponse:
    body = {"api": PREVIEW_API, "status": "blocked", "error": {"stage": stage, "code": code},
            "document": None, "summary": None, "structure_violations": [], "groups": []}
    body["review_list"] = build_review_list(body)
    return JSONResponse(status_code=http, content=body)


def _http_status(res: dict) -> int:
    if res["status"] == "ok":
        return 200
    stage, code = res["error"]["stage"], res["error"]["code"]
    if stage in _SERVER_STAGES:
        return 503
    if code.startswith("internal:") or stage == "backend":
        return 500
    return 422


def create_app(settings: Settings | None = None, practice: PracticeSettings | None = None) -> FastAPI:
    app = FastAPI(title="TEPS backend", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)

    def _practice_set():
        ps = practice or PracticeSettings.from_env()
        if ps is None:
            raise PracticeError("settings_missing")
        return cached_practice_set(ps.root, ps.source_id)

    def _settings():
        ps = practice or PracticeSettings.from_env()
        if ps is None:
            raise ReviewError("settings_missing")
        return ps

    @app.get("/review")
    def review_page() -> Response:
        return Response((REVIEW_DIR / "index.html").read_bytes(), media_type="text/html; charset=utf-8",
                        headers=_PAGE_HEADERS)

    @app.get("/review/app.js")
    def review_script() -> Response:
        return Response((REVIEW_DIR / "app.js").read_bytes(), media_type="text/javascript; charset=utf-8",
                        headers=_PAGE_HEADERS)

    @app.get("/api/review/questions")
    def review_questions() -> JSONResponse:
        try:
            ps = _settings()
            return JSONResponse(content=review_items(ps.root, ps.source_id), headers={"Cache-Control": "no-store"})
        except ReviewError as e:
            return _review_error(e.code)
        except Exception:  # noqa: BLE001
            return _review_error("internal_unexpected")

    @app.post("/api/review/verify")
    async def review_verify(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _review_error("request_invalid")
        if not isinstance(body, dict):
            return _review_error("request_invalid")
        try:
            ps = _settings()
            out = verify(ps.root, ps.source_id, body.get("question_id"), body.get("option_id"),
                         confirm=body.get("confirm"), actor=ps.actor, test_mode=ps.test_mode)
            return JSONResponse(content=out, headers={"Cache-Control": "no-store"})
        except ReviewError as e:
            return _review_error(e.code)
        except Exception:  # noqa: BLE001
            return _review_error("internal_unexpected")

    @app.post("/api/practice/analysis")
    async def practice_analysis(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _practice_error("request_invalid")
        if not isinstance(body, dict):
            return _practice_error("request_invalid")
        qid, oid, mode = body.get("question_id"), body.get("option_id"), body.get("mode", "verified")
        if not all(isinstance(x, str) for x in (qid, oid, mode)):
            return _practice_error("request_invalid")
        try:
            ps = practice or PracticeSettings.from_env()
            return JSONResponse(content=analyse(_practice_set(), qid, oid, mode,
                                                notes_path=ps.notes_path if ps else None,
                                                ai_path=ps.ai_path if ps else None),
                                headers={"Cache-Control": "no-store"})
        except (PracticeError, NotesError) as e:
            return _practice_error(e.code)
        except Exception:  # noqa: BLE001
            return _practice_error("internal_unexpected")

    @app.post("/api/practice/explanation")
    async def practice_explanation(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _practice_error("request_invalid")
        if not isinstance(body, dict):
            return _practice_error("request_invalid")
        qid, oid, mode = body.get("question_id"), body.get("option_id"), body.get("mode", "verified")
        if not all(isinstance(x, str) for x in (qid, oid, mode)):
            return _practice_error("request_invalid")
        try:
            ps = practice or PracticeSettings.from_env()
            return JSONResponse(content=ai_explanation(_practice_set(), qid, oid, mode,
                                                       path=ps.ai_path if ps else None),
                                headers={"Cache-Control": "no-store"})
        except PracticeError as e:
            return _practice_error(e.code)
        except Exception:  # noqa: BLE001
            return _practice_error("internal_unexpected")

    @app.post("/api/practice/notes")
    async def practice_notes(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _practice_error("request_invalid")
        if not isinstance(body, dict) or not isinstance(body.get("question_id"), str):
            return _practice_error("request_invalid")
        dist = body.get("distractor")
        if dist is not None and (not isinstance(dist, dict) or not isinstance(dist.get("option_id"), str)):
            return _practice_error("request_invalid")
        try:
            ps = practice or PracticeSettings.from_env()
            if ps is None:
                raise PracticeError("settings_missing")
            d = None if dist is None else {k: v for k, v in dist.items() if k != "option_id"}
            out = save_note(ps.notes_path, _practice_set(), body["question_id"], key=body.get("key"),
                            distractor_option_id=None if dist is None else dist["option_id"], distractor=d,
                            author=ps.actor)
            return JSONResponse(content={"status": "ok", "note": {"state": out["state"]}},
                                headers={"Cache-Control": "no-store"})
        except (PracticeError, NotesError) as e:
            return _practice_error(e.code)
        except Exception:  # noqa: BLE001
            return _practice_error("internal_unexpected")

    @app.get("/practice")
    def practice_page() -> Response:
        return Response((PRACTICE_DIR / "index.html").read_bytes(), media_type="text/html; charset=utf-8",
                        headers=_PAGE_HEADERS)

    @app.get("/practice/app.js")
    def practice_script() -> Response:
        return Response((PRACTICE_DIR / "app.js").read_bytes(), media_type="text/javascript; charset=utf-8",
                        headers=_PAGE_HEADERS)

    @app.get("/records")
    def records_page() -> Response:
        return Response((RECORDS_DIR / "index.html").read_bytes(), media_type="text/html; charset=utf-8",
                        headers=_PAGE_HEADERS)

    @app.get("/records/app.js")
    def records_script() -> Response:
        return Response((RECORDS_DIR / "app.js").read_bytes(), media_type="text/javascript; charset=utf-8",
                        headers=_PAGE_HEADERS)

    def _records(fn):
        try:
            ps = practice or PracticeSettings.from_env()
            if ps is None:
                raise PracticeError("settings_missing")
            return JSONResponse(content=fn(ps, _practice_set()), headers={"Cache-Control": "no-store"})
        except (PracticeError, RecordsError) as e:
            return _practice_error(e.code)
        except Exception:  # noqa: BLE001
            return _practice_error("internal_unexpected")

    async def _body(request: Request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return None
        return body if isinstance(body, dict) else None

    @app.get("/api/practice/records/status")
    def records_status() -> JSONResponse:
        ps = practice or PracticeSettings.from_env()
        return JSONResponse(content={"api": PRACTICE_API, "status": "ok",
                                     "configured": bool(ps and ps.records_path)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/practice/records/session")
    async def records_start(request: Request) -> JSONResponse:
        body = await _body(request)
        if body is None or not isinstance(body.get("mode", "verified"), str):
            return _practice_error("request_invalid")
        return _records(lambda ps, s: start_session(ps.records_path, s, body.get("mode", "verified"),
                                                    count=body.get("count"), practice_root=ps.root))

    @app.get("/vocabulary")
    def vocabulary_page() -> Response:
        return Response((VOCAB_DIR / "index.html").read_bytes(), media_type="text/html; charset=utf-8",
                        headers=_PAGE_HEADERS)

    @app.get("/vocabulary/app.js")
    def vocabulary_script() -> Response:
        return Response((VOCAB_DIR / "app.js").read_bytes(), media_type="text/javascript; charset=utf-8",
                        headers=_PAGE_HEADERS)

    @app.get("/api/vocabulary")
    def vocabulary_list(q: str = "", status: str = "") -> JSONResponse:
        return _records(lambda ps, s: list_words(ps.records_path, s, q=q, status=status, practice_root=ps.root))

    @app.post("/api/vocabulary/add")
    async def vocabulary_add(request: Request) -> JSONResponse:
        body = await _body(request)
        if body is None or not isinstance(body.get("word"), str) \
                or not isinstance(body.get("question_id", ""), (str, type(None))):
            return _practice_error("request_invalid")
        return _records(lambda ps, s: add_word(ps.records_path, s, body["word"], note=body.get("note"),
                                               question_id=body.get("question_id") or None, practice_root=ps.root))

    @app.post("/api/vocabulary/update")
    async def vocabulary_update(request: Request) -> JSONResponse:
        body = await _body(request)
        if body is None or not isinstance(body.get("entry_id"), str):
            return _practice_error("request_invalid")
        return _records(lambda ps, s: update_word(ps.records_path, s, body["entry_id"], note=body.get("note"),
                                                  status=body.get("status"), practice_root=ps.root))

    @app.post("/api/vocabulary/delete")
    async def vocabulary_delete(request: Request) -> JSONResponse:
        body = await _body(request)
        if body is None or not isinstance(body.get("entry_id"), str):
            return _practice_error("request_invalid")
        return _records(lambda ps, s: delete_word(ps.records_path, s, body["entry_id"], practice_root=ps.root))

    @app.get("/api/practice/records/reason")
    def records_reason_options(session_id: str = "", attempt_id: str = "") -> JSONResponse:
        return _records(lambda ps, s: reason_options(ps.records_path, s, session_id, attempt_id, ai_path=ps.ai_path,
                                                     practice_root=ps.root))

    @app.post("/api/practice/records/reason")
    async def records_reason(request: Request) -> JSONResponse:
        body = await _body(request)
        if body is None or not all(isinstance(body.get(k), str) for k in ("session_id", "attempt_id", "choice")):
            return _practice_error("request_invalid")
        return _records(lambda ps, s: record_reason(ps.records_path, s, body["session_id"], body["attempt_id"],
                                                    body["choice"], ai_path=ps.ai_path, practice_root=ps.root))

    @app.get("/api/practice/records/stats")
    def records_stats() -> JSONResponse:
        return _records(lambda ps, s: reason_stats(ps.records_path, s, ai_path=ps.ai_path, practice_root=ps.root))

    @app.get("/api/practice/records/options")
    def records_options(mode: str = "verified") -> JSONResponse:
        return _records(lambda ps, s: plan_options(ps.records_path, s, mode, practice_root=ps.root))

    @app.get("/api/practice/records/sessions/{session_id}/result")
    def records_result(session_id: str) -> JSONResponse:
        return _records(lambda ps, s: session_result(ps.records_path, s, session_id, practice_root=ps.root))

    @app.post("/api/practice/records/retry")
    async def records_retry(request: Request) -> JSONResponse:
        body = await _body(request)
        if body is None or not isinstance(body.get("session_id"), str):
            return _practice_error("request_invalid")
        return _records(lambda ps, s: start_retry_session(ps.records_path, s, body["session_id"],
                                                          practice_root=ps.root))

    @app.get("/api/practice/records/sessions/{session_id}/plan")
    def records_plan(session_id: str) -> JSONResponse:
        return _records(lambda ps, s: session_plan(ps.records_path, s, session_id, practice_root=ps.root))

    @app.post("/api/practice/records/attempt")
    async def records_attempt(request: Request) -> JSONResponse:
        body = await _body(request)
        keys = ("session_id", "question_id", "option_id")
        if body is None or not all(isinstance(body.get(k), str) for k in keys) \
                or not isinstance(body.get("mode", "verified"), str):
            return _practice_error("request_invalid")
        return _records(lambda ps, s: record_attempt(ps.records_path, s, body["session_id"], body["question_id"],
                                                     body["option_id"], body.get("mode", "verified"),
                                                     practice_root=ps.root))

    @app.get("/api/practice/records/sessions")
    def records_sessions() -> JSONResponse:
        return _records(lambda ps, s: list_sessions(ps.records_path, s, practice_root=ps.root))

    @app.get("/api/practice/records/sessions/{session_id}")
    def records_session(session_id: str) -> JSONResponse:
        return _records(lambda ps, s: session_detail(ps.records_path, s, session_id, practice_root=ps.root))

    @app.get("/api/practice/records/wrong")
    def records_wrong() -> JSONResponse:
        return _records(lambda ps, s: wrong_note(ps.records_path, s, practice_root=ps.root))

    @app.get("/api/practice/questions")
    def practice_questions(mode: str = "verified") -> JSONResponse:
        try:
            return JSONResponse(content=_practice_set().to_dict(mode), headers={"Cache-Control": "no-store"})
        except PracticeError as e:
            return _practice_error(e.code)
        except Exception:  # noqa: BLE001 - fail closed, no message
            return _practice_error("internal_unexpected")

    @app.post("/api/practice/check")
    async def practice_check(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _practice_error("request_invalid")
        qid, oid = (body.get("question_id"), body.get("option_id")) if isinstance(body, dict) else (None, None)
        mode = body.get("mode", "verified") if isinstance(body, dict) else None
        if not isinstance(qid, str) or not isinstance(oid, str) or not isinstance(mode, str):
            return _practice_error("request_invalid")
        try:
            return JSONResponse(content=check_answer(_practice_set(), qid, oid, mode),
                                headers={"Cache-Control": "no-store"})
        except PracticeError as e:
            return _practice_error(e.code)
        except Exception:  # noqa: BLE001
            return _practice_error("internal_unexpected")

    @app.get("/docx/preview")
    def preview_page() -> Response:
        return Response((FRONTEND_DIR / "index.html").read_bytes(), media_type="text/html; charset=utf-8",
                        headers=_PAGE_HEADERS)

    @app.get("/docx/preview/app.js")
    def preview_script() -> Response:
        return Response((FRONTEND_DIR / "app.js").read_bytes(), media_type="text/javascript; charset=utf-8",
                        headers=_PAGE_HEADERS)

    @app.post("/api/docx/preview")
    async def docx_preview(file: UploadFile = File(...), source_id: str = Form(...)) -> JSONResponse:
        s = settings or Settings.from_env()
        if s is None:
            return _error(503, "server", "settings_missing")
        tmp = Path(tempfile.mkdtemp(prefix="teps_docx_preview_", dir=s.temp_root))
        try:
            target = tmp / "upload.docx"                  # fixed name: the client file name is never used
            size = 0
            with open(target, "xb") as out:
                while chunk := await file.read(_CHUNK):
                    size += len(chunk)
                    if size > s.max_upload_bytes:
                        return _error(413, "upload", "too_large")
                    out.write(chunk)
            if size == 0:
                return _error(422, "upload", "empty")
            res = preview_docx(target, s.config_path, s.profile_path, source_id)
            try:
                review = build_review_list(res)
            except ReviewListError:
                return _error(500, "backend", "review_list_inconsistent")
            return JSONResponse(status_code=_http_status(res), content={**res, "review_list": review})
        except Exception:  # noqa: BLE001 - fail closed, no message
            return _error(500, "server", "internal:unexpected")
        finally:
            await file.close()
            shutil.rmtree(tmp, ignore_errors=True)

    return app


app = create_app()
