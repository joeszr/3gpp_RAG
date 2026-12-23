"""Lossless text extraction from Word XML: symbols, superscripts, hyphens, images and OMML -> LaTeX."""
from __future__ import annotations

import re
from collections import Counter
from functools import lru_cache
from typing import Callable

from docx.oxml.ns import qn as _qn

from .text_utils import clean_text

qn = lru_cache(maxsize=None)(_qn)   # called millions of times per document

M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
A_BLIP = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
V_IMAGEDATA = "{urn:schemas-microsoft-com:vml}imagedata"
R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

# Word revision tags to IGNORE (accepting all tracked changes)
SKIP_TAGS = {qn("w:del"), qn("w:moveFrom"), qn("w:delText"), qn("w:instrText"), MC_FALLBACK}

# Superscripts are first emitted as ⟦sup:...⟧ and resolved later, once the notes of the table are known.
SUP_OPEN, SUP_CLOSE = "⟦sup:", "⟧"
SUP_RE = re.compile(r"⟦sup:([^⟧]*)⟧")

# Adobe Symbol encoding (0x20-0xFE) -> Unicode; Word stores these glyphs as U+F000 + code.
_SYMBOL = dict(zip(range(0x20, 0x7F), (
    " !∀#∃%&∋()∗+,−./0123456789:;<=>?"
    "≅ΑΒΧΔΕΦΓΗΙϑΚΛΜΝΟΠΘΡΣΤΥςΩΞΨΖ[∴]⊥_"
    "‾αβχδεφγηιϕκλμνοπθρστυϖωξψζ{|}∼"
)))
_SYMBOL.update(zip(range(0xA1, 0xFF), (
    "ϒ′≤⁄∞ƒ♣♦♥♠↔←↑→↓°±″≥×∝∂•÷≠≡≈…⏐⎯↵"
    "ℵℑℜ℘⊗⊕∅∩∪⊃⊇⊄⊂⊆∈∉∠∇®©™∏√⋅¬∧∨⇔⇐⇑⇒⇓"
    "◊〈®©™∑⎛⎜⎝⎡⎢⎣⎧⎨⎩⎪\ufffd〉∫⌠⎮⌡⎞⎟⎠⎤⎥⎦⎫⎬⎭"
)))
PUA_RE = re.compile("[\ue000-\uf8ff]")


def map_symbol(code: int, font: str, unmapped: Counter) -> str:
    """Map a symbol-font code point to Unicode; unknown glyphs stay visible and are counted."""
    low = code - 0xF000 if code >= 0xF000 else code
    if "wingding" in font.lower() or "webding" in font.lower():
        return "•"
    ch = _SYMBOL.get(low)
    if ch is None:
        unmapped[f"{font or '?'}:{code:04X}"] += 1
        return f"[symbol {code:04X}]"
    return ch


# --------------------------------------------------------------------------- OMML -> LaTeX
_ACCENTS = {"̅": "bar", "̄": "bar", "¯": "bar", "̃": "tilde", "~": "tilde", "̂": "hat", "^": "hat",
            "̇": "dot", "̈": "ddot", "⃗": "vec", "→": "vec", "̆": "breve", "̌": "check"}
_NARY = {"∑": r"\sum", "∏": r"\prod", "∫": r"\int", "⋃": r"\bigcup", "⋂": r"\bigcap", "∬": r"\iint"}
_DELIMS = {"{": r"\{", "}": r"\}", "|": r"\vert ", "‖": r"\Vert ", "⌈": r"\lceil ", "⌉": r" \rceil",
           "⌊": r"\lfloor ", "⌋": r" \rfloor", "〈": r"\langle ", "〉": r" \rangle"}
_FUNCS = {"log", "ln", "exp", "min", "max", "sin", "cos", "tan", "lim", "arg", "det", "mod"}
_TEX_ESC = {"{": r"\{", "}": r"\}", "%": r"\%", "#": r"\#", "_": r"\_", "&": r"\&", "|": r"\vert ", "\\": r"\backslash "}


