// TEPS practice page: one question at a time from GET /api/practice/questions; a choice is checked with
// POST /api/practice/check. Default mode: answers that are not verified are never scored and never shown.
// Provisional mode (/practice?mode=provisional): an unverified question with a well-formed DOCX answer mark is scored
// against that mark, always marked "잠정 정답" (the full DOCX-mark label is explained once, in the #provHelp box) and
// counted apart from verified scoring.
// Text is written with textContent only; nothing is stored in the browser (choices live in memory until the page is
// closed). B24: passage, stem, options and the analysis cannot be selected, copied, cut, dragged or long-pressed; a
// word is tapped instead and only that word goes to the vocabulary field. B25: light theme, short labels ("잠정 정답",
// "AI 분석 · 검토 전") with the details in one collapsible help box, and the internal [[BLANK]] marker is shown as
// ________ (display only: the question data, quotes sent to the server and scoring are unchanged).
"use strict";

const $ = (id) => document.getElementById(id);
const MODE = new URLSearchParams(window.location.search).get("mode") === "provisional" ? "provisional" : "verified";
const PROV_SHORT = "잠정 정답";
const BLANK_MARK = "[[BLANK]]";
const BLANK_SHOWN = "________";
const state = { questions: [], index: 0, chosen: new Map(), results: new Map(), analyses: new Map(),
  selfReport: new Map(), records: { configured: false, sessionId: null, saved: 0 }, plan: null,
  attempts: new Map() };
const PARAMS = new URLSearchParams(window.location.search);
const EXCLUDE_REASON = {
  stem_polarity_unknown: "발문 극성 정보 없음",
  stem_polarity_not_negative: "부정 발문 아님",
  not_a_connector_blank_type: "연결어 빈칸 유형 아님",
  not_irrelevant_sentence: "흐름상 어색한 문장 유형 아님",
  no_time_data: "풀이 시간 기록 없음",
};
const EVIDENCE_REASON = {
  explanation_source_missing: "자료에 해설이 없음",
  ai_analysis_not_enabled: "근거 인용을 검증하는 AI 분석이 아직 켜져 있지 않음",
  category_not_assigned: "오류 유형이 배정되지 않음",
  answer_not_independently_verified: "정답 후보가 독립 검증 전",
  parser_requested_human_review: "자료 검토가 필요한 문항",
  reasoning_not_independently_verified: "설명은 사용자가 쓴 근거 메모이며 독립 검증 전",
  ai_analysis_unreviewed: "설명은 AI가 작성했고 사람이 아직 검토하지 않음",
  ai_analysis_not_shown: "이 문항의 AI 분석을 표시할 수 없음",
  ai_needs_review: "AI 분석이 이 문항을 검토 필요로 표시함",
};
const AI_LABEL = "AI 분석 · 검토 전";
const REVIEW_REASON = {
  candidate_disputed: "AI 분석이 정답 후보와 맞지 않는다고 봄 (선택지 설명은 표시하지 않음)",
  evidence_insufficient: "지문·발문만으로 근거가 충분하지 않음",
  question_text_incomplete: "문항 본문이 불완전해 보임",
  option_ambiguous: "선택지 해석이 모호함",
  multiple_options_fit: "둘 이상의 선택지가 맞아 보임",
  no_option_fits: "맞는 선택지를 찾지 못함",
};
const AI_STATE = {
  not_configured: "AI 분석 자료가 없습니다.",
  unavailable: "AI 분석 파일을 읽지 못했습니다",
  absent: "이 문항의 AI 분석 자료가 없습니다.",
  stale: "AI 분석이 현재 문항·정답 후보와 맞지 않아 표시하지 않습니다",
  invalid: "AI 분석이 자동 검사를 통과하지 못해 표시하지 않습니다",
};
const FEATURE = {
  negative_stem: "부정 발문(NOT 등)", connector_blank: "연결어 빈칸", sentence_flow: "흐름상 어색한 문장 고르기",
};
const ASSESSMENT = { fits: "지문·발문과 맞음", does_not_fit: "지문·발문과 맞지 않음", unclear: "판단 근거 불충분" };
const KIND = {
  blank_completion: "빈칸 완성", main_idea: "주제·요지", detail: "세부 내용", inference: "추론",
  irrelevant_sentence: "흐름상 어색한 문장", vocabulary: "어휘", other: "기타",
};

function evidenceText(code) {
  if (EVIDENCE_REASON[code]) return EVIDENCE_REASON[code];
  if (code.startsWith("ai_review_")) return "AI 검토 사유: " + (REVIEW_REASON[code.slice(10)] || code.slice(10));
  return code;
}

