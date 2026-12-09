// DOCX preview screen (plain JS, no framework). Calls POST /api/docx/preview and renders the B5 response.
// Server values are written with textContent only. Nothing is stored in the browser.
"use strict";

const SOURCE_ID = /^src_[a-z0-9][a-z0-9_]*$/;
const MESSAGES = {
  "upload|too_large": "파일이 너무 큽니다 (최대 16 MiB).",
  "upload|empty": "빈 파일입니다.",
  "input|source_id_invalid": "source_id 형식이 올바르지 않습니다. src_ 로 시작하고 소문자·숫자·밑줄만 쓸 수 있습니다.",
  "server|settings_missing": "서버 설정(설정 파일·클래스 프로필 경로)이 없습니다. 서버를 설정한 뒤 다시 시도하세요.",
};
const STAGE_MESSAGES = {
  s1: "DOCX 파일을 열거나 읽을 수 없어 문서 전체가 거부되었습니다.",
  s2: "문서 구조 처리 중 문서 전체가 거부되었습니다.",
  s3: "정규화 처리 중 문서 전체가 거부되었습니다.",
  s2_config: "서버의 설정 파일을 읽을 수 없습니다.",
  s3_profile: "서버의 클래스 프로필을 읽을 수 없습니다.",
  backend: "서버가 응답을 만드는 중 문제가 생겼습니다.",
  server: "서버 내부 오류가 발생했습니다.",
};

const $ = (id) => document.getElementById(id);
// Detail blocks of the current response, for the review list's "보기" links. Key: group_ordinal + group_fingerprint.
let groupIndex = new Map();
const groupKey = (ordinal, fingerprint) => String(ordinal) + "|" + String(fingerprint);

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined && text !== null) e.textContent = String(text);
  if (cls) e.className = cls;
  return e;
}

function row(cells) {
  const tr = document.createElement("tr");
  for (const c of cells) {
    const td = document.createElement("td");
    if (c instanceof Node) td.appendChild(c); else td.textContent = c === null || c === undefined ? "–" : String(c);
    tr.appendChild(td);
  }
  return tr;
}

function codeList(values) {
  const wrap = document.createElement("div");
  for (const v of values || []) wrap.appendChild(el("div")).appendChild(el("code", v));
  return wrap;
}

function clear(id) { const n = $(id); while (n.firstChild) n.removeChild(n.firstChild); }

function showBanner(kind, title, text) {
  $("result").hidden = false;
  $("banner").className = "banner " + kind;
  $("banner-title").textContent = title;
  $("banner-text").textContent = text || "";
}

function resetView() {
  groupIndex = new Map();
  for (const id of ["stats", "groups", "details", "review"]) clear(id);
  $("groups-section").hidden = true;
  $("details-section").hidden = true;
  $("review-section").hidden = true;
  $("review-empty").hidden = true;
}

function errorText(err) {
  if (!err || typeof err !== "object") return "알 수 없는 오류입니다.";
  const key = err.stage + "|" + err.code;
  const msg = MESSAGES[key] || STAGE_MESSAGES[err.stage] || "요청을 처리하지 못했습니다.";
  return msg + " (코드: " + err.stage + " / " + err.code + ")";
}

function isPreview(body) {
  return body && typeof body === "object" && typeof body.status === "string" &&
    Array.isArray(body.groups) && body.review_list && Array.isArray(body.review_list.items);
}

