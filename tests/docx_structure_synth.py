"""Synthetic groups, options and directive configurations for the S2 structure tests.

Every word here is invented (no real directive wording). Option labels are generated from LETTERS at run time,
so this file holds no literal option-block text. Packages are built in memory with tests/docx_synth.py and
written below a test's `tmp_path` only; configurations likewise.
"""

from __future__ import annotations

import json
from pathlib import Path

from pipeline.docx_package import open_package
from pipeline.docx_parser import parse_package
from tests import docx_synth as S

SCHEMA_FILE = Path(__file__).resolve().parents[1] / "schemas" / "staging_record.2.3.schema.json"
CLASSES = tuple(json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
                ["$defs"]["docxSourceRef"]["properties"]["directive_class"]["enum"])
LETTERS = "abcd"
# Invented words: one lead word per class (the group start pattern accepts all of them) and one key word.
LEAD = ("Zibble", "Quorf", "Vantle", "Glonk", "Brimp", "Snarv")
KEY = ("plinth", "morrow", "quazzle", "drumble", "fennix", "talwort")
PATTERN = r"^[0-9]+\. (?:" + "|".join(LEAD) + r")\b"
# A test-only stem setting. It says nothing about any real class; it only has to contain both values.
STEM = (True, False, False, False, True, False)
MARK_INDENT = 720


def config_dict(**over) -> dict:
    classes = [{"directive_class": c, "stem": STEM[i], "match": {"all_of": [LEAD[i], KEY[i]]}}
               for i, c in enumerate(CLASSES)]
    d = {"schema": "teps-docx-directive-config/2", "group_start": {"pattern": PATTERN}, "classes": classes}
    d.update(over)
    return d


def config_bytes(obj=None, *, indent=None) -> bytes:
    return json.dumps(config_dict() if obj is None else obj, indent=indent).encode("utf-8")


def write_config(tmp_path: Path, obj=None, name: str = "synthetic_config.json", *, raw: bytes | None = None,
                 indent=None) -> Path:
    path = Path(tmp_path) / name
    path.write_bytes(config_bytes(obj, indent=indent) if raw is None else raw)
    return path


# --------------------------------------------------------------------------------------------- paragraphs (XML)

def directive(cls: int, number: int = 1, extra: str = "") -> str:
    """A directive paragraph for class index `cls` (matches the pattern and exactly that class)."""
    return S.p(f"{number}. {LEAD[cls]} the {KEY[cls]} carefully{extra}.")


def unmatched_directive(number: int = 1) -> str:
    """Matches the group start pattern but no class (lead word without its key word)."""
    return S.p(f"{number}. {LEAD[0]} the nothing at all.")


def ambiguous_directive(number: int = 1) -> str:
    """Matches the pattern and two classes."""
    return S.p(f"{number}. {LEAD[0]} {KEY[0]} and {LEAD[1]} {KEY[1]}.")


def passage(text: str = "Synthetic passage sentence.") -> str:
    return S.p(text)


def stem(text: str = "What does the synthetic text say?", label: str = "Q: ") -> str:
    return S.p(label + text)


def number(n: int) -> str:
    return S.p(f"{n}.")


def empty() -> str:
    return "<w:p/>"


def option(i: int, text: str = "invented choice", *, mark: str | None = None, label: str | None = None,
           sep: str = " ") -> str:
    """One option paragraph. mark: None, "tab", "indent" or "both"."""
    lab = f"({LETTERS[i] if label is None else label})"
    runs = [S.r(" ")]
    if mark in ("tab", "both"):
        runs.append(S.r("<w:tab/>"))
    runs.append(S.r(f"{lab}{sep}{text} {i}"))
    ppr = f'<w:ind w:firstLine="{MARK_INDENT}"/>' if mark in ("indent", "both") else ""
    return S.p(*runs, ppr=ppr)


def options(answer: int | None = 0, kind: str = "tab", count: int = 4, labels: str | None = None) -> str:
    out = []
    for i in range(count):
        lab = None if labels is None else labels[i]
        out.append(option(i % 4, mark=kind if i == answer else None, label=lab))
    return "".join(out)


def group(cls: int, *, number_: int = 1, passages: int = 1, with_stem: bool | None = None,
          answer: int = 0, kind: str = "tab") -> str:
    """A well-formed one-question group for class `cls` (stem when the test configuration says so)."""
    use_stem = STEM[cls] if with_stem is None else with_stem
    body = directive(cls, number_) + "".join(passage(f"Passage {k} of group.") for k in range(passages))
    if use_stem:
        body += stem()
    return body + options(answer, kind)


# ------------------------------------------------------------------------------------------------- packages

_n = [0]


def parsed(tmp_path: Path, body: str, **pkg_kw):
    _n[0] += 1
    path = S.write(tmp_path, S.package(S.document(body), **pkg_kw), f"s2_{_n[0]}.docx")
    return parse_package(open_package(path))
