"""DOCX parser S1: package safety (parser specification rev. 4, §4.2, K-1…K-14).

Synthetic packages only (tests/docx_synth.py), built in memory and written below tmp_path. Every limit boundary is
computed from DEFAULT_LIMITS (or from a smaller PackageLimits built with dataclasses.replace); no limit value is
written as a literal here.
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import math
import os
import stat
import struct
import sys
import threading
import traceback
import types
import zlib
from pathlib import Path

import pytest

import pipeline.docx_package as dp
from pipeline.docx_package import DEFAULT_LIMITS, DocxBlockError, PackageLimits, open_package
from tests import docx_synth as S

CANARY = "CanaryPhraseQx"
REPO = Path(__file__).resolve().parents[1]


def _open(tmp_path, data: bytes, **kw):
    return open_package(S.write(tmp_path, data), **kw)


def _code(tmp_path, data: bytes, **kw) -> str:
    with pytest.raises(DocxBlockError) as ei:
        _open(tmp_path, data, **kw)
    _assert_clean(ei.value, tmp_path)
    return ei.value.full_code


def _assert_clean(exc: BaseException, tmp_path=None) -> None:
    """No document text and no path in the message or the traceback (spec §4.2.4 step 6, §8.4)."""
    text = str(exc) + repr(exc) + "".join(traceback.format_exception(exc))
    assert CANARY not in text
    if tmp_path is not None:
        assert str(tmp_path) not in text


def _limits(**kw) -> PackageLimits:
    return dataclasses.replace(DEFAULT_LIMITS, **kw)


def _doc() -> bytes:
    return S.document(S.p(f"Invented line with {CANARY}."))


def _snapshot(*roots: Path) -> dict:
    snap = {}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".pytest_cache", ".git")]
            for f in filenames:
                fp = Path(dirpath) / f
                st = fp.stat()
                snap[str(fp)] = (st.st_size, st.st_mtime_ns)
    return snap


# --------------------------------------------------------------------------------------------- constants

def test_default_limits_are_the_confirmed_values():
    """§4.2.0 (PU-13): the constants are the single source of the boundaries."""
    mib = 1024 * 1024
    assert DEFAULT_LIMITS == PackageLimits(max_input_bytes=16 * mib, max_total_uncompressed=64 * mib,
                                           max_member_uncompressed=32 * mib, ratio_threshold_bytes=1 * mib,
                                           max_ratio=100, max_members=1000, max_small_xml_bytes=1 * mib,
                                           max_xml_depth=256)
    with pytest.raises(dataclasses.FrozenInstanceError):
        DEFAULT_LIMITS.max_ratio = 1  # type: ignore[misc]


# ------------------------------------------------------------------------------------------- good packages

def test_good_package_opens(tmp_path):
    data = S.package(_doc())
    pkg = _open(tmp_path, data)
    assert pkg.source_sha256 == hashlib.sha256(data).hexdigest()
    assert pkg.byte_size == len(data)
    assert pkg.main_part_name == "word/document.xml"
    assert pkg.member_names == ("[Content_Types].xml", "_rels/.rels", "word/document.xml")
    assert pkg.document_xml == _doc()
    assert pkg.document_root.tag == "{%s}document" % S.W_NS


def test_main_part_found_through_relationships_at_a_non_standard_path(tmp_path):
    pkg = _open(tmp_path, S.package(_doc(), main="content/main.xml"))
    assert pkg.main_part_name == "content/main.xml"


def test_stored_members_are_accepted(tmp_path):
    ents = S.package_entries(_doc())
    for e in ents:
        e.method = 0
    assert _open(tmp_path, S.zip_bytes(ents)).main_part_name == "word/document.xml"


# --------------------------------------------------------------------------------------------- K-1 / K-2

def test_k2_small_limit_boundary(tmp_path):
    data = S.package(_doc())
    assert _open(tmp_path, data, limits=_limits(max_input_bytes=len(data)))
    assert _code(tmp_path, data, limits=_limits(max_input_bytes=len(data) - 1)) == "package_invalid:file_too_large"


def test_k2_real_limit_exact_size_passes_size_check(tmp_path):
    path = tmp_path / "exact.docx"
    with open(path, "wb") as f:
        f.truncate(DEFAULT_LIMITS.max_input_bytes)          # zero bytes: K-2 passes, the ZIP check refuses it
    with pytest.raises(DocxBlockError) as ei:
        open_package(path)
    assert ei.value.full_code != "package_invalid:file_too_large"
    assert ei.value.full_code == "package_invalid:zip_structure:prefix"


def test_k2_real_limit_plus_one_is_refused(tmp_path):
    path = tmp_path / "big.docx"
    with open(path, "wb") as f:
        f.truncate(DEFAULT_LIMITS.max_input_bytes + 1)
    with pytest.raises(DocxBlockError) as ei:
        open_package(path)
    assert ei.value.full_code == "package_invalid:file_too_large"


def test_k1_directory_and_missing_file(tmp_path):
    with pytest.raises(DocxBlockError) as ei:
        open_package(tmp_path)
    assert ei.value.full_code == "package_invalid:input:not_regular_file"
    with pytest.raises(DocxBlockError) as ei:
        open_package(tmp_path / "missing.docx")
    assert ei.value.full_code == "package_invalid:input:not_regular_file"
    _assert_clean(ei.value, tmp_path)


def _symlink_or_skip(target: Path, link: Path, *, is_dir: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f"creating symlinks is not permitted here ({type(e).__name__}); "
                    "on Windows this needs Developer Mode or administrator rights")


@pytest.mark.parametrize("kind", ["file", "directory", "broken"])
def test_k1_symlinks_are_refused(tmp_path, kind):
    real = S.write(tmp_path, S.package(_doc()), "real.docx")
    link = tmp_path / "link.docx"
    if kind == "file":
        _symlink_or_skip(real, link)
    elif kind == "directory":
        _symlink_or_skip(tmp_path, link, is_dir=True)
    else:
        _symlink_or_skip(tmp_path / "does-not-exist.docx", link)
    with pytest.raises(DocxBlockError) as ei:
        open_package(link)
    assert ei.value.full_code in ("package_invalid:input:symlink", "package_invalid:input:reparse_point")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs exist only on POSIX systems")
def test_k1_fifo_is_refused_without_blocking(tmp_path):
    fifo = tmp_path / "pipe.docx"
    os.mkfifo(fifo)
    result = {}

    def target():
        try:
            open_package(fifo)
        except DocxBlockError as e:
            result["code"] = e.full_code

    th = threading.Thread(target=target, daemon=True)
    th.start()
    th.join(timeout=10)
    assert not th.is_alive(), "opening a FIFO must not block"
    assert result["code"] == "package_invalid:input:not_regular_file"


@pytest.mark.skipif(sys.platform == "win32" or not os.path.exists("/dev/null"),
                    reason="no /dev/null device on this system")
def test_k1_device_is_refused():
    with pytest.raises(DocxBlockError) as ei:
        open_package("/dev/null")
    assert ei.value.full_code == "package_invalid:input:not_regular_file"


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions exist only on Windows")
def test_k1_windows_junction_is_refused(tmp_path):
    import _winapi
    target = tmp_path / "target_dir"
    target.mkdir()
    link = tmp_path / "junction"
    try:
        _winapi.CreateJunction(str(target), str(link))
    except OSError as e:
        pytest.skip(f"cannot create a junction here ({type(e).__name__})")
    with pytest.raises(DocxBlockError) as ei:
        open_package(link)
    assert ei.value.full_code in ("package_invalid:input:reparse_point", "package_invalid:input:symlink",
                                  "package_invalid:input:not_regular_file")


def test_k1_reparse_attribute_is_refused(tmp_path, monkeypatch):
    """Windows reparse points (links, junctions, cloud placeholders) are refused by the attribute bit; emulated
    with an lstat result that carries the bit, so the rule is tested on every platform."""
    path = S.write(tmp_path, S.package(_doc()))
    real = os.lstat(path)
    fake = types.SimpleNamespace(st_mode=real.st_mode, st_dev=real.st_dev, st_ino=real.st_ino,
                                 st_file_attributes=dp.FILE_ATTRIBUTE_REPARSE_POINT)
    monkeypatch.setattr(dp.os, "lstat", lambda p: fake)
    with pytest.raises(DocxBlockError) as ei:
        open_package(path)
    assert ei.value.full_code == "package_invalid:input:reparse_point"


def test_k1_file_replaced_before_open(tmp_path, monkeypatch):
    path = S.write(tmp_path, S.package(_doc()))
    other = S.write(tmp_path, S.package(_doc()), "other.docx")
    real_open = os.open

    def swapped(p, flags, *a, **k):
        return real_open(other if Path(p) == path else p, flags, *a, **k)

    monkeypatch.setattr(dp.os, "open", swapped)
    with pytest.raises(DocxBlockError) as ei:
        open_package(path)
    assert ei.value.full_code == "package_invalid:input:changed_before_open"


def test_k1_link_created_between_check_and_open(tmp_path, monkeypatch):
    """O_NOFOLLOW makes open fail with ELOOP when the path became a link after lstat (emulated)."""
    path = S.write(tmp_path, S.package(_doc()))

    def eloop(p, flags, *a, **k):
        raise OSError(errno.ELOOP, "emulated")

    monkeypatch.setattr(dp.os, "open", eloop)
    with pytest.raises(DocxBlockError) as ei:
        open_package(path)
    assert ei.value.full_code == "package_invalid:input:symlink"


def test_k1_file_changed_during_read(tmp_path, monkeypatch):
    path = S.write(tmp_path, S.package(_doc()))
    real_read = os.read
    state = {"done": False}

    def growing(fd, n):
        b = real_read(fd, n)
        if not state["done"]:
            state["done"] = True
            with open(path, "ab") as f:
                f.write(b"appended")
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        return b

    monkeypatch.setattr(dp.os, "read", growing)
    with pytest.raises(DocxBlockError) as ei:
        open_package(path)
    assert ei.value.full_code == "package_invalid:input:changed_during_read"


def test_k1_opened_once_hash_matches_and_input_unchanged(tmp_path, monkeypatch):
    data = S.package(_doc())
    path = S.write(tmp_path, data)
    before_stat = os.stat(path)
    before_dir = sorted(os.listdir(tmp_path))
    calls = []
    real_open = os.open

    def counting(p, flags, *a, **k):
        calls.append((Path(p), flags))
        return real_open(p, flags, *a, **k)

    monkeypatch.setattr(dp.os, "open", counting)
    pkg = open_package(path, expected_sha256=hashlib.sha256(data).hexdigest().upper())
    assert [c for c in calls if c[0] == path] == calls and len(calls) == 1
    assert not calls[0][1] & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | getattr(os, "O_CREAT", 0))
    assert pkg.source_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    after_stat = os.stat(path)
    assert (after_stat.st_size, after_stat.st_mtime_ns) == (before_stat.st_size, before_stat.st_mtime_ns)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == hashlib.sha256(data).hexdigest()
    assert sorted(os.listdir(tmp_path)) == before_dir


def test_k1_expected_sha_mismatch(tmp_path):
    assert _code(tmp_path, S.package(_doc()), expected_sha256="0" * 64) == "package_invalid:input:sha_mismatch"


# --------------------------------------------------------------------------------------------- K-3…K-6

def _sizes(entries):
    return [len(e.data) for e in entries]


def test_k3_total_small_limit_boundary(tmp_path):
    ents = S.package_entries(_doc())
    total = sum(_sizes(ents))
    data = S.zip_bytes(ents)
    assert _open(tmp_path, data, limits=_limits(max_total_uncompressed=total))
    assert _code(tmp_path, data, limits=_limits(max_total_uncompressed=total - 1)) == \
        "package_invalid:total_uncompressed"


def test_k3_declared_size_is_not_trusted(tmp_path):
    """A member that declares a tiny size but inflates to more is measured by what really comes out."""
    big = S.Entry("filler/data.xml", b"<x>" + b"y" * 5000 + b"</x>", file_size=10)
    ents = S.package_entries(_doc(), extra=[big])
    small_total = sum(_sizes(ents[:3])) + 1000
    assert _code(tmp_path, S.zip_bytes(ents), limits=_limits(max_total_uncompressed=small_total)) == \
        "package_invalid:total_uncompressed"
    assert _code(tmp_path, S.zip_bytes(ents)) == "package_invalid:zip_structure:size_mismatch"


def test_k3_real_limit_total_over_64_mib(tmp_path):
    """Members each below the member limit and below the ratio limit, together above the total limit."""
    lim = DEFAULT_LIMITS
    n = 3
    size = lim.max_total_uncompressed // n + 1
    assert size <= lim.max_member_uncompressed
    extra = [S.Entry(f"filler/part{i}.bin", S.two_letter_bytes(size, seed=i), level=6) for i in range(n)]
    data = S.zip_bytes(S.package_entries(_doc(), extra=extra))
    assert len(data) <= lim.max_input_bytes
    assert _code(tmp_path, data) == "package_invalid:total_uncompressed"


def test_k4_member_small_limit_boundary(tmp_path):
    ents = S.package_entries(_doc())
    biggest = max(_sizes(ents))
    data = S.zip_bytes(ents)
    assert _open(tmp_path, data, limits=_limits(max_member_uncompressed=biggest))
    assert _code(tmp_path, data, limits=_limits(max_member_uncompressed=biggest - 1)) == \
        "package_invalid:member_too_large"


def test_k4_real_limit_member_over_32_mib(tmp_path):
    lim = DEFAULT_LIMITS
    extra = [S.Entry("filler/one.bin", S.two_letter_bytes(lim.max_member_uncompressed + 1), level=6)]
    data = S.zip_bytes(S.package_entries(_doc(), extra=extra))
    assert len(data) <= lim.max_input_bytes
    assert _code(tmp_path, data) == "package_invalid:member_too_large"


def _ratio_package(u: int):
    e = S.Entry("filler/zeros.bin", b"\0" * u, level=9)
    ents = S.package_entries(_doc(), extra=[e])
    data = S.zip_bytes(ents)
    c = len(S._deflate(e.data, e.level))
    return data, c


def test_k5_ratio_small_limit_boundaries(tmp_path):
    u = 5000
    data, c = _ratio_package(u)
    limit_ok = math.ceil(u / c)
    base = _limits(ratio_threshold_bytes=u - 1)
    assert _open(tmp_path, data, limits=dataclasses.replace(base, max_ratio=limit_ok))
    assert _code(tmp_path, data, limits=dataclasses.replace(base, max_ratio=limit_ok - 1)) == \
        "package_invalid:compression_ratio"
    # the rule applies only above the threshold: size == threshold passes, threshold below the size refuses
    tight = _limits(max_ratio=limit_ok - 1)
    assert _open(tmp_path, data, limits=dataclasses.replace(tight, ratio_threshold_bytes=u))
    assert _code(tmp_path, data, limits=dataclasses.replace(tight, ratio_threshold_bytes=u - 1)) == \
        "package_invalid:compression_ratio"


def test_k5_real_limit(tmp_path):
    lim = DEFAULT_LIMITS
    data, c = _ratio_package(lim.ratio_threshold_bytes)          # exactly the threshold: not checked
    assert lim.ratio_threshold_bytes > lim.max_ratio * c
    assert _open(tmp_path, data)
    data, _ = _ratio_package(lim.ratio_threshold_bytes + 1)
    assert _code(tmp_path, data) == "package_invalid:compression_ratio"


def _filled(n_total: int) -> bytes:
    base = S.package_entries(_doc())
    filler = [S.Entry(f"filler/f{i:04d}.xml", b"<f/>", method=0) for i in range(n_total - len(base))]
    return S.zip_bytes(base + filler)


def test_k6_member_count_real_limit(tmp_path):
    lim = DEFAULT_LIMITS
    assert _open(tmp_path, _filled(lim.max_members - 1))
    assert _open(tmp_path, _filled(lim.max_members))
    assert _code(tmp_path, _filled(lim.max_members + 1)) == "package_invalid:too_many_members"


# ------------------------------------------------------------------------------------------------------ K-7

def _with(entry_index: int, **changes) -> bytes:
    ents = S.package_entries(_doc())
    for k, v in changes.items():
        setattr(ents[entry_index], k, v)
    return S.zip_bytes(ents)


@pytest.mark.parametrize("data_fn, sub", [
    (lambda: b"XYZ" + S.package(_doc()), "prefix"),
    (lambda: b"not a zip archive at all, " * 4, "prefix"),
    (lambda: b"PK\x03\x04" + b"\0" * 60, "no_end_record"),
    (lambda: S.package(_doc()) + b"junk", "trailing_data"),
    (lambda: S.zip_bytes(S.package_entries(_doc()), eocd_override={"disk": 1}), "multi_disk"),
    (lambda: S.zip_bytes(S.package_entries(_doc()), eocd_override={"n_this": 2}), "multi_disk"),
    (lambda: S.zip_bytes(S.package_entries(_doc()), eocd_override={"n_this": 0xFFFF, "n_total": 0xFFFF}),
     "zip64"),
    (lambda: S.zip_bytes(S.package_entries(_doc()), eocd_override={"cd_off": 0}), "layout"),
    (lambda: _with(2, flags=0x1), "encrypted"),
    (lambda: _with(2, method=12), "method"),
    (lambda: _with(2, extra=struct.pack("<HH", 0x0001, 8) + b"\0" * 8), "zip64"),
    (lambda: _with(2, crc=0x12345678), "crc"),
    (lambda: _with(2, file_size=len(_doc()) + 1), "size_mismatch"),
    (lambda: _with(2, local_name="word/other.xml"), "local_header"),
    (lambda: _with(2, local_crc=0x1), "local_header"),
    (lambda: _with(2, raw_compressed=b"\xff\xff\xff\xff" * 4), "stream"),
])
def test_k7_zip_structure(tmp_path, data_fn, sub):
    assert _code(tmp_path, data_fn()) == f"package_invalid:zip_structure:{sub}"


def test_k7_trailing_compressed_bytes_are_refused(tmp_path):
    good = S._deflate(_doc(), 6)
    assert _code(tmp_path, _with(2, raw_compressed=good + b"\0\0\0")) == "package_invalid:zip_structure:stream"


# ----------------------------------------------------------------------------------------------- K-8 / K-9

@pytest.mark.parametrize("name", [
    "/abs/part.xml", "C:/part.xml", "c:part.xml", "\\\\server\\share\\part.xml", "word\\part.xml",
    "word/../part.xml", "./part.xml", "word//part.xml", "word/./part.xml", "word/..",
    "word/pa rt.xml", "word/part\x00.xml", "word/caf\u00e9.xml", "word/%2e%2e/part.xml", "word/a%2fb.xml",
    "word/%zz.xml", "word/caf%C3%A9.xml",
])
def test_k9_member_names(tmp_path, name):
    extra = [S.Entry(name.encode("utf-8"), b"<x/>", flags=0x800 if not name.isascii() else 0)]
    assert _code(tmp_path, S.zip_bytes(S.package_entries(_doc(), extra=extra))) == "package_invalid:member_path"


def test_k9_directory_entry_must_be_empty(tmp_path):
    extra = [S.Entry("word/media/", b"data")]
    assert _code(tmp_path, S.zip_bytes(S.package_entries(_doc(), extra=extra))) == "package_invalid:member_path"
    assert _open(tmp_path, S.zip_bytes(S.package_entries(_doc(), extra=[S.Entry("word/media/", b"")])))


@pytest.mark.parametrize("dup", ["word/document.xml", "WORD/Document.XML", "word/%64ocument.xml",
                                 "%77ord/document.xml"])
def test_k8_duplicate_member_keys(tmp_path, dup):
    extra = [S.Entry(dup, b"<x/>")]
    assert _code(tmp_path, S.zip_bytes(S.package_entries(_doc(), extra=extra))) == \
        "package_invalid:duplicate_member"


def test_k8_nfc_variants_cannot_reach_the_key_comparison(tmp_path):
    """Names that differ only by NFC need non-ASCII characters; K-9 refuses those before keys are compared."""
    extra = [S.Entry("word/caf%C3%A9.xml", b"<x/>"), S.Entry("word/cafe%CC%81.xml", b"<x/>")]
    assert _code(tmp_path, S.zip_bytes(S.package_entries(_doc(), extra=extra))) == "package_invalid:member_path"


# --------------------------------------------------------------------------------------- K-10 OPC targets

@pytest.mark.parametrize("target, sub", [
    ("", "empty"),
    (" word/document.xml", "chars"),
    ("word/document.xml&#9;", "chars"),
    ("word/docum\u00e9nt.xml", "chars"),
    ("word\\document.xml", "backslash"),
    ("word/document.xml?x", "query_fragment"),
    ("word/document.xml#x", "query_fragment"),
    ("http://example.invalid/word/document.xml", "absolute_uri"),
    ("file:///word/document.xml", "absolute_uri"),
    ("C:/word/document.xml", "absolute_uri"),
    ("//host/word/document.xml", "network_path"),
    ("word//document.xml", "empty_segment"),
    ("word/document.xml/", "empty_segment"),
    ("./word/document.xml", "dot_segment"),
    ("../word/document.xml", "dot_segment"),
    ("word/../word/document.xml", "dot_segment"),
    ("%2e%2e/word/document.xml", "encoded_dot_segment"),
    ("%2E%2e/word/document.xml", "encoded_dot_segment"),
    (".%2e/word/document.xml", "encoded_dot_segment"),
    ("%2e/word/document.xml", "encoded_dot_segment"),
    ("word%2fdocument.xml", "encoded_separator"),
    ("word%5cdocument.xml", "encoded_separator"),
    ("word/document%00.xml", "encoded_separator"),
    ("%252e%252e/word/document.xml", "encoded_separator"),
    ("word/%zz.xml", "bad_percent"),
    ("word/%e0%80.xml", "bad_utf8"),
    ("word/caf%C3%A9.xml", "non_ascii"),
    ("_rels/x.rels", "rels_target"),
    ("word/_rels/document.xml.rels", "rels_target"),
    ("[Content_Types].xml", "content_types_target"),
    ("word/missing.xml", "not_found"),
])
def test_k10_target_resolution(tmp_path, target, sub):
    data = S.zip_bytes(S.package_entries(_doc(), rels_xml=S.rels(target).replace(b"&amp;#9;", b"&#9;")))
    assert _code(tmp_path, data) == f"package_invalid:main_part:{sub}"


def test_k10_directory_target(tmp_path):
    ents = S.package_entries(_doc(), rels_xml=S.rels("word/media"), extra=[S.Entry("word/media/", b"")])
    assert _code(tmp_path, S.zip_bytes(ents)) == "package_invalid:main_part:directory"


@pytest.mark.parametrize("target", ["word/document.xml", "/word/document.xml", "Word/Document.xml",
                                    "word/%64ocument.xml"])
def test_k10_targets_that_resolve(tmp_path, target):
    pkg = _open(tmp_path, S.zip_bytes(S.package_entries(_doc(), rels_xml=S.rels(target))))
    assert pkg.main_part_name == "word/document.xml"


@pytest.mark.parametrize("rels_xml, sub", [
    (S.rels(rtype="http://example.invalid/other"), "count:0"),
    (S.rels(extra=f'<Relationship Id="rId2" Type="{S.OD_TYPE}" Target="word/document.xml"/>'), "count:2"),
    (S.rels(rtype="http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument"), "strict"),
    (S.rels(mode="External"), "external"),
    (S.rels(mode="Foo"), "external"),
    (S.rels(extra="<Other/>"), "rels_shape"),
    (S.rels().replace(b"<Relationships ", b"<Rels "), None),
])
def test_k10_relationship_selection(tmp_path, rels_xml, sub):
    code = _code(tmp_path, S.zip_bytes(S.package_entries(_doc(), rels_xml=rels_xml)))
    assert code == (f"package_invalid:main_part:{sub}" if sub else "package_invalid:xml:package_rels:syntax")


def test_k10_relationships_part_missing(tmp_path):
    ents = [e for e in S.package_entries(_doc()) if e.name != "_rels/.rels"]
    assert _code(tmp_path, S.zip_bytes(ents)) == "package_invalid:main_part:rels_missing"


# ------------------------------------------------------------------------------------------------------ K-11

@pytest.mark.parametrize("ct_xml", [
    S.content_types(ctype="application/xml"),
    S.content_types(ctype="application/vnd.ms-word.document.macroEnabled.main+xml"),
    S.content_types(ctype="application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml"),
    S.content_types(part="/word/other.xml"),
    S.content_types(part="word/document.xml"),
    S.content_types(extra=f'<Override PartName="/word/document.xml" ContentType="{S.CT_MAIN}"/>'),
    S.content_types(extra=f'<Override PartName="/WORD/document.xml" ContentType="{S.CT_MAIN}"/>'),
    S.content_types(extra="<Other/>"),
    S.content_types().replace(f'<Override PartName="/word/document.xml" ContentType="{S.CT_MAIN}"/>'.encode(),
                              b'<Default Extension="xml" ContentType="' + S.CT_MAIN.encode() + b'"/>'),
])
def test_k11_content_type(tmp_path, ct_xml):
    assert _code(tmp_path, S.zip_bytes(S.package_entries(_doc(), ct_xml=ct_xml))) == "package_invalid:content_type"


def test_k11_content_types_part_missing(tmp_path):
    ents = [e for e in S.package_entries(_doc()) if e.name != "[Content_Types].xml"]
    assert _code(tmp_path, S.zip_bytes(ents)) == "package_invalid:content_type"


# ------------------------------------------------------------------------------------------------------ K-13

def _pad_rels(size: int) -> bytes:
    base = S.rels()
    head, tail = base.rsplit(b"</Relationships>", 1)
    pad = size - len(base)
    assert pad >= 0
    return head + b" " * pad + b"</Relationships>" + tail


def _stored_rels_package(rels_xml: bytes) -> bytes:
    ents = S.package_entries(_doc(), rels_xml=rels_xml)
    ents[1].method = 0                     # stored: whitespace padding must not trip the ratio rule (K-5)
    return S.zip_bytes(ents)


def test_k13_small_part_size_real_limit(tmp_path):
    lim = DEFAULT_LIMITS
    ok = _pad_rels(lim.max_small_xml_bytes)
    assert len(ok) == lim.max_small_xml_bytes
    assert _open(tmp_path, _stored_rels_package(ok))
    too_big = _pad_rels(lim.max_small_xml_bytes + 1)
    assert _code(tmp_path, _stored_rels_package(too_big)) == "package_invalid:xml:package_rels:size"


def test_k13_small_part_size_small_limit(tmp_path):
    n = len(S.rels())
    data = S.package(_doc())
    assert _open(tmp_path, data, limits=_limits(max_small_xml_bytes=max(n, len(S.content_types()))))
    assert _code(tmp_path, data, limits=_limits(max_small_xml_bytes=n - 1)).startswith("package_invalid:xml:")


def _px(data: bytes, part: str = "main", *, prescan: bool = True, limits: PackageLimits = DEFAULT_LIMITS,
        builder=None):
    return dp._parse_xml(data, part, limits, prescan=prescan, builder=builder)


def _xml_code(data: bytes, **kw) -> str:
    with pytest.raises(DocxBlockError) as ei:
        _px(data, **kw)
    _assert_clean(ei.value)
    return ei.value.full_code


C = CANARY
_DOCTYPES = [
    f"<!DOCTYPE r><r>{C}</r>",
    f"<!DOCTYPE   r   []><r>{C}</r>",
    f'<!DOCTYPE r [<!ENTITY e "{C}">]><r>&e;</r>',
    f'<!DOCTYPE r [<!ENTITY e SYSTEM "file:///{C}">]><r>&e;</r>',
    f'<!DOCTYPE r [<!ENTITY % pe "{C}"> %pe;]><r/>',
    f'<!DOCTYPE r SYSTEM "http://example.invalid/{C}.dtd"><r/>',
]


@pytest.mark.parametrize("xml", _DOCTYPES)
@pytest.mark.parametrize("prescan", [True, False], ids=["prescan", "handlers_only"])
def test_k13_doctype_and_entities_refused_by_each_defence(xml, prescan):
    assert _xml_code(xml.encode(), prescan=prescan) == "package_invalid:xml:main:doctype"


def test_k13_doctype_case_variant():
    """A lower-case `<!doctype` is not well-formed XML: the pre-scan refuses it as a doctype; without the pre-scan
    expat refuses it as a syntax error. Either way it never parses."""
    xml = f"<!doctype r><r>{C}</r>".encode()
    assert _xml_code(xml) == "package_invalid:xml:main:doctype"
    assert _xml_code(xml, prescan=False) == "package_invalid:xml:main:syntax"


@pytest.mark.parametrize("xml", [f"<?pi {C}?><r/>", f"<r/><?pi {C}?>", f"<r><a/><?pi {C}?><b/></r>",
                                 f'<?xml version="1.0"?><?pi {C}?><r/>'])
def test_k13_processing_instructions_refused_while_parsing(xml):
    assert _xml_code(xml.encode()) == "package_invalid:xml:main:processing_instruction"


def test_k13_xml_declaration_alone_is_accepted():
    assert _px(b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><r/>').tag == "r"
    assert _px(b"\xef\xbb\xbf<r/>").tag == "r"


class _RecordingBuilder(dp.ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.max_depth = 0
        self.starts = 0

    def start(self, tag, attrs):
        self.depth += 1
        self.starts += 1
        self.max_depth = max(self.max_depth, self.depth)
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _nested(depth: int) -> bytes:
    return ("<a>" * depth + C + "</a>" * depth).encode()


def test_k13_depth_limit_enforced_during_parsing():
    lim = DEFAULT_LIMITS
    ok = _RecordingBuilder()
    _px(_nested(lim.max_xml_depth), builder=ok)
    assert ok.max_depth == lim.max_xml_depth
    over = _RecordingBuilder()
    assert _xml_code(_nested(lim.max_xml_depth + 1), builder=over) == "package_invalid:xml:main:depth"
    assert over.max_depth == lim.max_xml_depth and over.starts == lim.max_xml_depth   # element 257 never reached


def test_k13_depth_small_limit():
    lim = _limits(max_xml_depth=3)
    assert _px(_nested(3), limits=lim).tag == "a"
    assert _xml_code(_nested(4), limits=lim) == "package_invalid:xml:main:depth"


@pytest.mark.parametrize("data, sub", [
    ("\ufeff<r/>".encode("utf-16-le"), "encoding"),
    (b"\xff\xfe<\x00r\x00/\x00>\x00", "encoding"),
    (b"<r>\x00</r>", "encoding"),
    (f'<?xml version="1.0" encoding="ISO-8859-1"?><r>{C}</r>'.encode(), "encoding"),
    (b"<r>\xe9\xff</r>", "encoding"),
    (f'<?xml version="1.1"?><r>{C}</r>'.encode(), "xml_decl"),
    (f"<r><a>{C}</r>".encode(), "syntax"),
    (f"<r>{C}</r><second/>".encode(), "syntax"),
])
def test_k13_encoding_declaration_and_syntax(data, sub):
    assert _xml_code(data) == f"package_invalid:xml:main:{sub}"


def test_k13_errors_in_packages_name_the_part_only(tmp_path):
    doctype_main = f'<!DOCTYPE d><w:document xmlns:w="{S.W_NS}"><w:body/></w:document>'.encode()
    assert _code(tmp_path, S.package(doctype_main)) == "package_invalid:xml:main:doctype"
    ct = S.content_types().replace(b"<Types ", f"<?pi {C}?><Types ".encode())
    assert _code(tmp_path, S.zip_bytes(S.package_entries(_doc(), ct_xml=ct))) == \
        "package_invalid:xml:content_types:processing_instruction"


def test_k13_namespace_decided_by_uri_not_prefix(tmp_path):
    other_prefix = _doc().replace(b"xmlns:w=", b"xmlns:q=").replace(b"w:", b"q:")
    pkg = _open(tmp_path, S.package(other_prefix))
    assert pkg.document_root.tag == "{%s}document" % S.W_NS


# ------------------------------------------------------------------------------------- K-14 / no exposure

def test_k14_no_writes_and_no_text_in_errors(tmp_path, capsys, caplog):
    cases = [S.package(_doc()), b"XYZ" + S.package(_doc()), _with(2, crc=1),
             S.package(f'<!DOCTYPE d><r>{C}</r>'.encode()),
             S.zip_bytes(S.package_entries(_doc(), rels_xml=S.rels(f"{C}/missing.xml")))]
    paths = [S.write(tmp_path, d, f"case{i}.docx") for i, d in enumerate(cases)]
    before = _snapshot(tmp_path, REPO)
    for path in paths:
        try:
            open_package(path)
        except DocxBlockError as e:
            _assert_clean(e, tmp_path)
    assert _snapshot(tmp_path, REPO) == before
    out = capsys.readouterr()
    assert CANARY not in out.out + out.err
    assert CANARY not in caplog.text


def test_block_codes_are_restricted_to_safe_ascii():
    with pytest.raises(dp.DocxParserInternalError):
        DocxBlockError("package_invalid", "text with spaces")
    assert str(DocxBlockError("package_invalid", "xml:main:syntax")) == "package_invalid:xml:main:syntax"