function where(e) {
  return e.found_in === "passage" ? "지문" : e.found_in === "stem" ? "발문" : "선택지";
}
const MISSING = {
  key_reason_with_quote: "정답 후보가 맞는 이유 + 지문·선택지에서 그대로 옮긴 근거 문장",
  chosen_option_reason_with_quote: "고른 선택지가 틀린 이유 + 근거 문장 + 오류 유형",
};
const NOTE_STATE = {
  not_configured: "근거 메모를 저장할 위치가 없어 쓸 수 없습니다.",
  absent: "이 문항의 근거 메모가 아직 없습니다.",
  stale: "저장된 근거 메모가 현재 문항·정답 후보와 맞지 않아 표시하지 않습니다.",
  invalid: "저장된 근거 메모가 검사를 통과하지 못해 표시하지 않습니다.",
};

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

// Display only: the internal blank marker becomes eight underscores on screen.
function shown(text) {
  return String(text).split(BLANK_MARK).join(BLANK_SHOWN);
}

function showError(text) {
  $("error").textContent = text;
  $("error").hidden = false;
  $("progress").textContent = "";
}

function render() {
  const q = state.questions[state.index];
  $("question").hidden = false;
  $("progress").textContent = state.plan
    ? `이번 회차 ${state.index + 1} / ${state.questions.length} · 답한 문항 ${state.plan.answered.size}`
    : `${state.index + 1} / ${state.questions.length}`;
  const notice = $("notice");
  const provQ = !q.scorable && MODE === "provisional" && q.provisional_scorable;
  if (q.scorable || provQ) {
    notice.hidden = true;
  } else {
    notice.hidden = false;
    notice.textContent = MODE === "provisional"
      ? "정답 표시가 없어 채점하지 않는 문항입니다."
      : "정답이 아직 검토되지 않아 채점하지 않습니다.";
  }
  $("provTag").hidden = !provQ;
  $("reviewTag").hidden = !(MODE === "provisional" && q.requires_human_review);
  setWords($("passage"), q.passage.text);
  setWords($("stem"), q.stem);
  const box = $("options");
  box.replaceChildren();
  const chosen = state.chosen.get(q.question_id);
  q.options.forEach((o) => {
    const row = el("label", "opt" + (chosen === o.option_id ? " chosen" : ""));
    const input = el("input");
    input.type = "radio";
    input.name = "choice";
    input.value = o.option_id;
    input.checked = chosen === o.option_id;
    input.addEventListener("change", () => {
      state.chosen.set(q.question_id, o.option_id);
      state.results.delete(q.question_id);
      state.analyses.delete(q.question_id);
      render();
    });
    const text = el("span", "text");
    appendWords(text, o.text);
    row.append(input, el("span", "label", o.label), text);
    box.append(row);
  });
  $("prev").disabled = state.index === 0;
  $("next").disabled = state.index === state.questions.length - 1;
  $("check").disabled = chosen === undefined;
  showResult(q);
  renderAnalysis(q);
  renderSummary();
  // the one place with the longer explanation of "잠정 정답" and "AI 분석 · 검토 전" (collapsed by default)
  const r = state.results.get(q.question_id);
  const provShown = provQ || !!(r && r.provisional);
  const aiShown = !$("analysis").hidden;
  $("provHelp").hidden = !(provShown || aiShown);
  $("helpProv").hidden = !provShown;
  $("helpAi").hidden = !aiShown;
  $("helpTitle").textContent = provShown ? (aiShown ? "잠정 정답·AI 분석이란?" : "잠정 정답이란?") : "AI 분석 · 검토 전이란?";
}

function showResult(q) {
  const r = state.results.get(q.question_id);
  const out = $("result");
  out.className = "result";
  if (!r) { out.textContent = ""; return; }
  const right = q.options.find((o) => o.option_id === r.correct_option_id);
  if (!r.scored) {
    out.classList.add("pending");
    out.textContent = "답을 골랐습니다. 정답이 검토되지 않아 채점하지 않습니다.";
  } else if (r.provisional) {
    out.classList.add(r.correct ? "ok" : "bad");
    out.textContent = r.correct ? "잠정 정답과 같습니다." : "잠정 정답과 다릅니다." +
      (right ? ` 잠정 정답: ${right.label}` : "");
  } else if (r.correct) {
    out.classList.add("ok");
    out.textContent = "정답입니다.";
  } else {
    out.classList.add("bad");
    out.textContent = "오답입니다." + (right ? ` 정답: ${right.label}` : "");
  }
}

function explanation(box, title, part) {
  box.append(el("h3", null, title));
  if (!part) { box.append(el("p", "muted", "근거 없음")); return; }
  box.append(el("p", null, shown(part.text)));
  if (part.absence) box.append(el("p", "muted", "부재 판단: 지문에서 찾지 못했다는 판단입니다 (입증 아님)."));
  const ul = el("ul");
  part.evidence.forEach((e) => {
    const li = el("li");
    li.append(el("q", null, shown(e.quote)), document.createTextNode(` — ${where(e)}`));
    ul.append(li);
  });
  box.append(ul);
  if (part.source !== "ai") {
    box.append(el("p", "muted", `출처: 사용자 근거 메모 (${part.author}) · 추론 내용은 독립 검증 전`));
  }
}

