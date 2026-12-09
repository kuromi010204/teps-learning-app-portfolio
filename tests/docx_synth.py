"""Synthetic DOCX packages for the DOCX parser tests (S1). Every text is invented for the tests; nothing here comes
from a real document. Packages are built in memory (bytes) and written only below a test's `tmp_path`; no .docx
file is ever stored in the repository.

The ZIP writer is hand-made so that tests can produce broken containers on purpose (encryption flag, ZIP64 extra
field, wrong CRC or sizes, prefixed data, mismatching local headers, ...).
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
X_NS = "urn:example:synthetic-only"            # an invented namespace for "unknown element" tests
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
OD_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
CT_MAIN = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"

# --------------------------------------------------------------------------------------------- XML fragments


def t(text: str, preserve: bool = True) -> str:
    sp = ' xml:space="preserve"' if preserve else ""
    return f"<w:t{sp}>{escape(text)}</w:t>"


def r(*inner: str, rpr: str = "") -> str:
    """A run; plain strings are wrapped in w:t, strings starting with '<' are inserted as XML."""
    parts = [x if x.startswith("<") else t(x) for x in inner]
    return f"<w:r>{f'<w:rPr>{rpr}</w:rPr>' if rpr else ''}{''.join(parts)}</w:r>"


def p(*inner: str, ppr: str = "") -> str:
    """A paragraph; plain strings become one run each, XML strings are inserted as they are."""
    parts = [x if x.startswith("<") else r(x) for x in inner]
    return f"<w:p>{f'<w:pPr>{ppr}</w:pPr>' if ppr else ''}{''.join(parts)}</w:p>"


def tbl(rows: list[list[list[str]]], tblpr: str = "") -> str:
    """rows → cells → paragraphs (XML strings)."""
    out = [f"<w:tbl><w:tblPr>{tblpr}</w:tblPr><w:tblGrid/>"]
    for row in rows:
        out.append("<w:tr>")
        for cell in row:
            out.append("<w:tc><w:tcPr/>" + "".join(cell) + "</w:tc>")
        out.append("</w:tr>")
    out.append("</w:tbl>")
    return "".join(out)


def document(body: str, *, sect: bool = True, decl: bool = True) -> bytes:
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' if decl else ""
    sect_xml = "<w:sectPr><w:pgSz w:w=\"12240\" w:h=\"15840\"/></w:sectPr>" if sect else ""
    return (f'{head}<w:document xmlns:w="{W_NS}" xmlns:mc="{MC_NS}" xmlns:x="{X_NS}">'
            f"<w:body>{body}{sect_xml}</w:body></w:document>").encode("utf-8")


def rels(target: str = "word/document.xml", *, extra: str = "", mode: str | None = None,
         rtype: str = OD_TYPE) -> bytes:
    m = f" TargetMode={quoteattr(mode)}" if mode is not None else ""
    return (f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{REL_NS}">'
            f'<Relationship Id="rId1" Type={quoteattr(rtype)} Target={quoteattr(target)}{m}/>{extra}'
            f"</Relationships>").encode("utf-8")


def content_types(part: str = "/word/document.xml", ctype: str = CT_MAIN, *, extra: str = "") -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8"?><Types xmlns="{CT_NS}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f"<Override PartName={quoteattr(part)} ContentType={quoteattr(ctype)}/>{extra}</Types>").encode("utf-8")


def core_props(creator: str = "Synthetic Author") -> bytes:
    return ('<?xml version="1.0" encoding="UTF-8"?><cp:coreProperties '
            'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            f'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:creator>{escape(creator)}</dc:creator>'
            "</cp:coreProperties>").encode("utf-8")


# ------------------------------------------------------------------------------------------------- ZIP writer

@dataclass
class Entry:
    name: str | bytes
    data: bytes
    method: int = 8                    # 0 stored, 8 deflate, anything else for "unsupported method" tests
    flags: int = 0
    level: int = 6
    crc: int | None = None             # overrides (central and local) for broken packages
    file_size: int | None = None
    compress_size: int | None = None
    extra: bytes = b""
    local_name: str | bytes | None = None
    local_crc: int | None = None
    raw_compressed: bytes | None = None
    _comp: bytes = field(default=b"", repr=False)


def _deflate(data: bytes, level: int) -> bytes:
    c = zlib.compressobj(level, zlib.DEFLATED, -15)
    return c.compress(data) + c.flush()


def zip_bytes(entries: list[Entry], *, prefix: bytes = b"", comment: bytes = b"", eocd_override: dict | None = None,
              trailing: bytes = b"") -> bytes:
    """A ZIP archive with full control over every header field."""
    out = bytearray(prefix)
    central = bytearray()
    for e in entries:
        name = e.name.encode("utf-8") if isinstance(e.name, str) else e.name
        lname = name if e.local_name is None else (
            e.local_name.encode("utf-8") if isinstance(e.local_name, str) else e.local_name)
        if e.raw_compressed is not None:
            comp = e.raw_compressed
        elif e.method == 0:
            comp = e.data
        else:
            comp = _deflate(e.data, e.level)
        crc = zlib.crc32(e.data) & 0xFFFFFFFF if e.crc is None else e.crc
        lcrc = crc if e.local_crc is None else e.local_crc
        usize = len(e.data) if e.file_size is None else e.file_size
        csize = len(comp) if e.compress_size is None else e.compress_size
        offset = len(out)
        out += struct.pack("<4sHHHHHIIIHH", b"PK\x03\x04", 20, e.flags, e.method, 0, 0x21, lcrc, csize, usize,
                           len(lname), len(e.extra))
        out += lname + e.extra + comp
        central += struct.pack("<4sHHHHHHIIIHHHHHII", b"PK\x01\x02", 20, 20, e.flags, e.method, 0, 0x21, crc,
                               csize, usize, len(name), len(e.extra), 0, 0, 0, 0, offset)
        central += name + e.extra
    cd_off = len(out)
    out += central
    f = {"disk": 0, "cd_disk": 0, "n_this": len(entries), "n_total": len(entries), "cd_size": len(central),
         "cd_off": cd_off, "clen": len(comment)}
    f.update(eocd_override or {})
    out += struct.pack("<4sHHHHIIH", b"PK\x05\x06", f["disk"], f["cd_disk"], f["n_this"], f["n_total"],
                       f["cd_size"], f["cd_off"], f["clen"]) + comment
    return bytes(out) + trailing


def package_entries(doc: bytes | None = None, *, main: str = "word/document.xml", rels_xml: bytes | None = None,
                    ct_xml: bytes | None = None, props: bytes | None = None, level: int = 6,
                    extra: list[Entry] | None = None) -> list[Entry]:
    doc = document(p("Synthetic sentence one.")) if doc is None else doc
    ents = [Entry("[Content_Types].xml", content_types("/" + main) if ct_xml is None else ct_xml, level=level),
            Entry("_rels/.rels", rels(main) if rels_xml is None else rels_xml, level=level),
            Entry(main, doc, level=level)]
    if props is not None:
        ents.append(Entry("docProps/core.xml", props, level=level))
    return ents + list(extra or [])


def package(doc: bytes | None = None, **kw) -> bytes:
    return zip_bytes(package_entries(doc, **kw))


def write(tmp_path: Path, data: bytes, name: str = "synthetic_input.docx") -> Path:
    path = Path(tmp_path) / name
    path.write_bytes(data)
    return path


def two_letter_bytes(n: int, seed: int = 7) -> bytes:
    """n bytes over the alphabet {a, b} (about 1 bit of entropy per byte): deflate shrinks it about 7-8 times,
    which keeps the ratio far below 100 while the input stays small."""
    import random
    raw = random.Random(seed).randbytes(n)
    return raw.translate(bytes((0x61 + (i & 1)) for i in range(256)))
