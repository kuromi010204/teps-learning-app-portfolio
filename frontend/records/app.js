// TEPS practice records page: sessions by date and 회차, one session's attempts, and the wrong-answer note, from
// /api/practice/records/*. Only IDs, labels, results and times come from the server (no question text). Text is written
// with textContent only; nothing is stored in the browser.
"use strict";

const $ = (id) => document.getElementById(id);
const PROV_SHORT = "잠정 정답";   // details: the "잠정"이란? box on the page (B25)
const STATE = { changed: "문항이 바뀜(이전 버전 기록)", missing: "현재 자료에 없는 문항" };

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function row(cells, cls) {
  const tr = el("tr", cls);
  cells.forEach((c) => {
    const td = el("td");
    if (c instanceof Node) td.append(c); else td.textContent = c;
    tr.append(td);
  });
  return tr;
}

function head(table, names) {
  table.replaceChildren();
  const tr = el("tr");
  names.forEach((n) => tr.append(el("th", null, n)));
  table.append(tr);
}

function time(iso) {
  return iso ? iso.slice(0, 16).replace("T", " ") : "";
}

function modeName(mode) {
  return mode === "provisional" ? "잠정 채점" : "검증된 정답";
}

function result(a) {
  const span = el("span", a.is_correct ? "ok" : "bad", a.is_correct ? "정답" : "오답");
  const wrap = el("span");
  wrap.append(span);
  if (a.provisional) wrap.append(el("span", "badge prov", "잠정"));
  return wrap;
}

function retry(a, mode) {
  const link = el("a", null, "다시 풀기");
  link.setAttribute("href", `/practice?mode=${mode === "provisional" ? "provisional" : "verified"}&q=` +
    encodeURIComponent(a.question_id));
  return link;
}

function question(a) {
  const span = el("span", null, a.number ? `${a.number}번` : "-");
  if (a.question_state !== "current") span.append(el("span", "badge", STATE[a.question_state] || a.question_state));
  return span;
}

async function get(url) {
  const res = await fetch(url, { cache: "no-store" });
  const body = await res.json();
  if (!res.ok || body.status !== "ok") throw new Error(body.error ? body.error.code : String(res.status));
  return body;
}

async function showSession(s, tr) {
  document.querySelectorAll("#sessions tr.sel").forEach((x) => x.classList.remove("sel"));
  tr.classList.add("sel");
  const body = await get("/api/practice/records/sessions/" + encodeURIComponent(s.session_id));
  $("detail").hidden = false;
  $("detailTitle").textContent = `${s.date} · ${s.ordinal}회차 (${modeName(s.mode)})`;
  await showResult(s);
  const t = $("attempts");
  head(t, ["문항", "고른 답", "정답 후보", "결과", "내가 고른 오답 이유", "시각", ""]);
  body.attempts.forEach((a) => t.append(row([question(a), a.chosen_label || "-", a.answer_label || "-", result(a),
    a.is_correct ? "" : a.reason ? a.reason.label + (a.reason.is_hold ? " (보류)" : "") : "미선택",
    time(a.answered_at), retry(a, s.mode)])));
}

// Session result and wrong-answer retry (B22). Each question counts once, by its latest answer in the session;
// verified and provisional (DOCX-mark) results are shown apart and never added; unanswered questions are not scored.
function reasonText(a) {
  return a.reason ? a.reason.label + (a.reason.is_hold ? " (보류)" : "") : "미선택";
}