function noteForm(box, q, a, kind) {
  const form = el("div", "noteform");
  const reason = el("textarea");
  reason.rows = 3;
  reason.maxLength = 600;
  reason.placeholder = kind === "key" ? "정답 후보가 맞는 이유" : "고른 선택지가 틀린 이유";
  const quotes = el("textarea");
  quotes.rows = 2;
  quotes.placeholder = "근거 문장 (지문·발문·선택지의 문장을 그대로 옮겨 적기, 한 줄에 하나, 최대 3개)";
  form.append(el("label", null, kind === "key" ? "정답 후보 근거 작성" : "고른 오답 근거 작성"), reason, quotes);
  let cat = null;
  if (kind === "chosen") {
    cat = el("select");
    cat.append(new Option("오류 유형 선택", ""));
    a.error_categories.plausible.forEach((c) => cat.append(new Option(c.label, c.code)));
    form.append(cat);
  }
  const save = el("button", null, "근거 저장");
  save.type = "button";
  const msg = el("span", "muted");
  save.addEventListener("click", async () => {
    const part = { reason: reason.value, evidence: quotes.value.split("\n").map((x) => x.trim()).filter(Boolean) };
    const body = { question_id: q.question_id };
    if (kind === "key") body.key = part;
    else body.distractor = Object.assign({ option_id: a.chosen.option_id, category: cat.value }, part);
    save.disabled = true;
    try {
      const res = await fetch("/api/practice/notes", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      const out = await res.json();
      if (!res.ok || out.status !== "ok") throw new Error(out.error ? out.error.code : String(res.status));
      state.analyses.delete(q.question_id);
      await analyse();
      return;
    } catch (e) {
      msg.textContent = " 저장하지 못했습니다: " + e.message;
    } finally {
      save.disabled = false;
    }
  });
  form.append(save, msg);
  box.append(form);
}

function renderAi(box, ai) {
  box.append(el("h3", null, "선택지별 분석"));
  if (ai.state !== "valid") {
    box.append(el("p", "muted", (AI_STATE[ai.state] || ai.state) + (ai.problem ? ` (${ai.problem})` : "")));
    return;
  }
  const head = el("p");
  head.append(el("span", "badge prov", AI_LABEL));
  if (ai.status === "needs_review") head.append(el("span", "badge bad", "검토 필요"));
  box.append(head);
  if (ai.status === "needs_review") {
    const ul = el("ul");
    ai.review_reasons.forEach((r) => ul.append(el("li", null, REVIEW_REASON[r] || r)));
    box.append(el("p", null, "검토 필요 사유:"), ul);
  }
  if (ai.requires_human_review) box.append(el("p", "muted", "자료 검토가 필요한 문항입니다."));
  box.append(el("p", null, `문항 유형: ${KIND[ai.question_kind] || ai.question_kind} · 요구: ${ai.task}`));
  if (ai.observed_features && ai.observed_features.length) {
    box.append(el("p", "muted", "문항 특성: " + ai.observed_features.map((f) => FEATURE[f] || f).join(", ")));
  }
  if (ai.explanations_withheld) {
    box.append(el("p", "muted", "AI 분석이 정답 후보와 맞지 않아 선택지 설명을 숨겼습니다. 정답 후보 확인이 필요합니다."));
    return;
  }
  const list = el("div", "pair");
  ai.options.forEach((o) => {
    const row = el("div", "aiopt" + (o.is_candidate ? " cand" : "") + (o.is_chosen ? " mine" : ""));
    const t = el("div");
    t.append(el("b", null, `${o.label} `), document.createTextNode(shown(o.text)));
    if (o.is_candidate) t.append(el("span", ai.provisional ? "badge prov" : "badge ok", ai.provisional ? PROV_SHORT : "정답"));
    if (o.is_chosen) t.append(el("span", "badge", "내 선택"));
    row.append(t);
    if (!o.analysis) {
      row.append(el("p", "muted", "이 선택지의 분석 없음"));
    } else {
      row.append(el("p", null, `${ASSESSMENT[o.analysis.assessment] || o.analysis.assessment}: ${shown(o.analysis.explanation)}`));
      if (o.analysis.absence) {
        row.append(el("p", "muted", "부재 판단: 지문에서 찾지 못했다는 판단입니다 (입증 아님)."));
      }
      if (o.analysis.evidence.length) {
        const ul = el("ul");
        o.analysis.evidence.forEach((e) => {
          const li = el("li");
          li.append(el("q", null, shown(e.quote)), document.createTextNode(` — ${where(e)}`));
          ul.append(li);
        });
        row.append(ul);
      } else {
        row.append(el("p", "muted", "근거 인용 없음 (판단 근거 불충분)"));
      }
      if (o.analysis.traps.length) {
        row.append(el("p", "muted", "가능한 함정: " + o.analysis.traps.map((x) => x.label).join(", ")));
      }
    }
    list.append(row);
  });
  box.append(list);
}

// The learner's own main reason for this wrong answer (B20). With records on, it is saved to the attempt of this
// session: the choices are the AI's candidates for the chosen option (labelled "AI 후보") and two holds. Choosing is
// optional; a new choice is appended as a new record, earlier choices are kept. Without records nothing is saved.
const reasonCache = new Map();

function reasonSection(box, q, a) {
  const sec = el("div", "reason");
  box.append(sec);
  sec.append(el("h3", null, "이번 오답에서 가장 크게 작용한 이유 (내 선택 · 선택 사항)"));
  const at = state.attempts.get(q.question_id);
  if (!state.records.configured || !at) {
    const self = el("select");
    self.append(new Option("내가 생각하는 이유 (자가 보고, 저장 안 함)", ""));
    a.error_categories.plausible.forEach((c) => self.append(new Option(c.label, c.code)));
    self.value = state.selfReport.get(q.question_id) || "";
    self.addEventListener("change", () => state.selfReport.set(q.question_id, self.value));
    sec.append(self, el("p", "muted", state.records.configured
      ? "이 답은 이번 회차 기록에 없어 저장할 수 없습니다."
      : "풀이 기록 저장이 꺼져 있어 저장되지 않습니다."));
    return;
  }
  const show = (opt) => {
    sec.replaceChildren(sec.firstChild);
    sec.append(el("p", "muted", "고른 이유만 내 오답 이유 통계에 들어갑니다. 고르지 않아도 됩니다."));
    if (!opt.ai_candidates.length) {
      sec.append(el("p", "muted", "AI 유형 후보가 없어 보류 항목만 고를 수 있습니다."));
    }
    const list = el("div", "reasonlist");
    const name = "reason_" + at.attempt_id;
    const add = (code, label) => {
      const lab = el("label");
      const input = el("input");
      input.type = "radio";
      input.name = name;
      input.value = code;
      input.checked = !!(opt.current && opt.current.choice === code);
      lab.append(input, document.createTextNode(" " + label));
      list.append(lab);
    };
    opt.ai_candidates.forEach((c) => add(c.code, `${c.label} (AI 후보)`));
    opt.holds.forEach((h) => add(h.code, `${h.label} (보류, 유형 통계에서 제외)`));
    sec.append(list);
    const save = el("button", null, opt.current ? "선택 바꾸기 (새 기록으로 저장)" : "선택 저장");
    save.type = "button";
    const msg = el("p", "muted", opt.current ? `저장된 내 선택: ${opt.current.label}` +
      (opt.current.is_hold ? " (보류)" : " (통계에 반영)") : "아직 고르지 않았습니다.");
    save.addEventListener("click", async () => {
      const picked = list.querySelector("input:checked");
      if (!picked) { msg.textContent = "이유를 하나 고른 뒤 저장하세요. 고르지 않아도 됩니다."; return; }
      save.disabled = true;
      try {
        const out = await post("/api/practice/records/reason",
          { session_id: at.session_id, attempt_id: at.attempt_id, choice: picked.value });
        opt.current = out.current;
        reasonCache.set(at.attempt_id, opt);
        show(opt);
      } catch (e) {
        msg.textContent = "저장하지 못했습니다: " + e.message;
        save.disabled = false;
      }
    });
    sec.append(save, msg);
  };
  const cached = reasonCache.get(at.attempt_id);
  if (cached) { show(cached); return; }
  sec.append(el("p", "muted", "불러오는 중…"));
  fetch(`/api/practice/records/reason?session_id=${encodeURIComponent(at.session_id)}` +
    `&attempt_id=${encodeURIComponent(at.attempt_id)}`, { cache: "no-store" })
    .then((r) => r.json().then((b) => { if (!r.ok || b.status !== "ok") throw new Error(b.error ? b.error.code : r.status); return b; }))
    .then((opt) => { reasonCache.set(at.attempt_id, opt); show(opt); })
    .catch((e) => { sec.replaceChildren(sec.firstChild, el("p", "muted", "선택지를 불러오지 못했습니다: " + e.message)); });
}

function renderAnalysis(q) {
  const r = state.results.get(q.question_id);
  const scored = !!(r && r.scored);
  const wrong = scored && r.correct === false;
  const a = state.analyses.get(q.question_id);
  $("analyse").hidden = !scored || !!a;
  $("analyse").textContent = wrong ? "오답 분석 보기" : "선택지별 분석 보기";
  const box = $("analysis");
  box.replaceChildren();
  box.hidden = !a;
  if (!a) return;
  if (!a.reasons) {
    const h = el("h2", null, "선택지별 분석");
    if (a.ai.provisional) h.append(el("span", "badge prov", PROV_SHORT));
    box.append(h);
    renderAi(box, a.ai);
    return;
  }
  const prov = a.answer_candidate.provisional;
  const h = el("h2", null, "오답 분석");
  if (prov) h.append(el("span", "badge prov", PROV_SHORT));
  box.append(h);
  const pair = el("div", "pair");
  const chosen = el("div");
  chosen.append(el("b", null, "내가 고른 답: "), document.createTextNode(`${a.chosen.label} ${shown(a.chosen.text)}`));
  const cand = el("div");
  // a.answer_candidate.label_text is the server's long label; the page shows the short one (details in #provHelp)
  cand.append(el("b", prov ? "prov" : null, prov ? `${PROV_SHORT}: ` : "정답: "),
    document.createTextNode(`${a.answer_candidate.label} ${shown(a.answer_candidate.text)}`));
  if (!prov) cand.append(el("span", "badge ok", "검증된 정답"));
  pair.append(chosen, cand);
  box.append(pair);
  explanation(box, "고른 답이 맞지 않는 근거", a.reasons.chosen_is_wrong_because);
  explanation(box, prov ? "잠정 정답이 맞는 근거" : "정답이 맞는 근거", a.reasons.candidate_is_right_because);
  if (a.reasons.missing.length) {
    box.append(el("p", "muted", "설명 근거 추가 필요: 자료에 해설이 없습니다. 필요한 근거 — " +
      a.reasons.missing.map((m) => MISSING[m] || m).join(" / ")));
    if (a.note.state !== "valid" && a.note.state !== "absent") box.append(el("p", "muted", NOTE_STATE[a.note.state] || a.note.state));
    if (a.note.state !== "not_configured") {
      const d = el("details");
      d.append(el("summary", null, "직접 근거 메모 쓰기 (선택)"));
      if (a.reasons.missing.includes("key_reason_with_quote")) noteForm(d, q, a, "key");
      if (a.reasons.missing.includes("chosen_option_reason_with_quote")) noteForm(d, q, a, "chosen");
      box.append(d);
    }
  }
  box.append(el("h3", null, "오류 유형"));
  const asg = a.error_categories.assigned;
  const traps = a.error_categories.ai_traps || [];
  if (traps.length) {
    box.append(el("p", null, "가능한 함정(AI): " + traps.map((x) => x.label).join(", ")));
  } else {
    box.append(el("p", null, asg ? `근거 메모의 오류 유형: ${asg.label} (확정 진단 아님)` :
      "배정된 오류 유형 없음 (근거 자료가 없음)"));
  }
  reasonSection(box, q, a);
  const more = el("details");
  more.append(el("summary", null, a.evidence.sufficient ? "근거 상태: 근거 있음 · 사람 검토 전" : "근거 상태: 추가 검토 필요"));
  const ev = el("ul");
  a.evidence.reasons.forEach((code) => ev.append(el("li", null, evidenceText(code))));
  const ul = el("ul");
  a.error_categories.plausible.forEach((c) => ul.append(el("li", null, c.label)));
  more.append(ev, el("p", "muted", "이 문항 유형에서 가능한 오류 유형 후보:"), ul,
    el("p", "muted", "제외: " + a.error_categories.excluded
      .map((c) => `${c.label}(${EXCLUDE_REASON[c.reason] || c.reason})`).join(", ")));
  box.append(more);
  renderAi(box, a.ai);
}

async function analyse() {
  const q = state.questions[state.index];
  const option = state.chosen.get(q.question_id);
  const r = state.results.get(q.question_id);
  const url = r && r.scored && r.correct === false ? "/api/practice/analysis" : "/api/practice/explanation";
  $("analyse").disabled = true;
  try {
    const res = await fetch(url, {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question_id: q.question_id, option_id: option, mode: MODE }),
    });
    const body = await res.json();
    if (!res.ok || body.status !== "ok") throw new Error(body.error ? body.error.code : String(res.status));
    state.analyses.set(q.question_id, body);
  } catch (e) {
    $("result").textContent += " (분석을 불러오지 못했습니다: " + e.message + ")";
  } finally {
    $("analyse").disabled = false;
  }
  render();
}