def _prop(el, prop: str, name: str, default: str | None = None) -> str | None:
    pr = el.find(M + prop)
    node = pr.find(M + name) if pr is not None else None
    return default if node is None else node.get(M + "val", "")


def omml_to_latex(el, unmapped: Counter) -> str:
    """Convert an OMML node to LaTeX, keeping scripts, fractions, delimiters and matrices."""
    def kids(node) -> str:
        return "".join(conv(c) for c in node)

    def part(node, name: str) -> str:
        child = node.find(M + name)
        return kids(child).strip() if child is not None else ""

    def scripts(sub: str, sup: str) -> str:
        return (f"_{{{sub}}}" if sub else "") + (f"^{{{sup}}}" if sup else "")

    def conv(n) -> str:
        if not isinstance(n.tag, str) or n.tag in SKIP_TAGS or n.tag.endswith("Pr"):
            return ""
        t = n.tag
        if t == M + "t":
            raw = PUA_RE.sub(lambda m: map_symbol(ord(m.group()), "Symbol", unmapped), n.text or "")
            return "".join(_TEX_ESC.get(ch, ch) for ch in raw)
        if t == M + "r":
            txt = kids(n)
            return rf"\text{{{txt}}}" if n.find(f"{M}rPr/{M}nor") is not None and re.search(r"\w \w", txt) else txt
        if t == qn("w:sym"):
            return map_symbol(int(n.get(qn("w:char"), "0"), 16), n.get(qn("w:font"), ""), unmapped)
        if t in (M + "sSub", M + "sSup", M + "sSubSup"):
            base = part(n, "e")
            if re.search(r"[+\-−/ ]", base) and not base.startswith(("(", "\\")):
                base = f"{{{base}}}"
            return base + scripts(part(n, "sub"), part(n, "sup"))
        if t == M + "sPre":
            return "{}" + scripts(part(n, "sub"), part(n, "sup")) + part(n, "e")
        if t == M + "f":
            num, den, kind = part(n, "num"), part(n, "den"), _prop(n, "fPr", "type")
            if kind == "noBar":
                return rf"{{{num} \atop {den}}}"
            return f"({num})/({den})" if kind == "lin" else rf"\frac{{{num}}}{{{den}}}"
        if t == M + "d":
            beg, end = _prop(n, "dPr", "begChr", "("), _prop(n, "dPr", "endChr", ")")
            sep = _prop(n, "dPr", "sepChr", "|") or ""
            body = _DELIMS.get(sep, sep).join(kids(e).strip() for e in n.findall(M + "e"))
            return _DELIMS.get(beg, beg) + body + _DELIMS.get(end, end)
        if t == M + "nary":
            ch = _prop(n, "naryPr", "chr", "∫")
            return _NARY.get(ch, ch) + scripts(part(n, "sub"), part(n, "sup")) + f"{{{part(n, 'e')}}}"
        if t == M + "func":
            name = part(n, "fName")
            head = re.match(r"[A-Za-z]+", name)
            if head and head.group() in _FUNCS and head.group() != "mod":
                name = "\\" + name
            return f"{name}{{{part(n, 'e')}}}"
        if t == M + "acc":
            ch = _prop(n, "accPr", "chr", "̂")
            return rf"\{_ACCENTS.get(ch, 'hat')}{{{part(n, 'e')}}}"
        if t == M + "bar":
            cmd = "overline" if _prop(n, "barPr", "pos", "bot") == "top" else "underline"
            return rf"\{cmd}{{{part(n, 'e')}}}"
        if t == M + "rad":
            deg = part(n, "deg")
            return r"\sqrt" + (f"[{deg}]" if deg else "") + f"{{{part(n, 'e')}}}"
        if t in (M + "limLow", M + "limUpp"):
            return part(n, "e") + ("_" if t.endswith("Low") else "^") + f"{{{part(n, 'lim')}}}"
        if t == M + "m":
            rows = [" & ".join(kids(e).strip() for e in mr.findall(M + "e")) for mr in n.findall(M + "mr")]
            return r"\begin{matrix}" + r" \\ ".join(rows) + r"\end{matrix}"
        if t == M + "eqArr":
            rows = [kids(e).strip().replace(r"\&", "&") for e in n.findall(M + "e")]
            return r"\begin{aligned}" + r" \\ ".join(rows) + r"\end{aligned}"
        return kids(n)

    return re.sub(r"\s+", " ", conv(el)).strip()