async function showResult(s) {
  const box = $("result");
  box.replaceChildren();
  const r = await get("/api/practice/records/sessions/" + encodeURIComponent(s.session_id) + "/result");
  if (r.origin) {
    box.append(el("p", "badge prov", `오답 재연습 회차 · 원래 ${r.origin.ordinal || "?"}회차의 오답`));
  }
  box.append(el("p", null, s.planned
    ? `출제 ${r.total}문항 · 답한 문항 ${r.answered} · 미응답 ${r.unanswered}`
    : `자유 연습 회차 · 답한 문항 ${r.answered}`));
  const v = r.results.verified;
  const p = r.results.provisional;
  box.append(el("p", null, `검증된 정답 기준: 정답 ${v.correct} · 오답 ${v.wrong}`));
  box.append(el("p", "prov", `잠정 채점 기준: 잠정 정답과 같음 ${p.correct} · 다름 ${p.wrong}`));
  box.append(el("p", "muted", "두 기준은 합치지 않습니다. 문항마다 이 회차의 마지막 답으로 셉니다. 미응답은 채점하지 않습니다." +
    (r.missing_questions ? ` 현재 자료에 없는 문항 ${r.missing_questions}개.` : "")));
  const t = el("table");
  head(t, ["오답 문항", "고른 답", "정답 후보", "내가 고른 오답 이유", ""]);
  if (!r.wrong.length) t.append(row(["오답 없음", "", "", "", ""]));
  r.wrong.forEach((a) => {
    const cand = el("span", null, a.answer_label || "-");
    if (a.provisional) cand.append(el("span", "badge prov", "잠정"));
    t.append(row([question(a), a.chosen_label || "-", cand, reasonText(a), retry(a, s.mode)]));
  });
  box.append(el("p", "muted", `이 회차 오답 ${r.wrong.length}개 · 내가 유형을 고른 오답 ${r.reasons.picked}, ` +
    `보류 ${r.reasons.held}, 미선택 ${r.reasons.unselected}`), el("div", "wrap"));
  box.lastChild.append(t);
  const bar = el("p");
  const msg = el("span", "muted");
  if (r.wrong.length) {
    const b = el("button", null, `이 회차 오답만 다시 풀기 (${r.wrong.length}문항, 새 회차)`);
    b.type = "button";
    b.addEventListener("click", async () => {
      b.disabled = true;
      try {
        const res = await fetch("/api/practice/records/retry", {
          method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: s.session_id }),
        });
        const out = await res.json();
        if (!res.ok || out.status !== "ok") throw new Error(out.error ? out.error.code : String(res.status));
        window.location.href = `/practice?mode=${out.mode === "provisional" ? "provisional" : "verified"}&session=` +
          encodeURIComponent(out.session_id);
      } catch (e) {
        msg.textContent = e.message === "no_wrong_answers" ? " 이 회차에는 오답이 없어 재연습 회차를 만들지 않습니다."
          : " 재연습 회차를 만들지 못했습니다: " + e.message;
        b.disabled = false;
      }
    });
    bar.append(b);
  } else {
    msg.textContent = "이 회차에는 오답이 없어 재연습 회차를 만들지 않습니다.";
  }
  bar.append(msg);
  box.append(bar);
  if (r.retry_sessions.length) {
    box.append(el("p", "muted", "이 회차로 만든 오답 재연습: " +
      r.retry_sessions.map((c) => `${c.ordinal}회차(${c.planned_answered}/${c.planned})`).join(", ")));
  }
}

async function start() {
  const err = (e) => {
    $("error").hidden = false;
    $("error").textContent = e.message === "not_configured"
      ? "풀이 기록 저장 위치가 설정되지 않았습니다. (TEPS_PRACTICE_RECORDS)"
      : "기록을 불러오지 못했습니다: " + e.message;
  };
  try {
    const body = await get("/api/practice/records/sessions");
    const t = $("sessions");
    head(t, ["날짜", "회차", "채점 방식", "푼 문항", "정답", "오답", "잠정", ""]);
    if (!body.sessions.length) t.append(row(["기록 없음", "", "", "", "", "", "", ""]));
    body.sessions.forEach((s) => {
      let progress = "자유 연습";
      const ordinalOf = (sid) => (body.sessions.find((x) => x.session_id === sid) || {}).ordinal;
      if (s.planned) {
        if (s.planned_answered < s.planned) {
          progress = el("a", null, `이어서 풀기 (${s.planned_answered}/${s.planned})`);
          progress.setAttribute("href", `/practice?mode=${s.mode === "provisional" ? "provisional" : "verified"}` +
            "&session=" + encodeURIComponent(s.session_id));
        } else {
          progress = `${s.planned}문항 회차 완료`;
        }
        if (s.origin) {
          const wrap = el("span", null, `오답 재연습(원래 ${ordinalOf(s.origin.session_id) || "?"}회차) · `);
          wrap.append(progress instanceof Node ? progress : document.createTextNode(progress));
          progress = wrap;
        }
      }
      const tr = row([s.date, `${s.ordinal}회차`, modeName(s.mode), String(s.questions), String(s.correct),
        String(s.wrong), String(s.provisional), progress], "pick");
      tr.addEventListener("click", () => showSession(s, tr).catch(err));
      t.append(tr);
    });
    const w = await get("/api/practice/records/wrong");
    const wt = $("wrong");
    head(wt, ["문항", "마지막으로 고른 답", "정답 후보", "틀린 횟수", "마지막 풀이", ""]);
    if (!w.items.length) wt.append(row(["오답 없음", "", "", "", "", ""]));
    w.items.forEach((a) => {
      const cand = el("span", null, a.answer_label || "-");
      if (a.provisional) cand.append(el("span", "badge prov", PROV_SHORT));
      wt.append(row([question(a), a.chosen_label || "-", cand, `${a.total_wrong} / ${a.total_attempts}`,
        `${time(a.answered_at)} (${a.session_ordinal}회차)`, retry(a, a.mode)]));
    });
    await showStats();
  } catch (e) {
    err(e);
  }
}