function renderSummary() {
  const answered = state.chosen.size;
  const all = [...state.results.values()];
  const scored = all.filter((r) => r.scored && !r.provisional);
  const correct = scored.filter((r) => r.correct).length;
  const prov = all.filter((r) => r.scored && r.provisional);
  const provSame = prov.filter((r) => r.correct).length;
  const s = $("summary");
  s.hidden = answered === 0;
  s.textContent = `답한 문항 ${answered}개 · 검증된 정답 ${scored.length}문항 중 정답 ${correct}개` +
    (MODE === "provisional" ? ` · 잠정 정답 ${prov.length}문항 중 같음 ${provSame}개 (따로 셈)` : "");
}

async function check() {
  const q = state.questions[state.index];
  const option = state.chosen.get(q.question_id);
  if (option === undefined) return;
  $("check").disabled = true;
  try {
    const res = await fetch("/api/practice/check", {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question_id: q.question_id, option_id: option, mode: MODE }),
    });
    const body = await res.json();
    if (!res.ok || body.status !== "ok") throw new Error(body.error ? body.error.code : String(res.status));
    state.results.set(q.question_id, body);
    if (body.scored) await saveRecord(q, option);
  } catch (e) {
    $("result").className = "result bad";
    $("result").textContent = "확인하지 못했습니다: " + e.message;
    $("check").disabled = false;
    return;
  }
  render();
}

