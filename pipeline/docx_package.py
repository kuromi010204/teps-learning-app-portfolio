"""Safe reading of a DOCX package for the DOCX parser, step S1 (parser specification rev. 4, §4.2, rules K-1…K-14).

`open_package(path)` reads the file once, checks the ZIP container, inflates every member under fixed limits,
finds the main document part through `_rels/.rels` and parses the three XML parts the parser needs. Every check is
fail-closed: a violation raises `DocxBlockError` and nothing is returned. The module never writes a file (K-14).

Order of the checks (each step runs only when the previous ones passed):

    K-1/K-2  input file: lstat (no link, regular file), open, fstat (same file), bounded read, fstat again
    K-7/K-6  ZIP layout: local header at offset 0, end-of-central-directory record, no ZIP64, one disk, member count
    K-7      central directory: no encryption, stored/deflate only, no ZIP64 extra field
    K-9/K-8  member names: ASCII, no absolute or dot segments, percent-decoding, canonical keys unique
    K-3…K-5  every member inflated in 64 KiB steps: member size, total size, compression ratio, CRC, sizes
    K-10     `_rels/.rels` parsed (K-13) and the officeDocument target resolved (§4.2.3), matched to a member last
    K-11     `[Content_Types].xml` parsed (K-13): exactly one matching Override with the WordprocessingML main type
    K-13     main part parsed with the same safe XML parser

Error codes are ASCII words only (part identifiers, rule names); file paths, member names and document text never
appear in an exception message. The limits in `DEFAULT_LIMITS` are initial security limits (decision PU-13,
2026-11-22), not values derived from real documents.
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import re
import stat
import struct
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from xml.parsers import expat

__all__ = ["DEFAULT_LIMITS", "DocxBlockError", "DocxPackage", "DocxParserInternalError", "PackageLimits",
           "canonical_key", "open_package", "resolve_target_segments"]

MiB = 1024 * 1024
CHUNK = 64 * 1024

NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
TYPE_OFFICE_DOCUMENT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
TYPE_OFFICE_DOCUMENT_STRICT = "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument"
CT_MAIN = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
KEY_CONTENT_TYPES = "[content_types].xml"
KEY_PACKAGE_RELS = "_rels/.rels"
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_SAFE_CODE = re.compile(r"[A-Za-z0-9_.:@-]{1,160}")


# ----------------------------------------------------------------------------------------------- errors / limits

class DocxBlockError(Exception):
    """The whole document is refused (spec §8.4). `code` and `detail` are fixed ASCII words; no document text,
    member name or path. `all_codes` lists every block reason found by the parser walk (sorted)."""

    def __init__(self, code: str, detail: str | None = None, paragraph_index: int | None = None,
                 all_codes: tuple[str, ...] = ()):
        full = code if not detail else f"{code}:{detail}"
        for c in (full, *all_codes):
            if not isinstance(c, str) or not _SAFE_CODE.fullmatch(c):
                raise DocxParserInternalError("unsafe_code") from None
        self.code = code
        self.detail = detail
        self.full_code = full
        self.paragraph_index = paragraph_index
        self.all_codes = tuple(all_codes) or (full,)
        msg = full if paragraph_index is None else f"{full} (paragraph {paragraph_index})"
        super().__init__(msg)


class DocxParserInternalError(Exception):
    """An internal check failed (spec §8.4); treated like a block: nothing is produced. Message = code only."""

    def __init__(self, code: str):
        self.code = code if isinstance(code, str) and _SAFE_CODE.fullmatch(code) else "unsafe_code"
        super().__init__(self.code)


def _block(sub: str) -> DocxBlockError:
    return DocxBlockError("package_invalid", sub)


@dataclass(frozen=True)
class PackageLimits:
    """Initial security limits (spec §4.2.0, PU-13). Not derived from the distribution of real documents."""
    max_input_bytes: int = 16 * MiB
    max_total_uncompressed: int = 64 * MiB
    max_member_uncompressed: int = 32 * MiB
    ratio_threshold_bytes: int = 1 * MiB
    max_ratio: int = 100
    max_members: int = 1000
    max_small_xml_bytes: int = 1 * MiB
    max_xml_depth: int = 256


DEFAULT_LIMITS = PackageLimits()


@dataclass(frozen=True, eq=False)
class DocxPackage:
    source_sha256: str
    byte_size: int
    main_part_name: str
    document_xml: bytes
    member_names: tuple[str, ...]
    document_root: ET.Element = field(repr=False)
    limits: PackageLimits = field(default=DEFAULT_LIMITS, repr=False)


# ------------------------------------------------------------------------------------------------ K-1 / K-2 input

def _read_input(path, limits: PackageLimits) -> bytes:
    """§4.2.2: lstat → open → fstat (same regular file) → read at most max_input_bytes + 1 → fstat again."""
    try:
        st = os.lstat(path)
    except OSError:
        raise _block("input:not_regular_file") from None
    if stat.S_ISLNK(st.st_mode):
        raise _block("input:symlink")
    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        raise _block("input:reparse_point")
    if not stat.S_ISREG(st.st_mode):
        raise _block("input:not_regular_file")
    flags = os.O_RDONLY
    for name in ("O_BINARY", "O_NOINHERIT", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC"):
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(path, flags)
    except OSError as e:
        if getattr(e, "errno", None) == getattr(errno, "ELOOP", -1):
            raise _block("input:symlink") from None
        raise _block("input:changed_before_open") from None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or (before.st_dev, before.st_ino) != (st.st_dev, st.st_ino):
            raise _block("input:changed_before_open")
        cap = limits.max_input_bytes + 1
        parts: list[bytes] = []
        got = 0
        while got < cap:
            b = os.read(fd, min(MiB, cap - got))
            if not b:
                break
            parts.append(b)
            got += len(b)
        if got > limits.max_input_bytes:
            raise _block("file_too_large")
        after = os.fstat(fd)
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns) or after.st_size != got:
            raise _block("input:changed_during_read")
    finally:
        os.close(fd)
    return b"".join(parts)


# ------------------------------------------------------------------------------------------- K-6 / K-7 ZIP layout

_EOCD = struct.Struct("<4sHHHHIIH")
_LFH = struct.Struct("<4sHHHHHIIIHH")


def _check_layout(data: bytes, limits: PackageLimits) -> tuple[int, int, int]:
    """End-of-central-directory checks. Returns (entries, cd_offset, eocd_offset)."""
    if len(data) < 30 or data[:4] != b"PK\x03\x04":
        raise _block("zip_structure:prefix")
    i = data.rfind(b"PK\x05\x06", max(0, len(data) - (22 + 0xFFFF)))
    if i < 0 or i + 22 > len(data):
        raise _block("zip_structure:no_end_record")
    _sig, disk, cd_disk, n_this, n_total, cd_size, cd_off, clen = _EOCD.unpack_from(data, i)
    if i + 22 + clen != len(data):
        raise _block("zip_structure:trailing_data")
    if 0xFFFF in (n_this, n_total) or 0xFFFFFFFF in (cd_size, cd_off) or \
            (i >= 20 and data[i - 20:i - 16] == b"PK\x06\x07") or b"PK\x06\x06" in data[max(0, i - 76):i]:
        raise _block("zip_structure:zip64")
    if disk != 0 or cd_disk != 0 or n_this != n_total:
        raise _block("zip_structure:multi_disk")
    if cd_off + cd_size != i:
        raise _block("zip_structure:layout")
    if n_total > limits.max_members:
        raise _block("too_many_members")
    return n_total, cd_off, i


def _has_zip64_extra(extra: bytes) -> bool:
    pos = 0
    while pos + 4 <= len(extra):
        hid, size = struct.unpack_from("<HH", extra, pos)
        if hid == 0x0001:
            return True
        pos += 4 + size
    return False


# ------------------------------------------------------------------------------------- names: K-8 / K-9 / K-10

class _NameReject(Exception):
    def __init__(self, sub: str):
        super().__init__(sub)
        self.sub = sub


_HEX = set("0123456789abcdefABCDEF")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")


def _printable_ascii(s: str) -> bool:
    return all(0x21 <= ord(c) <= 0x7E for c in s)


def _percent_decode_segment(seg: str) -> str:
    """§4.2.3 steps 8-9: decode %XX once (strict hex, strict UTF-8), then check the decoded segment."""
    out = bytearray()
    i = 0
    while i < len(seg):
        c = seg[i]
        if c == "%":
            h = seg[i + 1:i + 3]
            if len(h) != 2 or not set(h) <= _HEX:
                raise _NameReject("bad_percent")
            out.append(int(h, 16))
            i += 3
        else:
            out.extend(c.encode("ascii"))
            i += 1
    try:
        dec = out.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _NameReject("bad_utf8") from None
    if dec in (".", ".."):
        raise _NameReject("encoded_dot_segment")
    for ch in dec:
        o = ord(ch)
        if ch in "/\\%" or o < 0x20 or o == 0x7F:
            raise _NameReject("encoded_separator")
        if o > 0x7E:
            raise _NameReject("non_ascii")
    return dec


def _segments_to_key(decoded: list[str]) -> str:
    return "/".join(unicodedata.normalize("NFC", s).lower() for s in decoded)


def canonical_key(name: str) -> str:
    """Canonical key of a ZIP member name or OPC part name (§4.2.1): leading '/' removed, percent-decoded per
    segment, NFC, ASCII lower case. Raises `_NameReject` for names that K-9 refuses."""
    if name.startswith("/"):
        name = name[1:]
    segs = name.split("/")
    if any(s in ("", ".", "..") for s in segs):
        raise _NameReject("empty_or_dot_segment")
    return _segments_to_key([_percent_decode_segment(s) for s in segs])


def _member_key(name: str) -> tuple[str, bool]:
    """K-9 for one central-directory name. Returns (canonical key, is_directory)."""
    if not name or not _printable_ascii(name):
        raise _NameReject("chars")
    if name.startswith("/") or "\\" in name or re.match(r"[A-Za-z]:", name):
        raise _NameReject("absolute")
    is_dir = name.endswith("/")
    body = name[:-1] if is_dir else name
    segs = body.split("/")
    if any(s in ("", ".", "..") for s in segs):
        raise _NameReject("segment")
    return _segments_to_key([_percent_decode_segment(s) for s in segs]), is_dir


def resolve_target_segments(target: str) -> list[str]:
    """§4.2.3 steps 4-11 for the Target of a package-level relationship (source = the package, base = '/').
    Returns the decoded segments; raises `_NameReject(sub)` with the step's code. Matching against ZIP members
    is step 12 and happens in the caller, after every check here has passed."""
    # step 4: the raw string
    if target == "":
        raise _NameReject("empty")
    if not _printable_ascii(target):
        raise _NameReject("chars")
    if "\\" in target:
        raise _NameReject("backslash")
    if "?" in target or "#" in target:
        raise _NameReject("query_fragment")
    if _SCHEME.match(target):
        raise _NameReject("absolute_uri")
    if target.startswith("//"):
        raise _NameReject("network_path")
    # step 5: absolute from the package root, or relative to the package root (same base for _rels/.rels)
    rest = target[1:] if target.startswith("/") else target
    # step 6: split; empty segments are refused, separators are never merged
    raw = rest.split("/")
    if any(s == "" for s in raw):
        raise _NameReject("empty_segment")
    # step 7: raw dot segments are refused, not resolved
    if any(s in (".", "..") for s in raw):
        raise _NameReject("dot_segment")
    # steps 8-9: decode once, check the decoded segment
    decoded = [_percent_decode_segment(s) for s in raw]
    # step 10: inside the package root (structurally guaranteed by 7 and 9; kept as a defensive check)
    if not decoded or decoded[0] == "":
        raise _NameReject("outside_root")
    # step 11: not a relationship part, not the content-types part
    key = _segments_to_key(decoded)
    if key.startswith("_rels/") or "/_rels/" in key or key.endswith(".rels"):
        raise _NameReject("rels_target")
    if key == KEY_CONTENT_TYPES:
        raise _NameReject("content_types_target")
    return decoded


# ----------------------------------------------------------------------------------------- K-13 safe XML parsing

class _XmlReject(Exception):
    def __init__(self, sub: str):
        super().__init__(sub)
        self.sub = sub


_BOM8 = b"\xef\xbb\xbf"
_BOMS_OTHER = (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")
_DECL_ENC = re.compile(r"""\A<\?xml\b[^>]*?\bencoding\s*=\s*["']([^"']*)["']""")


def _ns_name(n: str) -> str:
    """expat 'uri local' → ElementTree '{uri}local'."""
    if " " in n:
        uri, local = n.split(" ", 1)
        return "{" + uri + "}" + local
    return n


def _parse_xml(data: bytes, part: str, limits: PackageLimits, *, prescan: bool = True,
               builder: ET.TreeBuilder | None = None) -> ET.Element:
    """§4.2.4. `part` is one of 'content_types', 'package_rels', 'main' (never a path). `prescan=False` and
    `builder` exist for tests only: they switch off the byte pre-scan (first line of defence) to test the expat
    handlers (second line) alone, and let a test observe what reaches the tree builder."""
    try:
        return _parse_xml_inner(data, part, limits, prescan, builder)
    except DocxBlockError:
        raise
    except _XmlReject as e:
        raise DocxBlockError("package_invalid", f"xml:{part}:{e.sub}") from None
    except expat.ExpatError:
        raise DocxBlockError("package_invalid", f"xml:{part}:syntax") from None
    except UnicodeDecodeError:
        raise DocxBlockError("package_invalid", f"xml:{part}:encoding") from None
    except Exception:  # noqa: BLE001 - any other failure is an internal error without the original message
        raise DocxParserInternalError("xml_internal") from None


def _parse_xml_inner(data, part, limits, prescan, builder):
    # 1. size before parsing
    cap = limits.max_small_xml_bytes if part in ("content_types", "package_rels") else limits.max_member_uncompressed
    if len(data) > cap:
        raise _XmlReject("size")
    # 2. encoding before parsing
    body = data[3:] if data.startswith(_BOM8) else data
    if any(body.startswith(b) for b in _BOMS_OTHER) or b"\x00" in body:
        raise _XmlReject("encoding")
    text = body.decode("utf-8", errors="strict")
    m = _DECL_ENC.match(text)
    if m and m.group(1).lower() != "utf-8":
        raise _XmlReject("encoding")
    # 3. byte pre-scan (first line of defence; false positives inside comments/CDATA are accepted)
    if prescan:
        low = body.lower()
        if b"<!doctype" in low or b"<!entity" in low:
            raise _XmlReject("doctype")
    # 4. parser with handlers that stop the parse while it runs (second line of defence)
    tb = builder if builder is not None else ET.TreeBuilder()
    p = expat.ParserCreate(encoding="UTF-8", namespace_separator=" ")
    p.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    p.buffer_text = True
    depth = 0

    def reject_doctype(*_a):
        raise _XmlReject("doctype")

    def reject_pi(*_a):
        raise _XmlReject("processing_instruction")

    def xml_decl(version, encoding, _standalone):
        if version != "1.0" or (encoding is not None and encoding.lower() != "utf-8"):
            raise _XmlReject("xml_decl")

    def start(name, attrs):
        nonlocal depth
        depth += 1
        if depth > limits.max_xml_depth:
            raise _XmlReject("depth")
        tb.start(_ns_name(name), {_ns_name(k): v for k, v in attrs.items()})

    def end(name):
        nonlocal depth
        depth -= 1
        tb.end(_ns_name(name))

    p.StartDoctypeDeclHandler = reject_doctype
    p.EntityDeclHandler = reject_doctype
    p.UnparsedEntityDeclHandler = reject_doctype
    p.NotationDeclHandler = reject_doctype
    p.ExternalEntityRefHandler = reject_doctype
    p.ElementDeclHandler = reject_doctype
    p.AttlistDeclHandler = reject_doctype
    p.ProcessingInstructionHandler = reject_pi
    p.XmlDeclHandler = xml_decl
    p.StartElementHandler = start
    p.EndElementHandler = end
    p.CharacterDataHandler = tb.data
    p.CommentHandler = lambda _t: None
    # 5. one parse call; handler exceptions propagate out of Parse and stop it immediately
    p.Parse(body, True)
    return tb.close()


# ---------------------------------------------------------------------------------------- K-3…K-5 member inflate

def _inflate_member(data: bytes, info: zipfile.ZipInfo, cd_off: int, limits: PackageLimits,
                    total_before: int) -> bytes:
    off = info.header_offset
    if off < 0 or off + 30 > cd_off:
        raise _block("zip_structure:local_header")
    (sig, _ver, lflags, lmethod, _t, _d, lcrc, lcsize, lusize, nlen, xlen) = _LFH.unpack_from(data, off)
    if sig != b"PK\x03\x04":
        raise _block("zip_structure:local_header")
    lname = data[off + 30:off + 30 + nlen]
    if lname != info.filename.encode("ascii") or lmethod != info.compress_type or (lflags & 0x1):
        raise _block("zip_structure:local_header")
    if not (lflags & 0x8) and (lcrc, lcsize, lusize) != (info.CRC, info.compress_size, info.file_size):
        raise _block("zip_structure:local_header")
    if _has_zip64_extra(data[off + 30 + nlen:off + 30 + nlen + xlen]):
        raise _block("zip_structure:zip64")
    start = off + 30 + nlen + xlen
    end = start + info.compress_size
    if end > cd_off:
        raise _block("zip_structure:layout")
    comp = data[start:end]
    out = bytearray()
    crc = 0

    def take(chunk: bytes) -> None:
        nonlocal crc
        if not chunk:
            return
        n = len(out) + len(chunk)
        if n > limits.max_member_uncompressed:
            raise _block("member_too_large")
        if total_before + n > limits.max_total_uncompressed:
            raise _block("total_uncompressed")
        if n > limits.ratio_threshold_bytes and (info.compress_size == 0 or n > limits.max_ratio * info.compress_size):
            raise _block("compression_ratio")
        out.extend(chunk)
        crc = zlib.crc32(chunk, crc)

    if info.compress_type == zipfile.ZIP_STORED:
        for i in range(0, len(comp), CHUNK):
            take(comp[i:i + CHUNK])
    else:
        d = zlib.decompressobj(-15)
        pos = 0
        try:
            while True:
                if d.unconsumed_tail:
                    inp = d.unconsumed_tail
                elif pos < len(comp):
                    inp = comp[pos:pos + CHUNK]
                    pos += len(inp)
                else:
                    inp = b""                       # drain output still pending inside zlib
                chunk = d.decompress(inp, CHUNK)
                take(chunk)
                if d.eof or (not inp and not chunk):
                    break
        except zlib.error:
            raise _block("zip_structure:stream") from None
        if not d.eof or d.unused_data or d.unconsumed_tail or pos < len(comp):
            raise _block("zip_structure:stream")
    if len(out) != info.file_size:
        raise _block("zip_structure:size_mismatch")
    if (crc & 0xFFFFFFFF) != info.CRC:
        raise _block("zip_structure:crc")
    return bytes(out)


# -------------------------------------------------------------------------------------------------------- main

def open_package(path: str | Path, *, expected_sha256: str | None = None,
                 limits: PackageLimits = DEFAULT_LIMITS) -> DocxPackage:
    """Read and check one DOCX file (K-1…K-14). Raises `DocxBlockError` or `DocxParserInternalError`."""
    data = _read_input(path, limits)                                           # K-1, K-2
    sha = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and (not isinstance(expected_sha256, str) or sha != expected_sha256.lower()):
        raise _block("input:sha_mismatch")
    entries, cd_off, _eocd = _check_layout(data, limits)                      # K-7, K-6
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError, EOFError, struct.error):
        raise _block("zip_structure:central") from None
    except Exception:  # noqa: BLE001
        raise _block("zip_structure:central") from None
    if len(infos) != entries:
        raise _block("zip_structure:layout")
    if len(infos) > limits.max_members:                                         # K-6
        raise _block("too_many_members")
    keys: dict[str, zipfile.ZipInfo] = {}
    dirs: set[str] = set()
    for info in infos:                                                          # K-7 static, K-9, K-8
        if info.flag_bits & 0x1:
            raise _block("zip_structure:encrypted")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise _block("zip_structure:method")
        if _has_zip64_extra(info.extra) or max(info.file_size, info.compress_size, info.header_offset) >= 0xFFFFFFFF:
            raise _block("zip_structure:zip64")
        try:
            if info.orig_filename != info.filename:       # zipfile cut the name at a NUL character
                raise _NameReject("chars")
            key, is_dir = _member_key(info.orig_filename)
        except _NameReject:
            raise _block("member_path") from None
        if key in keys:
            raise _block("duplicate_member")
        keys[key] = info
        if is_dir:
            dirs.add(key)
    contents: dict[str, bytes] = {}
    total = 0
    for info in infos:                                                          # K-3, K-4, K-5, CRC, sizes
        blob = _inflate_member(data, info, cd_off, limits, total)
        total += len(blob)
        if info.filename.endswith("/") and blob:
            raise _block("member_path")
        contents[info.filename] = blob

    # K-10: package relationships → main part (§4.2.3); the member match is the last step
    rels_info = keys.get(KEY_PACKAGE_RELS)
    if rels_info is None or KEY_PACKAGE_RELS in dirs:
        raise _block("main_part:rels_missing")
    rels = _parse_xml(contents[rels_info.filename], "package_rels", limits)
    if rels.tag != "{%s}Relationships" % NS_REL or any(
            ch.tag != "{%s}Relationship" % NS_REL or len(ch) for ch in rels):
        raise _block("main_part:rels_shape")
    types = [ch.get("Type") for ch in rels]
    if TYPE_OFFICE_DOCUMENT_STRICT in types:
        raise _block("main_part:strict")
    main_rels = [ch for ch in rels if ch.get("Type") == TYPE_OFFICE_DOCUMENT]
    if len(main_rels) != 1:
        raise _block(f"main_part:count:{len(main_rels)}")
    rel = main_rels[0]
    if rel.get("TargetMode") not in (None, "Internal"):
        raise _block("main_part:external")
    target = rel.get("Target")
    try:
        segs = resolve_target_segments(target if isinstance(target, str) else "")
    except _NameReject as e:
        raise _block(f"main_part:{e.sub}") from None
    main_key = _segments_to_key(segs)
    main_info = keys.get(main_key)                                              # step 12
    if main_info is None:
        raise _block("main_part:not_found")
    if main_key in dirs:
        raise _block("main_part:directory")

    # K-11: content type of the main part
    ct_info = keys.get(KEY_CONTENT_TYPES)
    if ct_info is None or KEY_CONTENT_TYPES in dirs:
        raise _block("content_type")
    ct = _parse_xml(contents[ct_info.filename], "content_types", limits)
    if ct.tag != "{%s}Types" % NS_CT:
        raise _block("content_type")
    matches = []
    for ch in ct:
        if len(ch):
            raise _block("content_type")
        if ch.tag == "{%s}Default" % NS_CT:
            continue
        if ch.tag != "{%s}Override" % NS_CT:
            raise _block("content_type")
        pn = ch.get("PartName")
        if not isinstance(pn, str) or not pn.startswith("/"):
            raise _block("content_type")
        try:
            pkey = _segments_to_key(resolve_target_segments(pn))
        except _NameReject:
            raise _block("content_type") from None
        if pkey == main_key:
            matches.append(ch.get("ContentType"))
    if matches != [CT_MAIN]:
        raise _block("content_type")

    # K-13: the main part itself
    doc_xml = contents[main_info.filename]
    root = _parse_xml(doc_xml, "main", limits)
    return DocxPackage(source_sha256=sha, byte_size=len(data), main_part_name=main_info.filename,
                       document_xml=doc_xml, member_names=tuple(i.filename for i in infos),
                       document_root=root, limits=limits)