// Learner-chosen reasons (B20). Only categories the learner picked are counted; the share of each category uses the
// wrong attempts with a picked category as denominator. Holds and unselected attempts are shown apart, AI candidates
// in their own block, and verified scoring apart from provisional (DOCX-mark) scoring.
function pct(n, d) {
  return d ? ` (${Math.round((100 * n) / d)}%)` : "";
}

async function showStats() {
  const st = await get("/api/practice/records/stats");
  const box = $("stats");
  box.replaceChildren();
  const L = st.labels;
  [["verified", "검증된 정답 기준"], ["provisional", "잠정 채점 기준"]].forEach(([key, title]) => {
    const b = st.bases[key];
    const sec = el("section", "statbox");
    sec.append(el("h3", null, title));
    if (!b.wrong_attempts) { sec.append(el("p", "muted", "기록된 오답 없음")); box.append(sec); return; }
    sec.append(el("p", null, `오답 ${b.wrong_attempts}회 중 내가 유형을 고른 오답 ${b.picked}회 · ` +
      `보류: 잘 모르겠음 ${b.held.unsure}회, 제시된 유형과 다름 ${b.held.not_listed}회 · 미선택 ${b.unselected}회`));
    sec.append(el("p", "muted", `비율의 분모는 내가 유형을 고른 오답 ${b.picked}회입니다 (보류·미선택 제외, 오답마다 따로 셈).`));
    const t = el("table");
    head(t, ["내가 고른 유형", "횟수"]);
    const cats = Object.entries(b.by_category).sort((x, y) => y[1] - x[1]);
    if (!cats.length) t.append(row(["아직 없음", ""]));
    cats.forEach(([c, n]) => t.append(row([L[c] || c, `${n}${pct(n, b.picked)}`])));
    sec.append(t);
    const t2 = el("table");
    head(t2, ["문항 유형", "오답", "유형을 고른 오답", "고른 유형"]);
    Object.entries(b.by_question_type).forEach(([qt, v]) => t2.append(row([qt, String(v.wrong_attempts), String(v.picked),
      Object.entries(v.by_category).map(([c, n]) => `${L[c] || c} ${n}`).join(", ") || "-"])));
    sec.append(el("p", "muted", "문항 유형별 분포"), t2);
    const kinds = Object.entries(b.by_ai_kind);
    if (kinds.length) {
      const t3 = el("table");
      head(t3, ["문항 유형(AI)", "내가 고른 유형"]);
      kinds.forEach(([k, v]) => t3.append(row([k, Object.entries(v).map(([c, n]) => `${L[c] || c} ${n}`).join(", ")])));
      sec.append(t3);
    }
    const ai = b.ai;
    sec.append(el("p", "muted", `참고 · AI 후보(통계에 더하지 않음): AI 후보가 있던 오답 ` +
      `${ai.attempts_with_candidates}회, 후보 언급 ` +
      (Object.entries(ai.candidate_mentions).map(([c, n]) => `${L[c] || c} ${n}`).join(", ") || "없음")));
    box.append(sec);
  });
}

start();