async function post(url, data) {
  const res = await fetch(url, {
    method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  });
  const body = await res.json();
  if (!res.ok || body.status !== "ok") throw new Error(body.error ? body.error.code : String(res.status));
  return body;
}

// Practice records (TEPS_PRACTICE_RECORDS): a session (회차) starts at the first scored check of this page; each
// scored check is then saved (the server recomputes the result). Failures are shown and never block practice.
async function saveRecord(q, option) {
  const r = state.records;
  if (!r.configured) return;
  try {
    if (!r.sessionId) r.sessionId = (await post("/api/practice/records/session", { mode: MODE })).session_id;
    const rec = await post("/api/practice/records/attempt",
      { session_id: r.sessionId, question_id: q.question_id, option_id: option, mode: MODE });
    state.attempts.set(q.question_id, { session_id: r.sessionId, attempt_id: rec.attempt_id });
    r.saved += 1;
    if (state.plan) state.plan.answered.add(q.question_id);
    $("records").textContent = state.plan
      ? `풀이 기록 저장 중 · 이번 회차 ${state.plan.answered.size} / ${state.questions.length}문항 답함` +
        (state.plan.answered.size === state.questions.length ? " · 이 회차의 문항을 모두 풀었습니다" : "")
      : `풀이 기록 저장 중 · 이번 회차 ${r.saved}개 기록됨`;
  } catch (e) {
    $("records").textContent = "풀이 기록을 저장하지 못했습니다: " + e.message;
  }
}

