"""Enterprise DOCX cleaner for 3GPP specs (multi-part + tracked changes) & lab docs."""
from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any

from docx import Document
from lxml import etree
from docx.oxml.ns import qn as _qn

from .notes import (
    attach,
    is_note,
    join_bare_heads,
    link_notes,
    render_superscripts,
    split_notes,
    strip_markers,
    text_refs,
)
from .ooxml_text import A_BLIP, R_NS, SKIP_TAGS, V_IMAGEDATA, extract_text
from .schema import ChangeHistoryEntry, CleanElement
from .text_utils import (
    SPEC_HDR_RE,
    classify_experiment_section,
    clean_text,
    compute_norm_hash,
    extract_cross_refs,
)

qn = lru_cache(maxsize=None)(_qn)   # called millions of times per document

# 3GPP clause numbers: 6.2G.1, 6.2E.2.1A.2.1, 9.A, 6.5.A.2.2.4, F10.1, 5.3.1a
CLAUSE_RE = re.compile(
    r"^((?!\d[GD]\s)(?:\d{1,2}[A-Z]{0,2}|[A-Z]\d{0,2}(?=\.))"
    r"(?:\.(?:\d+[A-Za-z]{0,2}\d{0,2}|[A-Z]))*)[\t ]+(\S.*)$"
)
ANNEX_RE = re.compile(r"^Annex\s+([A-Z])\b", re.I)
IMG_RE = re.compile(r"\s*\[IMG:[^\]]+\]\s*")
CN_HEAD_RE = re.compile(
    r"^(第[一二三四五六七八九十百\d]+[章节部分]|[一二三四五六七八九十]+、|"
    r"（[一二三四五六七八九十]+）|实验[一二三四五六七八九十\d]+)"
)
CAPTION_RE = re.compile(r"^(Table|Figure|表|图)\s*[\dA-Z][\w.\-]*", re.I)
STEP_RE = re.compile(r"^(\d{1,2}[.、)）](?!\d)|[（(]\d{1,2}[)）]|步骤\s*\d+|Step\s*\d+)", re.I)
ABBR_HEAD_RE = re.compile(r"abbreviation|缩略语|缩写", re.I)

# Boilerplate top-level headings to skip in 3GPP body
SKIP_HEADING_RE = re.compile(
    r"^(contents|table of contents|foreword|intellectual property rights|"
    r"modal verbs terminology|history|3gpp\s+t[sr]\s+\d)\b",
    re.I,
)
CHANGE_HISTORY_RE = re.compile(r"change\s+history", re.I)
TOC_LINE_RE = re.compile(r"^.+?\t+\d+\s*$")


def _build_style_cache(doc: Document) -> dict[str, tuple[str, int | None]]:
    """Build O(1) lookup table: style_id -> (style_name_lower, outline_level)."""
    styles_el = doc.styles.element
    raw: dict[str, tuple[str, int | None, str | None]] = {}
    for st in styles_el.findall(qn("w:style")):
        sid = st.get(qn("w:styleId"))
        if not sid:
            continue
        name_el = st.find(qn("w:name"))
        sname = (name_el.get(qn("w:val"), "") if name_el is not None else sid).lower()
        ol_val: int | None = None
        pPr = st.find(qn("w:pPr"))
        if pPr is not None:
            ol = pPr.find(qn("w:outlineLvl"))
            if ol is not None:
                try:
                    v = int(ol.get(qn("w:val")))
                    ol_val = v if v < 9 else None
                except ValueError:
                    pass
        if ol_val is None:
            m = re.match(r"^(heading|标题)\s*(\d)", sname)
            if m:
                ol_val = int(m.group(2)) - 1
            elif sname in ("h1", "h2", "h3", "h4", "h5", "h6"):
                ol_val = int(sname[1]) - 1
            elif sname in ("h8", "za"):
                ol_val = 0
        based = st.find(qn("w:basedOn"))
        parent_id = based.get(qn("w:val")) if based is not None else None
        raw[sid] = (sname, ol_val, parent_id)

    resolved: dict[str, tuple[str, int | None]] = {}
    for sid, (sname, ol_val, parent_id) in raw.items():
        if sname.startswith("toc"):
            resolved[sid] = (sname, None)
            continue
        cur_ol = ol_val
        cur_p = parent_id
        seen = {sid}
        while cur_ol is None and cur_p and cur_p not in seen and cur_p in raw:
            seen.add(cur_p)
            p_name, p_ol, next_p = raw[cur_p]
            if p_name.startswith("toc"):
                cur_ol = None
                break
            cur_ol = p_ol
            cur_p = next_p
        resolved[sid] = (sname, cur_ol)
    return resolved


