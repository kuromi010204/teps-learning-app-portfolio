"""B24/B25: copy protection of question text, word tap for the vocabulary, no screen-capture claim and the display-only
blank on the practice page. Static checks of frontend/practice (no browser, no data)."""

from __future__ import annotations

import re
from pathlib import Path

FRONT = Path(__file__).resolve().parents[1] / "frontend" / "practice"
HTML = (FRONT / "index.html").read_text(encoding="utf-8")
JS = (FRONT / "app.js").read_text(encoding="utf-8")


def _tag(id_):
    m = re.search(r'<[a-z]+[^>]*id="%s"[^>]*>' % id_, HTML)
    assert m, id_
    return m.group(0)


def test_question_text_areas_are_protected():
    for id_ in ("passage", "stem", "options", "analysis"):
        assert re.search(r'class="[^"]*\bprotect\b', _tag(id_)), id_
    css = re.search(r"\.protect \{([^}]*)\}", HTML).group(1)
    assert "user-select:none" in css and "-webkit-user-select:none" in css and "-webkit-touch-callout:none" in css
    # form fields inside a protected area stay editable
    assert re.search(r"\.protect input, \.protect textarea, \.protect select \{[^}]*user-select:text", HTML)


def test_copy_cut_menu_select_drag_are_cancelled():
    for ev in ("copy", "cut"):
        assert f'"{ev}"' in re.search(r'\[("copy", "cut")\]\.forEach', JS).group(0)
    assert '["contextmenu", "selectstart", "dragstart"].forEach' in JS
    assert "e.preventDefault();" in JS and 'clipboardData.setData("text/plain", "")' in JS
    assert "removeAllRanges()" in JS and "intersectsNode" in JS
    # the old drag-selection route is gone
    assert "pickSelection" not in JS and '"mouseup"' not in JS


def test_word_tap_puts_only_that_word_in_the_field():
    assert 'el("span", "w", m[0])' in JS                      # one span per word, textContent only
    assert '$("vocabWord").value = word;' in JS
    assert 'addEventListener("click", onWordTap, true)' in JS
    assert 'id="pickInOptions"' in HTML and '$("pickInOptions").checked' in JS
    assert "지문의 단어를 탭하거나 직접 입력" in HTML
    # the vocabulary request still carries only word, note and question id
    body = re.search(r'post\("/api/vocabulary/add", \{([^}]*)\}', JS).group(1)
    assert [k.split(":")[0].strip() for k in body.split(",")] == ["word", "note", "question_id"]


def test_no_screen_capture_claim_in_the_windows_page():
    """B25: the Android plan was dropped; an ordinary browser cannot block screenshots, so the page makes no claim."""
    for text in (HTML, JS):
        for word in ("screenGuard", "TepsAndroid", "화면 보호", "캡처", "FLAG_SECURE"):
            assert word not in text, word


def test_blank_marker_is_shown_as_underscores_only_on_screen():
    assert 'const BLANK_MARK = "[[BLANK]]"' in JS and 'const BLANK_SHOWN = "________"' in JS
    assert 'el("span", "blank", BLANK_SHOWN)' in JS and "split(BLANK_MARK).join(BLANK_SHOWN)" in JS
    # requests send ids and option ids only; the marker is never rewritten in anything sent back
    for body in re.findall(r"body: JSON\.stringify\(([^)]*)\)", JS):
        assert "shown(" not in body and "BLANK" not in body


def test_page_stays_text_only_and_storage_free():
    assert re.findall(r"<script[^>]*>", HTML) == ['<script src="/practice/app.js">']
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                      "localStorage", "sessionStorage", "navigator.clipboard"):
        assert forbidden not in JS, forbidden