function move(step) {
  const n = state.index + step;
  if (n < 0 || n >= state.questions.length) return;
  state.index = n;
  render();
  window.scrollTo(0, 0);
}

// A new planned session (B19): the server draws `count` random questions that were never answered in any recorded
// session, fixes their order, and the page reopens on /practice?session=<id> so a reload keeps the same questions.
// It never adds already-answered questions; when none are left it says so and offers the other ways to practise.
async function showStartPanel() {
  const panel = $("startPanel");
  panel.hidden = false;
  $("progress").textContent = "";
  let opt;
  try {
    const res = await fetch("/api/practice/records/options?mode=" + MODE, { cache: "no-store" });
    opt = await res.json();
    if (!res.ok || opt.status !== "ok") throw new Error(opt.error ? opt.error.code : String(res.status));
  } catch (e) {
    $("startInfo").textContent = "새 회차 정보를 불러오지 못했습니다: " + e.message;
    $("startForm").hidden = true;
    return;
  }
  $("allLink").setAttribute("href", `/practice?mode=${MODE}&all=1`);
  $("startInfo").textContent = `아직 풀지 않은 문항 ${opt.remaining}개 (채점할 수 있는 문항 ${opt.scorable}개, ` +
    `푼 문항 ${opt.attempted}개)`;
  if (opt.remaining === 0) {
    $("startForm").hidden = true;
    $("startDone").hidden = false;
    return;
  }
  const sel = $("count");
  sel.replaceChildren();
  const sizes = (opt.remaining <= 5 ? [1, 2, 3, 4] : [5, 10, 20, 30, 50]).filter((n) => n < opt.remaining);
  sizes.forEach((n) => sel.append(new Option(`${n}문항`, String(n))));
  sel.append(new Option(`남은 문항 전부 (${opt.remaining}문항)`, String(opt.remaining)));
  sel.value = String(sizes.includes(10) ? 10 : opt.remaining);
  $("start").addEventListener("click", async () => {
    $("start").disabled = true;
    try {
      const body = await post("/api/practice/records/session", { mode: MODE, count: Number(sel.value) });
      window.location.href = `/practice?mode=${MODE}&session=${encodeURIComponent(body.session_id)}`;
    } catch (e) {
      $("startInfo").textContent = "회차를 시작하지 못했습니다: " + e.message;
      $("start").disabled = false;
    }
  });
}