def _p_style_info(p_el, style_cache: dict[str, tuple[str, int | None]]) -> tuple[str, int | None]:
    """O(1) style name and outline level from paragraph XML."""
    pPr = p_el.find(qn("w:pPr"))
    sname = ""
    ol_val: int | None = None
    if pPr is not None:
        ol = pPr.find(qn("w:outlineLvl"))
        if ol is not None:
            try:
                v = int(ol.get(qn("w:val")))
                ol_val = v if v < 9 else None
            except ValueError:
                pass
        pStyle = pPr.find(qn("w:pStyle"))
        if pStyle is not None:
            sid = pStyle.get(qn("w:val"), "")
            cached = style_cache.get(sid)
            if cached is not None:
                sname = cached[0]
                if ol_val is None:
                    ol_val = cached[1]
            else:
                sname = sid.lower()
    if sname.startswith("toc") or "contents" in sname:
        return sname, None
    return sname, ol_val


def _is_toc_paragraph_fast(sname: str, text: str) -> bool:
    if sname.startswith("toc") or "contents" in sname:
        return True
    if TOC_LINE_RE.match(text):
        return True
    return False


def _is_bold_line_fast(p_el) -> bool:
    has_text = False
    for r in p_el.findall(qn("w:r")):
        t = "".join(x.text or "" for x in r.findall(qn("w:t"))).strip()
        if not t:
            continue
        has_text = True
        rPr = r.find(qn("w:rPr"))
        if rPr is None:
            return False
        b = rPr.find(qn("w:b"))
        if b is None or b.get(qn("w:val"), "true").lower() in ("0", "false"):
            return False
    return has_text


def _heading_level_fast(p_el, sname: str, ol_val: int | None, text: str, domain: str) -> int | None:
    if _is_toc_paragraph_fast(sname, text):
        return None
    if ol_val is not None:
        return ol_val
    if domain == "experiment" and len(text) <= 45 and _is_bold_line_fast(p_el):
        if m := CLAUSE_RE.match(text):
            return m.group(1).count(".")
        if CN_HEAD_RE.match(text):
            return 0 if text.startswith("第") else 1
        if len(text) <= 16 and not text.endswith(("。", "；", ".", ":")):
            return 1
    if domain == "3gpp" and re.match(r"^Annex\s+[A-Z]\s*(\(|:|\s)", text):
        return 0
    return None


def _push_heading(stack: list[tuple[int, str]], lvl: int, text: str, domain: str) -> None:
    """
    Push a heading. For 3GPP the clause number decides the hierarchy, not the Word style
    (annexes use "heading 8/9" and some clauses carry a wrong outline level).
    """
    m = CLAUSE_RE.match(text) if domain == "3gpp" else None
    if domain == "3gpp" and ANNEX_RE.match(text):
        stack[:] = [(0, text)]
        return
    if m:
        num = m.group(1)
        lvl = num.count(".")
        annex = ANNEX_RE.match(stack[0][1]) if stack else None
        # Numeric clauses inside an annex (e.g. ITU templates) stay under that annex
        keep_annex = bool(annex) and (num[0].isdigit() or num[0] == annex.group(1).upper())
        if num[0].isdigit() and keep_annex:
            lvl += 1

        def is_parent(i: int, item: tuple[int, str]) -> bool:
            if i == 0 and annex:
                return keep_annex
            p = CLAUSE_RE.match(item[1])
            return num.startswith(p.group(1) + ".") if p else item[0] < lvl and i > 0

        while stack and not is_parent(len(stack) - 1, stack[-1]):
            stack.pop()
    else:
        while stack and stack[-1][0] >= lvl:
            stack.pop()
    stack.append((lvl, text))


