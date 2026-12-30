"""Minimal PDF text extraction (standard library only).

Chrome's built-in PDF viewer exposes no DOM text, so the bridge downloads the
file (with the browser's cookies) and reads it here. This handles what real
documents use: classic and compressed object streams, FlateDecode / ASCIIHex /
ASCII85 filters, the page tree, simple fonts (WinAnsi/MacRoman + /Differences)
and composite Type0 fonts with ToUnicode CMaps (what Chrome, Word and most
generators emit), and keeps line breaks. It does not do OCR, encryption,
LZW/JBIG2/CCITT images, or exact column layout. For better fidelity install
poppler (`brew install poppler`) or `pypdf`; `read_text` prefers them.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import zlib
from typing import Any, Optional


class PdfError(Exception):
    pass


class Name(str):
    pass


class Op(str):
    pass


class Ref(tuple):
    pass


_WS = b" \t\r\n\x0c\x00"
_DELIM = b"()<>[]{}/%"
_REF_RE = re.compile(rb"(\d+)\s+(\d+)\s+R(?![A-Za-z0-9])")
_NUM_RE = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")


class Parser:
    """Recursive-descent reader for PDF objects and content-stream tokens."""

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.d = data
        self.i = pos

    def skip_ws(self) -> None:
        d, n = self.d, len(self.d)
        while self.i < n:
            c = d[self.i]
            if c in _WS:
                self.i += 1
            elif c == 0x25:  # % comment
                while self.i < n and d[self.i] not in b"\r\n":
                    self.i += 1
            else:
                break

    def eof(self) -> bool:
        self.skip_ws()
        return self.i >= len(self.d)

    def parse(self) -> Any:
        self.skip_ws()
        d = self.d
        if self.i >= len(d):
            raise PdfError("unexpected end of data")
        c = d[self.i]
        if c == 0x2F:  # /
            return self._name()
        if c == 0x28:  # (
            return self._literal()
        if c == 0x3C:  # <
            if d[self.i + 1:self.i + 2] == b"<":
                return self._dict()
            return self._hex()
        if c == 0x5B:  # [
            self.i += 1
            out = []
            while True:
                self.skip_ws()
                if self.i >= len(d):
                    raise PdfError("unterminated array")
                if d[self.i] == 0x5D:
                    self.i += 1
                    return out
                out.append(self.parse())
        if c in b"+-.0123456789":
            m = _REF_RE.match(d, self.i)
            if m:
                self.i = m.end()
                return Ref((int(m.group(1)), int(m.group(2))))
            m = _NUM_RE.match(d, self.i)
            if m:
                self.i = m.end()
                t = m.group(0)
                return float(t) if b"." in t else int(t)
        # bareword: true/false/null or a content-stream operator
        j = self.i
        while j < len(d) and d[j] not in _WS and d[j] not in _DELIM:
            j += 1
        if j == self.i:  # stray delimiter such as ) or > ; step over it
            self.i += 1
            return Op(chr(c))
        word = d[self.i:j].decode("latin-1")
        self.i = j
        if word == "true":
            return True
        if word == "false":
            return False
        if word == "null":
            return None
        return Op(word)

    def _name(self) -> Name:
        d = self.d
        self.i += 1
        j = self.i
        while j < len(d) and d[j] not in _WS and d[j] not in _DELIM:
            j += 1
        raw = d[self.i:j]
        self.i = j
        raw = re.sub(rb"#([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), raw)
        return Name(raw.decode("latin-1"))

    def _literal(self) -> bytes:
        d = self.d
        self.i += 1
        depth, out = 1, bytearray()
        esc = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
        while self.i < len(d):
            c = d[self.i]
            self.i += 1
            if c == 0x5C:  # backslash
                if self.i >= len(d):
                    break
                e = d[self.i]
                self.i += 1
                if e in esc:
                    out.append(esc[e])
                elif 0x30 <= e <= 0x37:  # octal, up to 3 digits
                    v = e - 0x30
                    for _ in range(2):
                        if self.i < len(d) and 0x30 <= d[self.i] <= 0x37:
                            v = v * 8 + d[self.i] - 0x30
                            self.i += 1
                        else:
                            break
                    out.append(v & 0xFF)
                elif e == 13:  # line continuation
                    if self.i < len(d) and d[self.i] == 10:
                        self.i += 1
                elif e == 10:
                    pass
                else:
                    out.append(e)
            elif c == 0x28:
                depth += 1
                out.append(c)
            elif c == 0x29:
                depth -= 1
                if depth == 0:
                    return bytes(out)
                out.append(c)
            else:
                out.append(c)
        return bytes(out)

    def _hex(self) -> bytes:
        d = self.d
        j = d.find(b">", self.i)
        if j < 0:
            raise PdfError("unterminated hex string")
        raw = re.sub(rb"[^0-9A-Fa-f]", b"", d[self.i + 1:j])
        self.i = j + 1
        if len(raw) % 2:
            raw += b"0"
        return bytes.fromhex(raw.decode())

    def _dict(self) -> dict:
        d = self.d
        self.i += 2
        out: dict = {}
        while True:
            self.skip_ws()
            if self.i >= len(d):
                raise PdfError("unterminated dictionary")
            if d[self.i:self.i + 2] == b">>":
                self.i += 2
                return out
            k = self.parse()
            if not isinstance(k, Name):
                continue  # tolerate junk
            out[str(k)] = self.parse()


# ── filters ───────────────────────────────────────────────────────

def _flate(data: bytes) -> bytes:
    try:
        return zlib.decompress(data)
    except zlib.error:
        out = b""
        dec = zlib.decompressobj()
        try:  # truncated or slightly corrupt streams: keep what we can
            for i in range(0, len(data), 256):
                out += dec.decompress(data[i:i + 256])
        except zlib.error:
            pass
        return out


def _ascii85(data: bytes) -> bytes:
    import base64
    data = data.strip()
    if data.startswith(b"<~"):
        data = data[2:]
    if data.endswith(b"~>"):
        data = data[:-2]
    return base64.a85decode(data, adobe=False, ignorechars=b" \t\n\r\x0b\x0c")


class Document:
    def __init__(self, data: bytes) -> None:
        if not data.startswith(b"%PDF") and b"%PDF" not in data[:1024]:
            raise PdfError("not a PDF file")
        self.data = data
        self.objs: dict[int, tuple[Any, Optional[bytes]]] = {}
        self._scan()
        if re.search(rb"/Encrypt\s*(?:\d+\s+\d+\s+R|<<)", data):
            raise PdfError("this PDF is encrypted; open it in Chrome and print/save it unencrypted")

    # -- object loading --------------------------------------------------
    def _scan(self) -> None:
        d = self.data
        for m in re.finditer(rb"(?<![0-9])(\d+)\s+(\d+)\s+obj\b", d):
            num = int(m.group(1))
            p = Parser(d, m.end())
            try:
                val = p.parse()
            except PdfError:
                continue
            stream = None
            p.skip_ws()
            if isinstance(val, dict) and d[p.i:p.i + 6] == b"stream":
                s = p.i + 6
                if d[s:s + 2] == b"\r\n":
                    s += 2
                elif d[s:s + 1] in (b"\n", b"\r"):
                    s += 1
                e = d.find(b"endstream", s)
                if e < 0:
                    e = len(d)
                raw = d[s:e]
                if raw.endswith(b"\r\n"):
                    raw = raw[:-2]
                elif raw.endswith(b"\n") or raw.endswith(b"\r"):
                    raw = raw[:-1]
                stream = raw
            self.objs[num] = (val, stream)
        # compressed object streams
        for num, (val, stream) in list(self.objs.items()):
            if isinstance(val, dict) and val.get("Type") == "ObjStm" and stream is not None:
                try:
                    self._load_objstm(val, self.decode(val, stream))
                except Exception:
                    continue

    def _load_objstm(self, dic: dict, body: bytes) -> None:
        n, first = int(self.res(dic.get("N", 0))), int(self.res(dic.get("First", 0)))
        hdr = Parser(body[:first])
        pairs = []
        for _ in range(n):
            try:
                pairs.append((int(hdr.parse()), int(hdr.parse())))
            except (PdfError, ValueError, TypeError):
                break
        for num, off in pairs:
            if num in self.objs:
                continue
            try:
                self.objs[num] = (Parser(body, first + off).parse(), None)
            except PdfError:
                pass

    def res(self, x: Any, depth: int = 0) -> Any:
        while isinstance(x, Ref) and depth < 20:
            ent = self.objs.get(x[0])
            x = ent[0] if ent else None
            depth += 1
        return x

    def decode(self, dic: dict, raw: bytes) -> bytes:
        filters = self.res(dic.get("Filter"))
        filters = [filters] if isinstance(filters, Name) else [self.res(f) for f in (filters or [])]
        for f in filters:
            f = str(f)
            if f in ("FlateDecode", "Fl"):
                raw = _flate(raw)
            elif f in ("ASCIIHexDecode", "AHx"):
                raw = bytes.fromhex(re.sub(rb"[^0-9A-Fa-f]", b"", raw.split(b">")[0]).decode().ljust(len(raw) // 2 * 2, "0")) if raw else b""
            elif f in ("ASCII85Decode", "A85"):
                raw = _ascii85(raw)
            elif f in ("LZWDecode", "DCTDecode", "JPXDecode", "CCITTFaxDecode", "JBIG2Decode", "RunLengthDecode"):
                return b""  # images / unsupported: no text in them for our purposes
        return raw

    def stream_of(self, ref: Any) -> bytes:
        ent = self.objs.get(ref[0]) if isinstance(ref, Ref) else None
        if not ent or ent[1] is None or not isinstance(ent[0], dict):
            return b""
        return self.decode(ent[0], ent[1])

    # -- pages -----------------------------------------------------------
    def pages(self) -> list[tuple[dict, dict]]:
        root = None
        for m in re.finditer(rb"/Root\s+(\d+)\s+(\d+)\s+R", self.data):
            root = Ref((int(m.group(1)), int(m.group(2))))
        if root is None:
            for num, (v, _) in self.objs.items():
                if isinstance(v, dict) and v.get("Type") == "Catalog":
                    root = Ref((num, 0))
        out: list[tuple[dict, dict]] = []

        def walk(node: Any, inherited: dict, seen: set) -> None:
            node = self.res(node)
            if not isinstance(node, dict) or id(node) in seen:
                return
            seen.add(id(node))
            inh = dict(inherited)
            if "Resources" in node:
                inh["Resources"] = node["Resources"]
            if node.get("Type") == "Pages" or "Kids" in node:
                for k in self.res(node.get("Kids")) or []:
                    walk(k, inh, seen)
            else:
                out.append((node, inh))

        cat = self.res(root)
        if isinstance(cat, dict) and "Pages" in cat:
            walk(cat["Pages"], {}, set())
        if not out:  # damaged tree: take every /Page in object order
            for num in sorted(self.objs):
                v = self.objs[num][0]
                if isinstance(v, dict) and v.get("Type") == "Page":
                    out.append((v, {}))
        return out


# ── fonts ─────────────────────────────────────────────────────────

_GLYPHS = {
    "space": " ", "period": ".", "comma": ",", "hyphen": "-", "minus": "-", "endash": "–", "emdash": "—", "bullet": "•", "colon": ":",
    "semicolon": ";", "quotesingle": "'", "quotedbl": '"', "quoteleft": "‘", "quoteright": "’", "quotedblleft": "“", "quotedblright": "”",
    "parenleft": "(", "parenright": ")", "slash": "/", "backslash": "\\", "ampersand": "&", "at": "@", "percent": "%", "dollar": "$",
    "numbersign": "#", "plus": "+", "equal": "=", "less": "<", "greater": ">", "question": "?", "exclam": "!", "asterisk": "*", "underscore": "_",
    "bracketleft": "[", "bracketright": "]", "braceleft": "{", "braceright": "}", "bar": "|", "asciitilde": "~", "asciicircum": "^", "grave": "`",
    "fi": "fi", "fl": "fl", "ff": "ff", "ffi": "ffi", "ffl": "ffl", "ellipsis": "…", "copyright": "©", "registered": "®", "trademark": "™",
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "degree": "°", "section": "§", "multiply": "×", "divide": "÷", "eacute": "é", "egrave": "è", "agrave": "à", "aacute": "á", "uacute": "ú",
    "oacute": "ó", "iacute": "í", "ntilde": "ñ", "ccedilla": "ç", "udieresis": "ü", "odieresis": "ö", "adieresis": "ä", "germandbls": "ß",
}


def _glyph(name: str) -> str:
    if name in _GLYPHS:
        return _GLYPHS[name]
    if len(name) == 1:
        return name
    m = re.fullmatch(r"uni([0-9A-Fa-f]{4})", name)
    if m:
        return chr(int(m.group(1), 16))
    return ""


class Font:
    def __init__(self, doc: Document, ref: Any) -> None:
        f = doc.res(ref) or {}
        self.two_byte = str(doc.res(f.get("Subtype"))) == "Type0"
        self.map: dict[int, str] = {}
        self.codelen = 2 if self.two_byte else 1
        self.has_unicode = False
        self.widths: dict[int, float] = {}   # code (== CID for Identity CMaps) -> advance in 1/1000 em
        self.dw = 500.0                       # default when a glyph has no listed width
        self._load_widths(doc, f)
        tu = f.get("ToUnicode")
        if tu is not None:
            self._cmap(doc.stream_of(tu))
        if not self.map:
            self._simple_encoding(doc, f)

    def _load_widths(self, doc: Document, f: dict) -> None:
        def num(x: Any, default: float = 0.0) -> float:
            x = doc.res(x)
            return float(x) if isinstance(x, (int, float)) else default
        try:
            if self.two_byte:
                desc = doc.res((doc.res(f.get("DescendantFonts")) or [None])[0]) or {}
                self.dw = num(desc.get("DW"), 1000.0)
                w = [doc.res(x) for x in (doc.res(desc.get("W")) or [])]
                i = 0
                while i < len(w):
                    first = w[i]
                    nxt = w[i + 1] if i + 1 < len(w) else None
                    if isinstance(nxt, list):                       # c [w1 w2 ...]
                        for k, wv in enumerate(nxt):
                            self.widths[int(num(first)) + k] = num(wv)
                        i += 2
                    elif i + 2 < len(w):                            # c_first c_last w
                        for c in range(int(num(first)), min(int(num(nxt)), int(num(first)) + 65535) + 1):
                            self.widths[c] = num(w[i + 2])
                        i += 3
                    else:
                        break
            else:
                first = int(num(f.get("FirstChar")))
                for k, wv in enumerate(doc.res(f.get("Widths")) or []):
                    self.widths[first + k] = num(wv)
                fd = doc.res(f.get("FontDescriptor")) or {}
                self.dw = num(fd.get("MissingWidth"), 0.0) or 500.0
        except (TypeError, ValueError, IndexError):
            pass

    def _cmap(self, body: bytes) -> None:
        text = body.decode("latin-1")
        m = re.search(r"begincodespacerange\s*<([0-9A-Fa-f]+)>", text)
        if m:
            self.codelen = max(1, len(m.group(1)) // 2)

        def u(h: str) -> str:
            try:
                return bytes.fromhex(h).decode("utf-16-be", errors="ignore")
            except ValueError:
                return ""

        for blk in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
            for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", blk):
                self.map[int(src, 16)] = u(dst)
        for blk in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
            for lo, hi, rest in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(\[[^\]]*\]|<[0-9A-Fa-f]*>)", blk):
                a, b = int(lo, 16), int(hi, 16)
                if b - a > 65535:
                    continue
                if rest.startswith("["):
                    for k, dst in enumerate(re.findall(r"<([0-9A-Fa-f]*)>", rest)):
                        self.map[a + k] = u(dst)
                else:
                    base = u(rest.strip("<>"))
                    for k in range(b - a + 1):
                        self.map[a + k] = (base[:-1] + chr(ord(base[-1]) + k)) if base else ""
        self.has_unicode = bool(self.map)

    def _simple_encoding(self, doc: Document, f: dict) -> None:
        enc = doc.res(f.get("Encoding"))
        base = "cp1252"
        diffs: dict[int, str] = {}
        if isinstance(enc, Name):
            base = "mac_roman" if "Mac" in str(enc) else "cp1252"
        elif isinstance(enc, dict):
            be = doc.res(enc.get("BaseEncoding"))
            base = "mac_roman" if be and "Mac" in str(be) else "cp1252"
            code = 0
            for it in doc.res(enc.get("Differences")) or []:
                it = doc.res(it)
                if isinstance(it, (int, float)):
                    code = int(it)
                elif isinstance(it, Name):
                    diffs[code] = _glyph(str(it))
                    code += 1
        if self.two_byte:
            return  # Type0 without ToUnicode: no reliable mapping
        for c in range(256):
            if c in diffs:
                self.map[c] = diffs[c]
            else:
                try:
                    self.map[c] = bytes([c]).decode(base)
                except UnicodeDecodeError:
                    self.map[c] = ""

    def decode(self, s: bytes) -> str:
        return "".join(t for t, _, _ in self.glyphs(s))

    def glyphs(self, s: bytes) -> list:
        """[(unicode text, code, advance in 1/1000 em)] for each character code in `s`."""
        out = []
        step = self.codelen
        for i in range(0, len(s) - step + 1, step):
            code = int.from_bytes(s[i:i + step], "big")
            out.append((self.map.get(code, ""), code, self.widths.get(code, self.dw)))
        return out


# ── content streams ───────────────────────────────────────────────

def _page_text(doc: Document, page: dict, inherited: dict, fonts_cache: dict) -> tuple[str, bool]:
    resources = doc.res(page.get("Resources", inherited.get("Resources"))) or {}
    fontres = doc.res(resources.get("Font")) or {}
    contents = doc.res(page.get("Contents"))
    refs = contents if isinstance(contents, list) else [page.get("Contents")]
    data = b"\n".join(doc.stream_of(r) for r in refs if r is not None)
    fonts: dict[str, Font] = {}

    def font(name: str) -> Optional[Font]:
        if name not in fonts:
            ref = fontres.get(name)
            if ref is None:
                return None
            key = ref[0] if isinstance(ref, Ref) else id(ref)
            if key not in fonts_cache:
                fonts_cache[key] = Font(doc, ref)
            fonts[name] = fonts_cache[key]
        return fonts[name]

    lines: list[str] = []
    cur: list[str] = []
    # Text state. tlm = text line matrix [a b c d e f]; x = pen x in user space (advanced as glyphs are
    # shown, using the font's glyph widths); end_x/last_y = where the last text ended / sat, kept across
    # BT blocks so a new run is joined or broken by *position*: next to the previous text with no gap →
    # same word (kerning splits words into runs in Chrome/Skia PDFs); a word-sized gap → a space; the
    # same x-band on a different y → a new line; jumping back left on the same line → a new cell.
    st = {"font": None, "size": 10.0, "tlm": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0], "x": 0.0, "end_x": None, "last_y": None,
          "tc": 0.0, "tw": 0.0, "tz": 1.0, "tl": 0.0, "unmapped": False}

    def newline() -> None:
        text = "".join(cur).strip()
        if text:
            lines.append(text)
        cur.clear()

    def eff() -> float:
        a, b = st["tlm"][0], st["tlm"][1]
        return max(0.5, st["size"] * (abs(a) if abs(b) < 1e-6 else (a * a + b * b) ** 0.5))

    def set_line(m: list) -> None:
        st["tlm"] = m
        st["x"] = m[4]

    def translate(tx: float, ty: float) -> None:
        a, b, c, d, e, f = st["tlm"]
        set_line([a, b, c, d, e + tx * a + ty * c, f + tx * b + ty * d])

    def show(raw: bytes, force_nl: bool = False) -> None:
        f = st["font"]
        if f is None:
            return
        glyphs = f.glyphs(raw)
        text = "".join(t for t, _, _ in glyphs)
        a = st["tlm"][0]
        advance = 0.0
        for t, code, w in glyphs:
            advance += (w / 1000.0 * st["size"] + st["tc"] + (st["tw"] if (code == 32 and f.codelen == 1) else 0.0)) * st["tz"]
        if not text:
            if raw:
                st["unmapped"] = True
            st["x"] += advance * a
            return
        y, e = st["tlm"][5], eff()
        new_line = force_nl or (st["last_y"] is not None and abs(y - st["last_y"]) > max(1.0, e * 0.4))
        if not new_line and cur and st["end_x"] is not None and abs(st["tlm"][1]) < 1e-6:
            gap = st["x"] - st["end_x"]
            if gap < -2 * e:
                new_line = True                       # jumped back left on the same line: next cell/column
            elif gap > 0.15 * e and not cur[-1].endswith((" ", "\u00a0")) and not text.startswith(" "):
                cur.append(" ")                       # a word-sized gap between runs
        if new_line:
            newline()
        cur.append(text)
        st["last_y"] = y
        st["x"] += advance * a
        st["end_x"] = st["x"]

    p = Parser(data)
    operands: list = []
    try:
        while not p.eof():
            tok = p.parse()
            if not isinstance(tok, Op):
                operands.append(tok)
                if len(operands) > 512:
                    operands = operands[-64:]
                continue
            op, args = str(tok), operands
            operands = []
            nums = [float(x) for x in args if isinstance(x, (int, float)) and not isinstance(x, bool)]
            if op == "BT":
                set_line([1.0, 0.0, 0.0, 1.0, 0.0, 0.0])
            elif op == "Tf" and len(args) >= 2:
                st["font"] = font(str(args[-2])) if isinstance(args[-2], Name) else None
                st["size"] = abs(nums[-1]) if nums else 10.0
            elif op == "Tm" and len(nums) >= 6:
                set_line(nums[-6:])
            elif op == "Td" and len(nums) >= 2:
                translate(nums[-2], nums[-1])
            elif op == "TD" and len(nums) >= 2:
                st["tl"] = -nums[-1]
                translate(nums[-2], nums[-1])
            elif op == "T*":
                translate(0.0, -st["tl"] if st["tl"] else -st["size"] * 1.2)
            elif op == "TL" and nums:
                st["tl"] = nums[-1]
            elif op == "Tc" and nums:
                st["tc"] = nums[-1]
            elif op == "Tw" and nums:
                st["tw"] = nums[-1]
            elif op == "Tz" and nums:
                st["tz"] = nums[-1] / 100.0
            elif op == "Tj" and args and isinstance(args[-1], bytes):
                show(args[-1])
            elif op in ("'", '"') and args and isinstance(args[-1], bytes):
                if op == '"' and len(nums) >= 2:
                    st["tw"], st["tc"] = nums[-2], nums[-1]
                translate(0.0, -st["tl"] if st["tl"] else -st["size"] * 1.2)
                show(args[-1], force_nl=True)
            elif op == "TJ" and args and isinstance(args[-1], list):
                for it in args[-1]:
                    if isinstance(it, bytes):
                        show(it)
                    elif isinstance(it, (int, float)):
                        st["x"] -= it / 1000.0 * st["size"] * st["tz"] * st["tlm"][0]   # kerning / spacing adjustment
    except PdfError:
        pass
    newline()
    return "\n".join(lines), st["unmapped"]


def extract_pages(data: bytes) -> list[str]:
    """Text of each page using the built-in parser."""
    doc = Document(data)
    cache: dict = {}
    pages, unmapped_any = [], False
    for page, inherited in doc.pages():
        text, unm = _page_text(doc, page, inherited, cache)
        pages.append(text)
        unmapped_any = unmapped_any or unm
    if not any(pages):
        if not doc.pages():
            raise PdfError("could not find any pages in this PDF")
        raise PdfError("no extractable text (a scanned/image-only PDF, or fonts with no Unicode mapping); OCR would be needed")
    return pages


def read_text(data: bytes, pages: bool = False) -> Any:
    """Best available extraction: pdftotext, then pypdf, then the built-in parser.
    Returns the text, or (with pages=True) {"pages": [...], "method": ...}."""
    exe = shutil.which("pdftotext")
    if exe:
        try:
            with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
                f.write(data)
                f.flush()
                out = subprocess.run([exe, "-layout", "-enc", "UTF-8", f.name, "-"], capture_output=True, timeout=60)
            if out.returncode == 0 and out.stdout.strip():
                pgs = out.stdout.decode("utf-8", "replace").split("\f")
                pgs = [p.rstrip() for p in pgs if p.strip()]
                return {"pages": pgs, "method": "pdftotext"} if pages else "\n\n".join(pgs)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        import io
        from pypdf import PdfReader  # type: ignore
        pgs = [(pg.extract_text() or "").strip() for pg in PdfReader(io.BytesIO(data)).pages]
        if any(pgs):
            return {"pages": pgs, "method": "pypdf"} if pages else "\n\n".join(pgs)
    except Exception:  # noqa: BLE001 — not installed, or it choked: fall through
        pass
    pgs = extract_pages(data)
    return {"pages": pgs, "method": "builtin"} if pages else "\n\n".join(pgs)
