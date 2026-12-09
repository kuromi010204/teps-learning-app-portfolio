"""Synthetic helpers for the S3 (docx_normalize) tests.

Every word is invented (no real directive wording, no real passage). Profiles are test-only: they say nothing
about any real class. Packages are built in memory and written below a test's `tmp_path` only.
"""

from __future__ import annotations

import json
from pathlib import Path

from pipeline.docx_normalize import normalize_groups, profile_from_bytes
from pipeline.docx_structure import build_structure, config_from_bytes
from tests import docx_structure_synth as T
from tests import docx_synth as S

SOURCE_ID = "src_synthetic_docx_s3"
CLASSES = T.CLASSES
# Test-only profile: class index -> (blank, options). Uses every value at least once.
PROFILE = {1: ("one", "own"), 2: ("none", "from_passage_labels"), 3: ("one", "own"),
           5: ("none", "own_checked_against_labels")}


def profile_dict(**over) -> dict:
    classes = []
    for i, c in enumerate(CLASSES):
        b, o = PROFILE.get(i, ("none", "own"))
        classes.append({"directive_class": c, "blank": b, "options": o})
    d = {"schema": "teps-docx-class-profile/1", "classes": classes}
    d.update(over)
    return d


def profile_bytes(obj=None) -> bytes:
    return json.dumps(profile_dict() if obj is None else obj).encode("utf-8")


def profile():
    return profile_from_bytes(profile_bytes())


def para(*texts: str) -> str:
    """A paragraph from raw text pieces; a piece starting with '<' is inserted as XML (e.g. a `&#13;` w:t)."""
    return S.p(*[x if x.startswith("<") else S.r(x) for x in texts])


def xml_t(xml_text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{xml_text}</w:t></w:r>'


def opt(i: int, text: str = "", *, mark: bool = False, raw: str | None = None) -> str:
    """Option paragraph: '(x) text' (label-only when text == ''); `raw` replaces the whole run text."""
    runs = []
    if mark:
        runs.append(S.r("<w:tab/>"))
    body = raw if raw is not None else (f"({'abcd'[i]}) {text}" if text else f"({'abcd'[i]})")
    runs.append(S.r(body))
    return S.p(*runs)


def opts(texts=("alpha one", "bravo two", "cobble three", "dorrin four"), answer: int = 1) -> str:
    return "".join(opt(i, t, mark=(i == answer)) for i, t in enumerate(texts))


def run(tmp_path: Path, body: str, prof=None, **pkg_kw):
    pd = T.parsed(tmp_path, body, **pkg_kw)
    sd = build_structure(pd, config_from_bytes(T.config_bytes()))
    return pd, sd, normalize_groups(pd, sd, prof or profile(), SOURCE_ID)