def _store_image(part, image_dir: Path | None, rel_prefix: str) -> str:
    """Write an embedded image once (content-addressed) and return its relative path."""
    name = hashlib.md5(part.blob).hexdigest()[:12] + (Path(part.partname).suffix.lower() or ".bin")
    if image_dir is None:
        return name
    dst = image_dir / name
    if not dst.exists():
        image_dir.mkdir(parents=True, exist_ok=True)
        # Atomic: several documents may store the same figure at the same time
        tmp = dst.with_name(f"{name}.{os.getpid()}.tmp")
        tmp.write_bytes(part.blob)
        try:
            os.replace(tmp, dst)
        except PermissionError:
            tmp.unlink(missing_ok=True)
            if not dst.exists():
                raise
    return f"{rel_prefix}/{name}"


def _children_any(body):
    """Body blocks in order, looking through content controls."""
    for c in body:
        if c.tag == qn("w:sdt"):
            content = c.find(qn("w:sdtContent"))
            if content is not None:
                yield from _children_any(content)
        else:
            yield c


def _children(el, tag: str):
    """Yield direct children with the given tag, looking through content-control wrappers."""
    for c in el:
        if c.tag == tag:
            yield c
        elif c.tag in (qn("w:sdt"), qn("w:sdtContent"), qn("w:ins"), qn("w:smartTag"), qn("w:customXml")):
            yield from _children(c, tag)


def _cell_paragraphs(tc):
    """Yield all paragraphs of a cell, including those of nested tables."""
    for c in tc:
        if c.tag == qn("w:p"):
            yield c
        elif c.tag in (qn("w:tbl"), qn("w:tr"), qn("w:tc"), qn("w:sdt"), qn("w:sdtContent"), qn("w:ins")):
            yield from _cell_paragraphs(c)


def _int_prop(props, name: str, default: int) -> int:
    node = props.find(qn(name)) if props is not None else None
    try:
        return int(node.get(qn("w:val"), default)) if node is not None else default
    except ValueError:
        return default


_NUMERIC_RE = re.compile(r"[-+±<>≤≥−–]*\s*\d+(?:\.\d+)?")
_BAND_ROW_RE = re.compile(r"(?:n\d{1,3}|(?:DC|CA)_\S+)")


def _count_header_rows(rows: list[list[str]]) -> int:
    """
    The specs sometimes give the first data rows the header style (TAH), which would push values such as
    "n14 | 15 | -95.9" into the column names. Stop at the first row that is really data: it has its own row
    label and either names a band, or holds plain numbers below a header that already names every column.
    """
    rows = [[strip_markers(render_superscripts(c)[0]).strip() for c in r] for r in rows]
    for i in range(1, len(rows)):
        prev, row = rows[i - 1], rows[i]
        numeric = any(_NUMERIC_RE.fullmatch(c) for c in row[1:])
        if not row[0]:
            # "Unit" rows close the header of the reference channel tables; their data rows have no label
            if prev[0].lower() == "unit" and numeric:
                return i
            continue
        if row[0] == prev[0]:
            continue
        complete = all(prev) and len(set(prev)) == len(prev)
        if _BAND_ROW_RE.fullmatch(row[0]) or (complete and numeric):
            return i
    return len(rows)


