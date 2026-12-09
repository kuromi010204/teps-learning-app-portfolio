// TEPS answer review page. One question at a time from GET /api/review/questions. The candidate answer (the
// option the source's answer mark points to) is shown as UNVERIFIED. Nothing is written until the user presses
// "이 정답 승인…" and then "검증 기록" in the confirmation box; that single click sends ONE
// POST /api/review/verify {question_id, option_id, confirm: true}. There is no bulk approval. Text is written with
// textContent only; nothing is stored in the browser.
"use strict";

const $ = (id) => document.getElementById(id);
const state = { items: [], index: 0, busy: false };

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function showError(text) {
  $("error").textContent = text;
  $("error").hidden = false;
  $("progress").textContent = "";
}

function counts() {
  const v = state.items.filter((i) => i.answer_status === "verified").length;
  $("counts").textContent = `검증 완료 ${v}개 · 미검증 ${state.items.length - v}개 (전체 ${state.items.length}개)`;
}

function render() {
  const q = state.items[state.index];
  $("question").hidden = false;
  $("progress").textContent = `${state.index + 1} / ${state.items.length}`;
  $("passage").textContent = q.passage.text;
  $("stem").textContent = q.stem;
  const cand = q.candidate;
  const list = $("options");
  list.replaceChildren();
  q.options.forEach((o) => {
    const li = el("li", "opt" + (cand && cand.option_id === o.option_id ? " cand" : ""));
    li.append(el("span", "label", o.label), el("span", "text", o.text));
    list.append(li);
  });
  const st = $("status");
  st.className = "status";
  if (q.answer_status === "verified") {
    st.classList.add("verified");
    st.textContent = "검증 완료: 이 문항은 연습 화면에서 채점됩니다.";
  } else if (cand) {
    st.textContent = `미검증 후보 정답: ${cand.label} (원문 정답 표시에서 읽은 값, 아직 검증되지 않음)` +
      (q.requires_human_review ? " · 파서가 사람 검토를 요청한 문항" : "");
  } else {
    st.textContent = "검토할 후보 정답이 없습니다.";
  }
  $("approve").disabled = !cand || state.busy;
  $("prev").disabled = state.index === 0;
  $("next").disabled = state.index === state.items.length - 1;
  $("confirm").hidden = true;
  counts();
}

function openConfirm() {
  const q = state.items[state.index];
  if (!q.candidate) return;
  $("confirmText").textContent = `문항 ${q.number}의 정답을 "${q.candidate.label}"(으)로 검증 기록합니다. ` +
    "기록 후에는 이 화면에서 되돌릴 수 없습니다. 원문과 선택지를 직접 확인했을 때만 누르세요.";
  $("confirm").hidden = false;
  $("approve").disabled = true;
  $("msg").textContent = "";
}

function cancelConfirm() {
  $("confirm").hidden = true;
  $("msg").className = "msg";
  $("msg").textContent = "취소했습니다. 기록하지 않았습니다.";
  render();
}

async function confirmYes() {
  const q = state.items[state.index];
  if (!q.candidate || state.busy) return;
  state.busy = true;
  $("confirmYes").disabled = true;
  const msg = $("msg");
  try {
    const res = await fetch("/api/review/verify", {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question_id: q.question_id, option_id: q.candidate.option_id, confirm: true }),
    });
    const body = await res.json();
    if (!res.ok || body.status !== "ok") throw new Error(body.error ? body.error.code : String(res.status));
    q.answer_status = "verified";
    q.candidate = null;
    msg.className = "msg ok";
    msg.textContent = "검증 기록을 남겼습니다.";
  } catch (e) {
    msg.className = "msg bad";
    msg.textContent = "기록하지 못했습니다: " + e.message;
  } finally {
    state.busy = false;
    $("confirmYes").disabled = false;
  }
  render();
}

function move(step) {
  const n = state.index + step;
  if (n < 0 || n >= state.items.length) return;
  state.index = n;
  $("msg").textContent = "";
  render();
  window.scrollTo(0, 0);
}

function nextOpen() {
  for (let i = state.index + 1; i < state.items.length; i++) {
    if (state.items[i].answer_status !== "verified") { move(i - state.index); return; }
  }
  $("msg").className = "msg";
  $("msg").textContent = "뒤쪽에 미검증 문항이 없습니다.";
}

async function start() {
  $("prev").addEventListener("click", () => move(-1));
  $("next").addEventListener("click", () => move(1));
  $("nextOpen").addEventListener("click", nextOpen);
  $("approve").addEventListener("click", openConfirm);
  $("confirmNo").addEventListener("click", cancelConfirm);
  $("confirmYes").addEventListener("click", confirmYes);
  try {
    const res = await fetch("/api/review/questions", { cache: "no-store" });
    const body = await res.json();
    if (!res.ok || body.status !== "ok") {
      showError("문항을 불러오지 못했습니다: " + (body.error ? body.error.code : String(res.status)));
      return;
    }
    state.items = body.items;
    render();
  } catch (e) {
    showError("서버에 연결하지 못했습니다.");
  }
}

start();