function render(httpStatus, body) {
  resetView();
  if (!isPreview(body)) {
    const missing = body && Array.isArray(body.detail);       // FastAPI validation error shape
    showBanner("bad", "오류", missing ? "필수 입력(파일, source_id)이 빠졌습니다." :
      "서버 응답을 해석할 수 없습니다. (HTTP " + httpStatus + ")");
    return;
  }
  if (body.status === "blocked") {
    showBanner("bad", "차단됨 (blocked)", errorText(body.error));
    return;
  }
  const s = body.summary || {};
  const drafts = Number(s.draft_groups || 0);
  if (drafts > 0) showBanner("warn", "처리됨 · draft " + drafts + "개", "draft 그룹은 자동 처리되지 않았습니다. 아래 사유와 검토 목록을 확인하세요.");
  else showBanner("ok", "정상 처리", "모든 그룹이 정상 처리되었습니다.");

  const stats = [["그룹", s.groups], ["정상", s.normal_groups], ["draft", s.draft_groups],
                 ["문항", s.questions], ["문항 기록", s.question_records], ["검토 항목", body.review_list.counts && body.review_list.counts.items]];
  for (const [label, value] of stats) {
    const d = el("div", null, "stat");
    d.appendChild(el("b", value === undefined ? "–" : value));
    d.appendChild(document.createTextNode(label));
    $("stats").appendChild(d);
  }

  for (const g of body.groups) {
    const reasons = (g.draft_reasons || []).map((r) => r.code + "|" + r.detail);
    $("groups").appendChild(row([
      g.group_ordinal, g.directive_class,
      el("span", g.status === "draft" ? "draft" : "정상", "tag " + (g.status === "draft" ? "draft" : "ok")),
      g.question_count,
      g.draft_stage, reasons.length ? codeList(reasons) : null,
    ]));
  }
  $("groups-section").hidden = false;

  for (const g of body.groups) $("details").appendChild(groupDetails(g));
  $("details-section").hidden = false;

  const items = body.review_list.items;
  $("review-count").textContent = String(items.length);
  for (const it of items) {
    const isDraft = it.kind === "draft_group";
    const target = reviewTarget(it);
    $("review").appendChild(row([
      isDraft ? "draft 그룹 (" + it.draft_stage + ")" : (it.record === "passage" ? "지문 검토" : "문항 검토"),
      it.group_ordinal, it.directive_class,
      isDraft ? el("code", it.group_fingerprint) : el("code", it.item_key),
      codeList(isDraft ? it.reasons : it.flags),
      target ? viewButton(target) : el("span", "연결 없음", "muted"),
    ]));
  }
  $("review-table").hidden = items.length === 0;
  $("review-empty").hidden = items.length !== 0;
  $("review-section").hidden = false;
}

// The detail element a review item points to, matched only by keys present in both: the group by group_ordinal AND
// group_fingerprint; a record by its item_key inside that group. No match -> null (no link, nothing guessed).
function reviewTarget(it) {
  const entry = groupIndex.get(groupKey(it.group_ordinal, it.group_fingerprint));
  if (!entry || entry.duplicate) return null;
  if (it.kind === "draft_group") return entry.status === "draft" ? { details: entry.details, el: entry.details } : null;
  if (it.kind !== "record_review" || typeof it.item_key !== "string") return null;
  const elx = it.record === "passage" ? (entry.passageKey === it.item_key ? entry.passage : null)
                                      : (entry.questions.get(it.item_key) || null);
  return elx ? { details: entry.details, el: elx } : null;
}

function viewButton(target) {
  const b = el("button", "보기", "view");
  b.type = "button";
  b.addEventListener("click", () => {
    target.details.open = true;
    for (const prev of document.querySelectorAll(".focus-target")) prev.classList.remove("focus-target");
    target.el.classList.add("focus-target");
    target.el.setAttribute("tabindex", "-1");
    target.el.scrollIntoView({ block: "center" });
    target.el.focus({ preventScroll: true });
  });
  return b;
}