def _read_grid(tbl_el, read_text) -> tuple[list[list[str]], list[list[int]], list[list[str]], int, list[tuple]]:
    """
    Read a table into a rectangular grid, resolving gridSpan / vMerge / gridBefore.
    Returns (grid, cell ids for span detection, note paragraphs per note row, header row count,
    notes written inside data cells as (row, col, note paragraphs, other text)).
    """
    grid: list[list[str]] = []
    cell_ids: list[list[int]] = []
    note_rows: list[list[str]] = []
    inner_notes: list[tuple] = []
    vmerge_carry: dict[int, str] = {}
    header_rows, in_header, uid = 0, True, 0

    for tr in _children(tbl_el, qn("w:tr")):
        trPr = tr.find(qn("w:trPr"))
        if trPr is not None and trPr.find(qn("w:del")) is not None:
            continue   # row deleted by an accepted revision
        lead = _int_prop(trPr, "w:gridBefore", 0)
        row, ids = [""] * lead, [-1] * lead
        cells_paras: list[list[str]] = []
        styles: set[str] = set()
        row_inner: list[tuple] = []
        for tc in _children(tr, qn("w:tc")):
            tcPr = tc.find(qn("w:tcPr"))
            span = max(1, _int_prop(tcPr, "w:gridSpan", 1))
            vm = tcPr.find(qn("w:vMerge")) if tcPr is not None else None
            vstate = vm.get(qn("w:val"), "continue") if vm is not None else None
            paras = []
            for p in _cell_paragraphs(tc):
                if t := read_text(p):
                    paras.append(t)
                    st = p.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
                    styles.add(st.get(qn("w:val"), "") if st is not None else "")
            paras = join_bare_heads(paras)
            if paras:
                cells_paras.append(paras)
                first = next((i for i, p in enumerate(paras) if is_note(p)), None)
                if first is not None:
                    row_inner.append((len(grid), len(row), paras[first:], " ".join(paras[:first])))
            text = " ".join(paras).replace("\n", " ").replace("|", "\\|").strip()
            uid += 1
            for c in range(len(row), len(row) + span):
                if vstate == "continue":
                    val = vmerge_carry.get(c, text)
                else:
                    val = text
                    if vstate == "restart":
                        vmerge_carry[c] = val
                    else:
                        vmerge_carry.pop(c, None)
                row.append(val)
                ids.append(uid)
        if not any(row):
            continue
        # A row holding one merged cell with NOTE paragraphs is a note row, wherever it sits
        distinct = {tuple(p) for p in cells_paras}
        if len(distinct) == 1 and len({v for v in row if v}) == 1 and any(is_note(p) for p in cells_paras[0]):
            note_rows.append(cells_paras[0])
            continue
        inner_notes += row_inner
        flagged = trPr is not None and trPr.find(qn("w:tblHeader")) is not None
        in_header = in_header and bool(styles) and (styles == {"TAH"} or flagged)
        header_rows += in_header
        grid.append(row)
        cell_ids.append(ids)
    width = max((len(r) for r in grid), default=0)
    for r, ids in zip(grid, cell_ids):
        r += [""] * (width - len(r))
        ids += [-1] * (width - len(ids))
    if header_rows >= len(grid):   # everything is styled as header: keep only the first row
        header_rows = 1
    header_rows = _count_header_rows(grid[:header_rows])
    return grid, cell_ids, note_rows, max(1, header_rows), inner_notes


def _build_table(tbl_el, read_text, caption: str, trailing_notes: list[str], is_3gpp: bool):
    """
    Build (table_data, notes, caption). Every NOTE is kept, and each marker in a cell, header or
    caption becomes "value [NOTE n]" plus an anchor from the note back to that exact cell.
    """
    grid, cell_ids, note_rows, n_head, inner_notes = _read_grid(tbl_el, read_text)
    notes = split_notes([p for row in note_rows for p in row] + trailing_notes)
    n_listed = len(notes)          # notes below this index are printed under the table; the rest stay in their cell
    for r, c, paras, other in inner_notes:
        for n in split_notes(paras):
            value = strip_markers(render_superscripts(other)[0])
            n["scope"] = "referenced"
            n["anchors"].append({"link_type": "cell", "row": r - n_head, "row_key": strip_markers(render_superscripts(grid[r][0])[0]),
                                 "col_header": strip_markers(render_superscripts(grid[0][c])[0]), "value": value})
            notes.append(n)
    for n in notes:
        n["text"], _, _ = render_superscripts(n["text"])
    note_ids = [n["note_id"] for n in notes if n["note_id"] and "*" not in n["note_id"]]
    unresolved: list[str] = []
    pending: list[tuple[str, dict[str, Any]]] = []   # markers whose NOTE may be printed after a series of tables

    def resolve(raw: str) -> tuple[str, list[str], list[str]]:
        text, found, missing = render_superscripts(raw, note_ids if is_3gpp or note_ids else None)
        for nums, target in text_refs(text):
            if not target or caption.startswith(f"Table {target}"):
                found += [n for n in nums if n in note_ids or any("-" in i for i in note_ids)]
                missing += [n for n in nums if n not in found]
        unresolved.extend(missing)
        return text, list(dict.fromkeys(found)), list(dict.fromkeys(missing))

    caption, refs, lost = resolve(caption)
    for num in refs:
        attach(notes, num, {"link_type": "caption", "value": strip_markers(caption)})
    pending += [(num, {"link_type": "caption", "value": strip_markers(caption)}) for num in lost]
    if not grid:
        return {"headers": [], "header_rows": [], "rows": [], "row_notes": {}, "unresolved_notes": [],
                "markdown": ""}, notes, caption, grid

    cells = [[resolve(c) for c in row] for row in grid]
    width = len(grid[0])
    header_rows = [[c[0] for c in row] for row in cells[:n_head]]
    rows = [[c[0] for c in row] for row in cells[n_head:]]
    headers = [" / ".join(dict.fromkeys(h[c] for h in header_rows if h[c])) for c in range(width)]
    row_notes: dict[str, list[str]] = {}

    for r, row in enumerate(cells):
        seen: set[int] = set()
        for c, (text, refs, lost) in enumerate(row):
            if not (refs or lost) or cell_ids[r][c] in seen:
                continue
            seen.add(cell_ids[r][c])
            body_row = r - n_head
            for num in refs + lost:
                if body_row < 0:
                    anchor = {"link_type": "header", "row": -1, "col_header": strip_markers(text), "value": strip_markers(text)}
                else:
                    anchor = {"link_type": "cell", "row": body_row, "row_key": strip_markers(row[0][0]),
                              "col_header": strip_markers(headers[c]), "value": strip_markers(text)}
                    if num in refs and num not in row_notes.setdefault(str(body_row), []):
                        row_notes[str(body_row)].append(num)
                if num in refs:
                    attach(notes, num, anchor)
                else:
                    pending.append((num, anchor))
    for n in notes:   # notes citing other notes of the same table
        for nums, target in text_refs(n["text"].split(":", 1)[-1]):
            for num in nums if not target else []:
                if num != n["note_id"]:
                    attach(notes, num, {"link_type": "note", "value": f"NOTE {n['note_id']}"})

    md = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * width) + " |"]
    md += ["| " + " | ".join(r) + " |" for r in rows]
    md += [n["text"] for n in notes[:n_listed]]
    for v in row_notes.values():
        v.sort(key=int)
    data = {"headers": headers, "header_rows": header_rows, "rows": rows, "row_notes": row_notes,
            "unresolved_notes": sorted(set(unresolved), key=int), "markdown": "\n".join(md),
            "_pending": pending}
    return data, notes, caption, grid