async function loadPlan(all) {
  const sid = PARAMS.get("session");
  const res = await fetch("/api/practice/records/sessions/" + encodeURIComponent(sid) + "/plan", { cache: "no-store" });
  const plan = await res.json();
  if (!res.ok || plan.status !== "ok") throw new Error(plan.error ? plan.error.code : String(res.status));
  if (plan.mode !== MODE) {
    window.location.replace(`/practice?mode=${plan.mode}&session=${encodeURIComponent(sid)}`);
    return null;
  }
  const byId = new Map(all.map((q) => [q.question_id, q]));
  state.plan = { id: sid, answered: new Set(plan.answered) };
  if (plan.origin) {
    $("sessionKind").hidden = false;
    $("sessionKind").textContent = `오답 재연습 회차 · ${plan.origin.ordinal || "?"}회차에서 틀린 문항 ` +
      "(새 기록으로 저장)";
  }
  state.records.sessionId = sid;
  const qs = plan.question_ids.filter((id) => byId.has(id)).map((id) => byId.get(id));
  // restore this session's answers (latest per question) so results, analyses and saved reasons survive a reload
  for (const q of qs) {
    const last = plan.last_attempts[q.question_id];
    if (!last) continue;
    state.chosen.set(q.question_id, last.chosen_option_id);
    state.attempts.set(q.question_id, { session_id: sid, attempt_id: last.attempt_id });
    try {
      state.results.set(q.question_id, await post("/api/practice/check",
        { question_id: q.question_id, option_id: last.chosen_option_id, mode: MODE }));
    } catch (e) { /* the result is shown again after the next check */ }
  }
  const first = qs.findIndex((q) => !state.plan.answered.has(q.question_id));
  state.index = first >= 0 ? first : 0;
  $("records").textContent = `풀이 기록 저장 중 · 이번 회차 ${plan.answered.length} / ${qs.length}문항 답함` +
    (plan.question_ids.length < plan.requested
      ? ` (요청 ${plan.requested}문항, 남은 미풀이 문항이 ${plan.question_ids.length}개뿐이라 그만큼만 출제)` : "");
  return qs;
}

// Vocabulary (B21; B24 tap): the learner types or taps a word (at most 4 words) and saves it with an optional own note and
// the current question id as its source. No meaning, part of speech or example is generated, and no question text is
// sent: only the word, the note and the question id.
const VOCAB_RESULT = {
  added: "단어장에 추가했습니다.",
  exists: "이미 단어장에 있는 단어입니다 (메모·상태는 그대로).",
  exists_ref_added: "이미 있는 단어입니다. 이 문항을 출처로 추가했습니다 (메모·상태는 그대로).",
};
const VOCAB_ERROR = {
  not_configured: "단어장 저장 위치가 없어 저장하지 않았습니다.",
  records_location_invalid: "단어장 저장 위치가 안전하지 않아 저장하지 않았습니다.",
  word_invalid: "영어 단어나 짧은 구(4단어, 40자까지)만 저장할 수 있습니다.",
  note_invalid: "메모는 300자까지 쓸 수 있습니다.",
};