// One collapsible block per group. Only fields present in the response are shown; nothing is inferred.
function groupDetails(g) {
  const d = el("details", null, "group");
  const entry = { details: d, status: g.status, passage: null, passageKey: null, questions: new Map(), duplicate: false };
  const key = groupKey(g.group_ordinal, g.group_fingerprint);
  if (groupIndex.has(key)) groupIndex.get(key).duplicate = true; else groupIndex.set(key, entry);
  const qn = g.question_count === undefined || g.question_count === null ? "–" : g.question_count;
  d.appendChild(el("summary", "그룹 " + g.group_ordinal + " · " + (g.directive_class || "유형 없음") + " · " +
    (g.status === "draft" ? "draft (" + g.draft_stage + ")" : "정상") + " · 문항 " + qn));
  const body = el("div", null, "group-body");
  d.appendChild(body);
  if (g.status === "draft") {
    body.appendChild(el("div", "draft 단계", "label"));
    body.appendChild(el("div", g.draft_stage));
    body.appendChild(el("div", "draft 사유", "label"));
    body.appendChild(codeList((g.draft_reasons || []).map((r) => r.code + "|" + r.detail)));
    body.appendChild(el("p", "draft 그룹은 파서가 지문·문항 기록을 만들지 않았습니다. 원문 내용은 표시하지 않습니다.", "note"));
    return d;
  }
  body.appendChild(el("div", "지문", "label"));
  const ptext = g.passage && g.passage.item && typeof g.passage.item.text === "string" ? g.passage.item.text : null;
  const pEl = ptext === null ? el("div", "(지문 기록 없음)", "muted") : el("div", ptext, "passage");
  body.appendChild(pEl);
  if (ptext !== null && typeof g.passage.item_key === "string") { entry.passage = pEl; entry.passageKey = g.passage.item_key; }
  if (g.passage && g.passage.requires_human_review) body.appendChild(el("div", "검토 필요 표시", "tag draft"));
  (g.questions || []).forEach((q, i) => {
    const box = questionBlock(q, i + 1);
    body.appendChild(box);
    if (typeof q.item_key === "string") {
      if (entry.questions.has(q.item_key)) entry.questions.set(q.item_key, null); else entry.questions.set(q.item_key, box);
    }
  });
  return d;
}

function questionBlock(q, n) {
  const box = el("div", null, "question");
  const item = q.item || {};
  box.appendChild(el("div", "문항 " + n + (item.question_type ? " · " + item.question_type : ""), "label"));
  box.appendChild(typeof item.stem === "string" && item.stem !== "" ? el("div", item.stem, "stem")
                                                                       : el("div", "(발문 없음)", "muted"));
  const marked = q.answer_source && q.answer_source.kind === "docx_marker" && Number.isInteger(q.answer_slot)
    ? q.answer_slot : null;
  const list = el("ol", null, "options");
  for (const o of item.options || []) {
    const li = el("li", "(" + (o.label !== undefined ? o.label : o.slot) + ") " + (o.text === undefined ? "" : o.text));
    if (marked !== null && o.slot === marked) li.appendChild(el("span", "원문 정답 표시 (미검증)", "answer"));
    list.appendChild(li);
  }
  box.appendChild(list);
  if (q.requires_human_review) box.appendChild(el("div", "검토 필요 표시", "tag draft"));
  return box;
}

async function submit(ev) {
  ev.preventDefault();
  const file = $("file").files[0];
  const sourceId = $("source").value.trim();
  resetView();
  if (!file) { showBanner("bad", "입력 확인", "DOCX 파일을 선택하세요."); return; }
  if (!SOURCE_ID.test(sourceId)) { showBanner("bad", "입력 확인", MESSAGES["input|source_id_invalid"]); return; }
  const data = new FormData();
  data.append("file", file);
  data.append("source_id", sourceId);
  $("submit").disabled = true;
  showBanner("ok", "처리 중…", "");
  try {
    const resp = await fetch("/api/docx/preview", { method: "POST", body: data, cache: "no-store" });
    let body = null;
    try { body = await resp.json(); } catch (_) { body = null; }
    render(resp.status, body);
  } catch (_) {
    resetView();
    showBanner("bad", "연결 오류", "서버에 연결할 수 없습니다. 로컬 서버가 실행 중인지 확인하세요.");
  } finally {
    $("submit").disabled = false;
  }
}

$("form").addEventListener("submit", submit);