def _load_footnotes(doc, unmapped: Counter) -> dict[str, str]:
    """Word page footnotes: id -> text."""

    for rel in doc.part.rels.values():
        if rel.reltype.endswith("/footnotes"):
            root = etree.fromstring(rel.target_part.blob)
            return {fn.get(qn("w:id")): t for fn in root.findall(qn("w:footnote"))
                    if (t := render_superscripts(extract_text(fn, unmapped=unmapped)[0])[0])}
    return {}


def extract_3gpp_header_metadata(docx_path: Path) -> dict[str, str]:
    """
    Extract pub_date (YYYY-MM) and full_title from cover/headers/textboxes
    while accepting tracked changes (skipping w:del/w:moveFrom).
    """
    import zipfile

    info: dict[str, str] = {"pub_date": "", "full_title": ""}

    # Fast XML scan across header*.xml and the opening of word/document.xml
    # (captures cover text boxes & cover tables that python-docx .paragraphs misses)
    try:
        with zipfile.ZipFile(str(docx_path)) as zf:
            xml_names = [
                n for n in zf.namelist()
                if n.startswith("word/") and n.endswith(".xml") and ("header" in n or n == "word/document.xml")
            ]
            # Check headers first, then document.xml
            xml_names.sort(key=lambda n: (0 if "header" in n else 1, n))
            for xname in xml_names:
                root = etree.fromstring(zf.read(xname))
                parts: list[str] = []

                def walk(node):
                    if node.tag in SKIP_TAGS:
                        return
                    if node.tag == qn("w:t") and node.text:
                        parts.append(node.text)
                    elif node.tag in (qn("w:p"), qn("w:br"), qn("w:cr")):
                        parts.append("\n")
                    for c in node:
                        walk(c)

                walk(root)
                head_txt = "".join(parts)[:8000]
                if not info["pub_date"]:
                    if m := SPEC_HDR_RE.search(head_txt):
                        info["pub_date"] = m.group(4)
                if not info["full_title"] and xname == "word/document.xml":
                    title_lines = []
                    for ln in head_txt.splitlines():
                        ln = clean_text(ln)
                        if not ln:
                            continue
                        if ln.lower().startswith("contents"):
                            break
                        if any(k in ln for k in ("NR;", "Study on", "Evolved Universal")) and "Technical Specification Group" not in ln:
                            title_lines.append(ln)
                    if title_lines:
                        info["full_title"] = " | ".join(dict.fromkeys(title_lines))[:240]
                if info["pub_date"] and info["full_title"]:
                    break
    except Exception:
        pass

    return info