// B24: question text is rendered as plain text nodes with each English word in its own span (still textContent only),
// so a tap picks exactly one word. Nothing but that word is put in the field; the sentence is never copied.
const WORD = /[A-Za-z]+(?:['\u2019.\-][A-Za-z]+)*/g;

function appendWords(node, text) {
  String(text).split(BLANK_MARK).forEach((part, i) => {
    if (i > 0) node.append(el("span", "blank", BLANK_SHOWN));    // display only (B25)
    appendWordRun(node, part);
  });
}

function appendWordRun(node, s) {
  let last = 0;
  for (const m of s.matchAll(WORD)) {
    if (m.index > last) node.append(document.createTextNode(s.slice(last, m.index)));
    node.append(el("span", "w", m[0]));
    last = m.index + m[0].length;
  }
  if (last < s.length) node.append(document.createTextNode(s.slice(last)));
}

function setWords(node, text) {
  node.replaceChildren();
  appendWords(node, text);
}

function pickWord(span) {
  const word = span.textContent.replace(/\u2019/g, "'");
  if (!word || word.length > 40) return;
  document.querySelectorAll(".w.picked").forEach((x) => x.classList.remove("picked"));
  span.classList.add("picked");
  $("vocabWord").value = word;
  $("vocabMsg").textContent = `"${word}"를 골랐습니다. 메모를 쓰고(선택) 단어장에 추가를 누르세요.`;
}

function onWordTap(e) {
  const span = e.target instanceof Element ? e.target.closest(".w") : null;
  if (!span) return;
  const inOptions = !!span.closest("#options");
  if (inOptions && !$("pickInOptions").checked) return;   // a tap on an option chooses it, as before
  if (inOptions) e.preventDefault();                       // picking mode: the tap does not change the answer
  pickWord(span);
}

// B24: copy protection for the question area. Selection, long-press menu and dragging are switched off by CSS and
// here; copy and cut are cancelled whenever they start in, or the selection touches, a protected element. Form
// fields (word, note, reason) keep normal editing.
const PROTECTED = ".protect";

function editable(t) {
  return t instanceof Element && !!t.closest("input, textarea, select");
}

function inProtected(t) {
  const e = t && (t.nodeType === 1 ? t : t.parentElement);
  return !!(e && e.closest(PROTECTED)) && !editable(e);
}

function selectionTouchesProtected() {
  const sel = window.getSelection ? window.getSelection() : null;
  if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return false;
  const areas = [...document.querySelectorAll(PROTECTED)];
  for (let i = 0; i < sel.rangeCount; i++) {
    const r = sel.getRangeAt(i);
    if (areas.some((p) => r.intersectsNode(p))) return true;
  }
  return false;
}

function blockCopy(e) {
  if (editable(e.target) && !selectionTouchesProtected()) return;
  if (!inProtected(e.target) && !selectionTouchesProtected()) return;
  e.preventDefault();
  if (e.clipboardData) e.clipboardData.setData("text/plain", "");
  const sel = window.getSelection ? window.getSelection() : null;
  if (sel) sel.removeAllRanges();
  $("vocabMsg").textContent = "문항 텍스트는 복사할 수 없습니다. 단어는 탭해서 고르거나 직접 입력하세요.";
}

function blockIfProtected(e) {
  if (inProtected(e.target)) e.preventDefault();
}

function protectQuestionText() {
  ["copy", "cut"].forEach((t) => document.addEventListener(t, blockCopy, true));
  ["contextmenu", "selectstart", "dragstart"].forEach((t) => document.addEventListener(t, blockIfProtected, true));
}


async function addVocab() {
  const q = state.questions[state.index];
  const word = $("vocabWord").value;
  if (!word.trim()) { $("vocabMsg").textContent = "저장할 단어를 입력하거나 지문의 단어를 탭하세요."; return; }
  $("vocabAdd").disabled = true;
  try {
    const out = await post("/api/vocabulary/add", { word, note: $("vocabNote").value, question_id: q ? q.question_id : null });
    $("vocabMsg").textContent = (VOCAB_RESULT[out.result] || out.result) +
      (out.note_ignored ? " 새로 쓴 메모는 저장하지 않았습니다. 단어장 화면에서 고치세요." : "");
    $("vocabWord").value = "";
    $("vocabNote").value = "";
    document.querySelectorAll(".w.picked").forEach((x) => x.classList.remove("picked"));
  } catch (e) {
    $("vocabMsg").textContent = VOCAB_ERROR[e.message] || "저장하지 못했습니다: " + e.message;
  } finally {
    $("vocabAdd").disabled = false;
  }
}

async function start() {
  $("vocabAdd").addEventListener("click", addVocab);
  protectQuestionText();
  $("question").addEventListener("click", onWordTap, true);
  $("pickInOptions").addEventListener("change", () => $("options").classList.toggle("pick", $("pickInOptions").checked));
  $("prev").addEventListener("click", () => move(-1));
  $("next").addEventListener("click", () => move(1));
  $("check").addEventListener("click", check);
  $("analyse").addEventListener("click", analyse);
  if (MODE === "provisional") {
    $("modeName").textContent = "잠정 정답으로 채점 (검증된 정답은 그대로)";
    $("modeLink").textContent = "검증된 정답만 채점하기";
    $("modeLink").setAttribute("href", "/practice");
  }
  try {
    const st = await (await fetch("/api/practice/records/status", { cache: "no-store" })).json();
    state.records.configured = !!st.configured;
  } catch (e) {
    state.records.configured = false;
  }
  $("records").textContent = state.records.configured
    ? "풀이 기록 저장 중"
    : "풀이 기록 저장 꺼짐";
  if (!state.records.configured) {
    $("vocabAdd").disabled = true;
    $("vocabMsg").textContent = "단어장 저장 위치가 없어 단어를 저장할 수 없습니다.";
  }
  try {
    const res = await fetch("/api/practice/questions?mode=" + MODE, { cache: "no-store" });
    const body = await res.json();
    if (!res.ok || body.status !== "ok") {
      const code = body.error ? body.error.code : String(res.status);
      showError(code === "settings_missing"
        ? "연습할 문항 위치가 설정되지 않았습니다. (TEPS_PRACTICE_DOCX_ROOT, TEPS_PRACTICE_SOURCE_ID)"
        : code === "no_staging" ? "저장된 문항이 없습니다." : "문항을 불러오지 못했습니다: " + code);
      return;
    }
    if (state.records.configured && PARAMS.get("session")) {
      const qs = await loadPlan(body.questions);
      if (!qs) return;
      state.questions = qs;
      render();
      return;
    }
    if (state.records.configured && !PARAMS.get("q") && PARAMS.get("all") !== "1") {
      await showStartPanel();
      return;
    }
    state.questions = body.questions;
    const want = PARAMS.get("q");
    const at = want ? state.questions.findIndex((x) => x.question_id === want) : -1;
    if (at >= 0) state.index = at;
    render();
  } catch (e) {
    showError(e && e.message && e.message !== "Failed to fetch" ? "회차를 불러오지 못했습니다: " + e.message
      : "서버에 연결하지 못했습니다.");
  }
}

start();
