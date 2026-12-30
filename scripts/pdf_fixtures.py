"""Hand-built PDFs for tests."""
import zlib

def build(objs, root=1, trailer_extra=b"", compress_streams=True):
    """objs: {num: bytes body ('<<...>>' or stream tuple (dict_bytes, data))}"""
    out = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
    for num, body in sorted(objs.items()):
        out += f"{num} 0 obj\n".encode()
        if isinstance(body, tuple):
            d, data = body
            if compress_streams:
                data = zlib.compress(data)
                d = d.replace(b">>", b" /Filter /FlateDecode >>", 1) if b"/Filter" not in d else d
            d = d.replace(b">>", b" /Length %d >>" % len(data), 1)
            out += d + b"\nstream\n" + data + b"\nendstream"
        else:
            out += body
        out += b"\nendobj\n"
    out += b"trailer\n<< /Root %d 0 R /Size %d %s >>\n%%%%EOF\n" % (root, max(objs) + 1, trailer_extra)
    return bytes(out)

def simple_pdf():
    content = (b"BT /F1 12 Tf 72 720 Td (Hello, PDF world!) Tj 0 -16 Td (Second line with \\(parens\\) and \\\\ backslash) Tj "
               b"T* (Third via T-star) Tj ET "
               b"BT /F1 12 Tf 72 600 Td [(Kern)-30(ed)-400(words)] TJ ET")
    return build({
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R 6 0 R] /Count 2 /Resources << /Font << /F1 5 0 R >> >> >>",
        3: b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>",
        4: (b"<< >>", content),
        5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        6: b"<< /Type /Page /Parent 2 0 R /Contents 7 0 R >>",
        7: (b"<< >>", b"BT /F1 12 Tf 72 720 Td (Page two caf\\351 \\223quoted\\224) Tj ET"),
    })

CMAP = b"""/CIDInit /ProcSet findresource begin 12 dict begin begincmap
1 begincodespacerange <0000> <FFFF> endcodespacerange
2 beginbfchar <0001> <0048> <0002> <0069> endbfchar
2 beginbfrange <0010> <0012> <0041> <0020> <0021> [<0057> <006F>] endbfrange
endcmap end end"""

def type0_pdf():
    # glyphs: 0001=H 0002=i 0010..0012=A,B,C 0020=W 0021=o
    content = (b"1 0 0 -1 0 800 cm BT /F4 12 Tf 1 0 0 -1 72 100 Tm [<00010002>] TJ ET "      # "Hi"
               b"BT /F4 12 Tf 1 0 0 -1 72 130 Tm <001000110012> Tj ET "                       # "ABC"
               b"BT /F4 12 Tf 1 0 0 -1 72 160 Tm <00200021> Tj 1 0 0 -1 120 160 Tm <00010002> Tj ET")  # "Wo" + "Hi" same line
    return build({
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Resources << /Font << /F4 5 0 R >> >> >>",
        4: (b"<< >>", content),
        5: b"<< /Type /Font /Subtype /Type0 /BaseFont /X /Encoding /Identity-H /DescendantFonts [6 0 R] /ToUnicode 7 0 R >>",
        6: b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /X /CIDToGIDMap /Identity >>",
        7: (b"<< >>", CMAP),
    })

def objstm_pdf():
    """Catalog, pages, page and font live inside a compressed object stream."""
    inner = [(1, b"<< /Type /Catalog /Pages 2 0 R >>"), (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
             (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"),
             (5, b"<< /Type /Font /Subtype /Type1 /BaseFont /Times-Roman >>")]
    header, body, off = b"", b"", 0
    for num, b in inner:
        header += b"%d %d " % (num, off)
        body += b + b"\n"
        off += len(b) + 1
    data = header + body
    return build({
        8: (b"<< /Type /ObjStm /N %d /First %d >>" % (len(inner), len(header)), data),
        4: (b"<< >>", b"BT /F1 12 Tf 72 700 Td (Compressed object stream works) Tj ET"),
    }, root=1)

def encrypted_pdf():
    return build({1: b"<< /Type /Catalog /Pages 2 0 R >>", 2: b"<< /Type /Pages /Kids [] /Count 0 >>"}, trailer_extra=b"/Encrypt << /Filter /Standard >>")

def image_only_pdf():
    return build({
        1: b"<< /Type /Catalog /Pages 2 0 R >>", 2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Resources << >> >>",
        4: (b"<< >>", b"q 100 0 0 100 0 0 cm /Im1 Do Q"),
    })


def kerned_pdf():
    """Skia/Chrome style: words split into separately positioned runs. Positions + glyph widths decide
    whether a run continues a word (no gap), starts a new word (gap), or starts a new column."""
    widths = b"[250 " + b" ".join([b"500"] * 94) + b"]"          # chars 32..126: space 250, everything else 500
    content = (b"BT /F1 10 Tf "
               b"1 0 0 1 72 700 Tm (T) Tj 1 0 0 1 77 700 Tm (uesday) Tj 1 0 0 1 107 700 Tm (.) Tj "          # T|uesday|.  -> "Tuesday."
               b"1 0 0 1 72 680 Tm (Hello) Tj 1 0 0 1 102 680 Tm (world) Tj "                               # gap of 5 = 0.5em -> "Hello world"
               b"1 0 0 1 72 660 Tm (Col1) Tj 1 0 0 1 200 660 Tm (Col2) Tj 1 0 0 1 72 660 Tm (again) Tj "     # same y, jump back left -> new line
               b"ET "
               b"BT /F1 10 Tf 72 640 Td [(Wo)-20(rd)-500(spaced)] TJ ET")                                    # small kern joins, big one splits
    return build({
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        4: (b"<< >>", content),
        5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /FirstChar 32 /LastChar 126 /Widths " + widths + b" >>",
    })


def type0_widths_pdf():
    """Composite font with a /W array and /DW; Skia-style runs on one line."""
    content = (b"BT /F4 12 Tf 1 0 0 -1 72 100 Tm <00010002> Tj "                   # "Hi"   widths 500+500 -> ends x=84
               b"1 0 0 -1 84 100 Tm <0010> Tj "                                    # "A" right at the end -> "HiA"
               b"1 0 0 -1 100 100 Tm <0011> Tj ET")                                # gap 16 > 0.15em -> "HiA B"
    return build({
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Resources << /Font << /F4 5 0 R >> >> >>",
        4: (b"<< >>", content),
        5: b"<< /Type /Font /Subtype /Type0 /BaseFont /X /Encoding /Identity-H /DescendantFonts [6 0 R] /ToUnicode 7 0 R >>",
        6: b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /X /CIDToGIDMap /Identity /DW 1000 /W [1 [500 500] 16 17 600] >>",
        7: (b"<< >>", CMAP),
    })