def _parse_change_history_table(grid: list[list[str]], spec_id: str, doc_id: str, version: str) -> list[ChangeHistoryEntry]:
    """Parse a 3GPP change-history table; the column row may sit below a "Change history" title row."""
    head = next((i for i, r in enumerate(grid[:4])
                 if any(c.lower().startswith("date") for c in r)
                 and any(k in c.lower() for c in r for k in ("subject", "comment"))), None)
    if head is None:
        return []
    headers = [h.lower().strip() for h in grid[head]]

    def find_col(*keys: str) -> int:
        return next((i for k in keys for i, h in enumerate(headers) if h == k or (len(k) > 3 and k in h)), -1)

    cols = {
        "date": find_col("date"), "meeting": find_col("meeting", "tsg #", "tsg"), "tdoc": find_col("tdoc", "tsg doc.", "doc"),
        "cr": find_col("cr"), "rev": find_col("rev", "revision"), "cat": find_col("cat", "category"),
        "subject": find_col("subject", "comment"), "new_version": find_col("new version", "new", "version"),
    }
    entries: list[ChangeHistoryEntry] = []
    for r in grid[head + 1:]:
        vals = {k: render_superscripts(r[i])[0] if 0 <= i < len(r) else "" for k, i in cols.items()}
        if vals["subject"] or vals["cr"] or vals["new_version"]:
            entries.append(ChangeHistoryEntry(spec_id=spec_id, doc_id=doc_id, version=version, **vals))
    return entries