# --------------------------------------------------------------------------- runs -> text
def _run_format(run) -> tuple[str, str]:
    """Return (script, font), script being 'sup' | 'sub' | ''."""
    script = font = ""
    raised = False
    for pr in run:
        if pr.tag != qn("w:rPr"):
            continue
        for c in pr:   # one pass: this runs for every run of every document
            if c.tag == qn("w:rFonts"):
                font = c.get(qn("w:ascii")) or c.get(qn("w:hAnsi")) or ""
            elif c.tag == qn("w:vertAlign"):
                script = {"superscript": "sup", "subscript": "sub"}.get(c.get(qn("w:val")), "")
            elif c.tag == qn("w:position"):   # text raised by hand, e.g. "m2/s3"
                raised = re.fullmatch(r"[6-9]|\d{2,}", c.get(qn("w:val"), "")) is not None
        break
    return script or ("sup" if raised else ""), font


def extract_text(el, *, unmapped: Counter, image_name: Callable[[str], str | None] | None = None,
                 footnotes: dict[str, str] | None = None) -> tuple[str, list[str]]:
    """
    Extract (text, formulas) from a Word element, accepting tracked changes.
    Superscripts come out as ⟦sup:..⟧ markers; images as [IMG:name]; formulas as $latex$.
    """
    parts: list[str] = []
    formulas: list[str] = []

    def walk(node, script: str, font: str) -> None:
        tag = node.tag
        if not isinstance(tag, str) or tag in SKIP_TAGS or tag == qn("w:rPr") or tag == qn("w:pPr"):
            return
        if tag == M + "oMath":
            tex = omml_to_latex(node, unmapped)
            if tex:
                formulas.append(tex)
                parts.append(f" ${tex}$ ")
            return
        if tag == qn("w:r"):
            script, font = _run_format(node)
        elif tag == qn("w:t"):
            is_wing = "wing" in font.lower()
            emit(PUA_RE.sub(lambda m: map_symbol(ord(m.group()), font if is_wing else "Symbol", unmapped),
                            node.text or ""), script)
            return
        elif tag == qn("w:sym"):
            emit(map_symbol(int(node.get(qn("w:char"), "0"), 16), node.get(qn("w:font"), ""), unmapped), script)
            return
        elif tag == qn("w:noBreakHyphen"):
            emit("-", script)
            return
        elif tag == qn("w:tab"):
            parts.append("\t")
            return
        elif tag in (qn("w:br"), qn("w:cr")):
            parts.append("\n")
            return
        elif tag == qn("w:footnoteReference"):
            if note := (footnotes or {}).get(node.get(qn("w:id"), "")):
                parts.append(f" [FOOTNOTE: {note}] ")
            return
        elif tag in (A_BLIP, V_IMAGEDATA):
            name = image_name(node.get(R_NS + ("embed" if tag == A_BLIP else "id"), "")) if image_name else None
            if name:
                parts.append(f" [IMG:{name}] ")
        for child in node:
            walk(child, script, font)

    def emit(txt: str, script: str) -> None:
        if not txt:
            return
        if script == "sup" and txt.strip():
            parts.append(f"{SUP_OPEN}{txt}{SUP_CLOSE}")
        elif script == "sub" and re.match(r"\d", txt) and parts and re.search(r"\d$", parts[-1]):
            parts.append(f"_{{{txt}}}")   # only where flattening would merge two numbers
        else:
            parts.append(txt)

    walk(el, "", "")
    # Word often splits one superscript over several runs: "9,1" + "4" -> "9,14"
    return clean_text("".join(parts).replace(SUP_CLOSE + SUP_OPEN, "")), formulas
