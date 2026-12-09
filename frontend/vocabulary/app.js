// TEPS vocabulary page: the learner's own saved words (/api/vocabulary). Search, status change, note edit and delete.
// Text is written with textContent / value only, never parsed as HTML; nothing is stored in the browser.
"use strict";

const $ = (id) => document.getElementById(id);
const STATUS = { new: "미학습", learning: "학습 중", known: "익힘" };
const ERR = {
  not_configured: "단어장 저장 위치가 없습니다. 다른 위치에 대신 저장하지 않습니다.",
  records_location_invalid: "단어장 저장 위치가 안전하지 않습니다 (저장소나 문항 데이터 폴더 안). 다른 위치에 대신 저장하지 않습니다.",
  vocabulary_unreadable: "단어장 파일을 읽을 수 없습니다. 파일을 고치기 전에는 저장하지 않습니다.",
  note_invalid: "메모는 300자까지 쓸 수 있습니다.",
};

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

async function call(url, data) {
  const res = await fetch(url, data === undefined ? { cache: "no-store" } : {
    method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  });
  const body = await res.json();
  if (!res.ok || body.status !== "ok") throw new Error(body.error ? body.error.code : String(res.status));
  return body;
}

function showError(e) {
  $("error").hidden = false;
  $("error").textContent = ERR[e.message] || "처리하지 못했습니다: " + e.message;
}

function entryBox(e) {
  const box = el("div", "entry");
  const head = el("div", "row");
  head.append(el("span", "word", e.word), el("span", "badge", STATUS[e.status] || e.status));
  box.append(head);
  const note = el("textarea");
  note.maxLength = 300;
  note.value = e.note;
  note.placeholder = "내 메모 (선택)";
  note.setAttribute("aria-label", e.word + " 메모");
  box.append(note);
  const row = el("div", "row");
  const st = el("select");
  Object.entries(STATUS).forEach(([k, v]) => st.append(new Option(v, k)));
  st.value = e.status;
  st.setAttribute("aria-label", e.word + " 학습 상태");
  const save = el("button", null, "저장");
  save.type = "button";
  const del = el("button", null, "삭제");
  del.type = "button";
  const msg = el("span", "muted");
  save.addEventListener("click", async () => {
    try {
      await call("/api/vocabulary/update", { entry_id: e.entry_id, note: note.value, status: st.value });
      msg.textContent = "저장했습니다.";
      load();
    } catch (err) { msg.textContent = ERR[err.message] || "저장하지 못했습니다: " + err.message; }
  });
  let armed = false;
  del.addEventListener("click", async () => {
    if (!armed) { armed = true; del.textContent = "한 번 더 누르면 삭제"; return; }
    try {
      await call("/api/vocabulary/delete", { entry_id: e.entry_id });
      load();
    } catch (err) { msg.textContent = "삭제하지 못했습니다: " + err.message; }
  });
  row.append(st, save, del, msg);
  box.append(row);
  const refs = e.refs.filter((r) => r.number);
  const src = el("p", "muted", "추가: " + e.created_at.slice(0, 16).replace("T", " ") +
    " · 수정: " + e.updated_at.slice(0, 16).replace("T", " "));
  if (refs.length) {
    src.append(document.createTextNode(" · 출처 문항: "));
    refs.forEach((r, i) => {
      const a = el("a", null, `${r.number}번`);
      a.setAttribute("href", "/practice?mode=provisional&q=" + encodeURIComponent(r.question_id));
      if (i) src.append(document.createTextNode(", "));
      src.append(a);
    });
  }
  box.append(src);
  return box;
}

let timer = null;
async function load() {
  try {
    const params = new URLSearchParams({ q: $("q").value, status: $("filter").value });
    const body = await call("/api/vocabulary?" + params.toString());
    $("error").hidden = true;
    $("counts").textContent = `전체 ${body.total}개 · 미학습 ${body.counts.new} · 학습 중 ${body.counts.learning} · 익힘 ${body.counts.known}`;
    const list = $("list");
    list.replaceChildren();
    if (!body.entries.length) list.append(el("p", "muted", body.total ? "검색 결과가 없습니다." : "아직 저장한 단어가 없습니다."));
    body.entries.forEach((e) => list.append(entryBox(e)));
  } catch (e) {
    showError(e);
  }
}

$("q").addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(load, 200); });
$("filter").addEventListener("change", load);
load();