def clean_docx_files(
    docx_paths: list[Path],
    *,
    doc_id: str,
    domain: str,
    doc_type: str,
    spec_id: str = "",
    version: str = "",
    image_dir: Path | None = None,
    rel_image_prefix: str = "assets/images",
) -> tuple[list[CleanElement], dict[str, str], list[ChangeHistoryEntry], dict[str, Any]]:
    """
    Clean one logical document (one or more .docx part files) into structured CleanElements,
    glossary terms, change history entries, and QA stats.
    """
    elements: list[CleanElement] = []
    glossary: dict[str, str] = {}
    change_history: list[ChangeHistoryEntry] = []
    stats = {
        "skipped_boilerplate_paras": 0,
        "skipped_toc_paras": 0,
        "tables_extracted": 0,
        "formulas_omml": 0,
        "ole_math_images": 0,
        "images_extracted": 0,
        "change_history_rows": 0,
        "change_history_sections": 0,
        "unmapped_symbols": {},
    }
    unmapped: Counter[str] = Counter()

    heading_stack: list[tuple[int, str]] = []
    skip_until_level: int | None = None
    in_change_history = False
    in_asn1 = False
    asn1_buf: list[str] = []
    pending_caption: str = ""
    order_idx = 0

    def cur_heading_path() -> list[str]:
        return [t for _, t in heading_stack]

    def cur_clause_id() -> str:
        for _, t in reversed(heading_stack):
            if m := CLAUSE_RE.match(t):
                return m.group(1)
            if m := ANNEX_RE.match(t):
                return f"Annex {m.group(1).upper()}"
        return ""

    def flush_caption(src: str):
        """A caption without table/image ("Table 5.1-1: Void") is content too."""
        nonlocal pending_caption
        cap, pending_caption = pending_caption, ""
        if cap:
            add_element("paragraph", render_superscripts(cap)[0], source_file=src)

    def cur_section_type(text_sample: str) -> str:
        hp = cur_heading_path()
        if domain == "experiment":
            return classify_experiment_section(hp, text_sample)
        if any("annex" in h.lower() for h in hp):
            return "annex"
        if any(ABBR_HEAD_RE.search(h) for h in hp):
            return "glossary"
        return "body"

    def add_element(
        element_type: str,
        text: str,
        *,
        caption: str = "",
        table_data: dict[str, Any] | None = None,
        formulas: list[str] | None = None,
        images: list[str] | None = None,
        notes: list[dict[str, Any]] | None = None,
        source_file: str = "",
    ):
        nonlocal order_idx
        text = clean_text(text)
        if not text and not images and not table_data:
            return
        hp = cur_heading_path()
        cid = cur_clause_id()
        lvl = heading_stack[-1][0] if heading_stack else 0
        nh = compute_norm_hash("\n".join([text, *(images or [])]))
        eid = f"{doc_id}::e{order_idx:05d}"
        elements.append(
            CleanElement(
                element_id=eid,
                doc_id=doc_id,
                domain=domain,
                doc_type=doc_type,
                clause_id=cid,
                heading_path=hp,
                level=lvl,
                element_type=element_type,
                section_type=cur_section_type(text),
                text=text,
                norm_hash=nh,
                caption=caption,
                table_data=table_data,
                formulas=formulas or [],
                images=images or [],
                notes=notes or [],
                cross_refs=extract_cross_refs(text),
                source_file=source_file,
                order_idx=order_idx,
            )
        )
        order_idx += 1

    def flush_asn1(src_name: str):
        nonlocal asn1_buf
        if asn1_buf:
            code_txt = "\n".join(asn1_buf)
            add_element("code", f"```asn1\n{code_txt}\n```", source_file=src_name)
            asn1_buf = []

    for docx_path in docx_paths:
        # Skip pure cover files for body (metadata extracted separately)
        if domain == "3gpp" and docx_path.stem.lower().endswith("_cover"):
            continue

        doc = Document(str(docx_path))
        style_cache = _build_style_cache(doc)
        src_name = docx_path.name
        last_heading_text = ""
        footnotes = _load_footnotes(doc, unmapped)
        seen_images: list[str] = []

        def image_name(rid: str) -> str | None:
            part = doc.part.related_parts.get(rid)
            if part is None or not hasattr(part, "blob"):
                return None
            path = _store_image(part, image_dir, rel_image_prefix)
            seen_images.append(path)
            return Path(path).name

        def read_raw(p) -> str:
            text, fs = extract_text(p, unmapped=unmapped, image_name=image_name, footnotes=footnotes)
            stats["formulas_omml"] += len(fs)
            cell_formulas.extend(fs)
            return text

        # Plain lxml nodes: python-docx wraps every node in a custom class, which is several times slower
        children = list(_children_any(etree.fromstring(doc.part.blob).find(qn("w:body"))))
        consumed: set[int] = set()

        for pos, child in enumerate(children):
            tag = child.tag
            if pos in consumed:
                continue

            if tag == qn("w:tbl"):
                flush_asn1(src_name)
                if skip_until_level is not None and not in_change_history:
                    stats["skipped_boilerplate_paras"] += 1
                    continue
                cell_formulas: list[str] = []
                seen_images.clear()
                if in_change_history:
                    rows = _parse_change_history_table(_read_grid(child, read_raw)[0], spec_id, doc_id, version)
                    change_history.extend(rows)
                    stats["change_history_rows"] += len(rows)
                    continue
                # NOTE paragraphs placed right below the table belong to it
                trailing: list[str] = []
                for k in range(pos + 1, len(children)):
                    if children[k].tag != qn("w:p"):
                        break
                    t = read_raw(children[k])
                    if t and not is_note(t):
                        break
                    if t:
                        trailing.append(t)
                        consumed.add(k)
                cap, pending_caption = pending_caption, ""
                tbl_data, notes, cap, _ = _build_table(child, read_raw, cap, trailing, domain == "3gpp")
                if not tbl_data["markdown"] and not notes:
                    pending_caption = cap
                    continue
                full_md = f"{cap}\n{tbl_data['markdown']}".strip() if cap else tbl_data["markdown"]
                stats["tables_extracted"] += 1
                used = set(re.findall(r"\[IMG:([^\]]+)\]", full_md))
                imgs = [p for p in dict.fromkeys(seen_images) if Path(p).name in used]
                stats["images_extracted"] += len(imgs)
                add_element("table", full_md, caption=cap, table_data=tbl_data, notes=notes, images=imgs,
                            formulas=cell_formulas, source_file=src_name)
                continue

            if tag != qn("w:p"):
                continue

            seen_images.clear()
            raw_text, formulas = extract_text(child, unmapped=unmapped, image_name=image_name, footnotes=footnotes)
            images = list(dict.fromkeys(seen_images))
            raw_caption = IMG_RE.sub(" ", raw_text).strip()
            text = render_superscripts(raw_text)[0]
            if images and not IMG_RE.sub("", text).strip():
                text = ""   # figure only
            if any(True for _ in child.iter(V_IMAGEDATA)):
                stats["ole_math_images"] += 1
            stats["formulas_omml"] += len(formulas)
            stats["images_extracted"] += len(images)

            sname, ol_val = _p_style_info(child, style_cache)

            # Skip TOC paragraphs
            if _is_toc_paragraph_fast(sname, text):
                stats["skipped_toc_paras"] += 1
                continue

            # ASN.1 code blocks
            if in_asn1 or text.startswith("-- ASN1START"):
                in_asn1 = not text.startswith("-- ASN1STOP")
                if skip_until_level is None:
                    asn1_buf.append(text)
                if not in_asn1:
                    flush_asn1(src_name)
                continue

            # Headings
            lvl = _heading_level_fast(child, sname, ol_val, text, domain)
            if lvl is not None and text:
                flush_asn1(src_name)
                if skip_until_level is None:
                    flush_caption(src_name)
                pending_caption = ""
                norm_h = re.sub(r"\s+", " ", text).strip()
                # Deduplicate consecutive identical headings (e.g. "实验内容" repeated twice)
                if norm_h == last_heading_text and heading_stack and heading_stack[-1][0] == lvl:
                    continue
                last_heading_text = norm_h

                # Check if leaving skipped boilerplate section
                if skip_until_level is not None and lvl <= skip_until_level:
                    skip_until_level = None
                if in_change_history and lvl == 0:
                    in_change_history = False

                # Check if entering Change History or boilerplate
                if domain == "3gpp":
                    if CHANGE_HISTORY_RE.search(norm_h):
                        in_change_history = True
                        stats["change_history_sections"] += 1
                        skip_until_level = lvl
                        continue
                    if SKIP_HEADING_RE.match(norm_h):
                        skip_until_level = lvl
                        stats["skipped_boilerplate_paras"] += 1
                        continue

                _push_heading(heading_stack, lvl, norm_h, domain)
                continue

            if in_change_history or skip_until_level is not None:
                stats["skipped_boilerplate_paras"] += 1
                continue

            if not text and not images:
                continue

            # Glossary extraction (3GPP Clause 3 Abbreviations)
            if domain == "3gpp" and heading_stack and ABBR_HEAD_RE.search(heading_stack[-1][1]):
                if m := re.match(r"^([A-Za-z0-9\-/]{2,18})[\t ]{1,}(.+)$", text):
                    term, defn = m.group(1).strip(), m.group(2).strip()
                    if len(defn) >= 3 and term not in glossary:
                        glossary[term] = defn

            # Captions: Table captions precede table; Figure captions follow image
            if CAPTION_RE.match(text) and len(text) < 220:
                if elements and elements[-1].element_type == "image" and not elements[-1].caption and text.lower().startswith(("figure", "图")):
                    elements[-1].caption = text
                    elements[-1].text = clean_text(f"{text}\n{elements[-1].text}")
                    elements[-1].norm_hash = compute_norm_hash("\n".join([elements[-1].text, *elements[-1].images]))
                else:
                    flush_caption(src_name)
                    pending_caption = raw_caption   # superscripts are resolved against the table's notes
                continue

            if is_note(text):
                flush_caption(src_name)
                add_element("note", text, formulas=formulas, images=images, source_file=src_name)
                continue

            if images:
                cap, pending_caption = render_superscripts(pending_caption)[0], ""
                img_text = clean_text(f"{cap}\n{text}" if cap else (text or "[Image]"))
                add_element("image", img_text, caption=cap, images=images, formulas=formulas, source_file=src_name)
                continue

            flush_caption(src_name)

            # Standalone formula line
            if formulas and len(re.sub(r"\$[^$]*\$", "", text).strip()) < 20:
                add_element("formula", text, formulas=formulas, source_file=src_name)
                continue

            # Numbered steps vs normal paragraph
            pPr = child.find(qn("w:pPr"))
            numbered = pPr is not None and pPr.find(qn("w:numPr")) is not None
            etype = "steps" if (numbered or STEP_RE.match(text)) else "paragraph"
            add_element(etype, text, formulas=formulas, source_file=src_name)

        flush_asn1(src_name)
        flush_caption(src_name)

    link_notes(elements)
    stats["unmapped_symbols"] = dict(unmapped)
    return elements, glossary, change_history, stats
