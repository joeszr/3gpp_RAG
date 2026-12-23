"""Enterprise PDF cleaner for private experiment & course requirement documents."""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path
from typing import Any

import pymupdf

from .notes import is_note, link_notes, split_notes
from .schema import CleanElement
from .text_utils import (
    classify_experiment_section,
    clean_text,
    compute_norm_hash,
    extract_cross_refs,
)

PAGE_NUM_RE = re.compile(
    r"^(?:第\s*\d+\s*页(?:\s*/?\s*共\s*\d+\s*页)?|\d+\s*/\s*\d+|-\s*\d+\s*-|\d{1,3})$"
)
CN_HEADING_PATTERNS = [
    (0, re.compile(r"^(?:第[一二三四五六七八九十百\d]+[章节部分]|实验[一二三四五六七八九十\d]+|指定实验\s*\d+|任务\s*\d+|题目\s*\d+)")),
    (1, re.compile(r"^[一二三四五六七八九十]+、\s*\S+")),
    (2, re.compile(r"^[（(][一二三四五六七八九十]+[)）]\s*\S+")),
    (1, re.compile(r"^\d+\.\s+[\u4e00-\u9fffA-Za-z].{1,35}$")),
    (2, re.compile(r"^\d+\.\d+(?:\.\d+)?\s+\S+")),
]
STEP_RE = re.compile(r"^(?:\d{1,2}[.、)）](?!\d)|[（(]\d{1,2}[)）]|步骤\s*\d+|Step\s*\d+)", re.I)


def _detect_repeated_headers_footers(pages_lines: list[list[str]]) -> set[str]:
    """Detect repeated top/bottom lines across >= 30% of pages (headers/footers)."""
    if len(pages_lines) < 3:
        return set()
    counter: Counter[str] = Counter()
    for lines in pages_lines:
        if not lines:
            continue
        candidates = set(lines[:2] + lines[-2:])
        for c in candidates:
            if len(c) <= 80:
                counter[c] += 1
    threshold = max(3, int(len(pages_lines) * 0.35))
    return {line for line, cnt in counter.items() if cnt >= threshold}


def _match_heading(line: str) -> int | None:
    if len(line) > 55 or line.endswith(("。", "；", "，", ",", ";")):
        return None
    for lvl, rx in CN_HEADING_PATTERNS:
        if rx.match(line):
            return lvl
    return None


def _repair_cjk_line_wraps(lines: list[str]) -> list[str]:
    """
    Merge broken mid-sentence line wraps produced by PDF extraction while
    preserving headings, numbered steps, bullets, and paragraph breaks.
    """
    merged: list[str] = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            if merged and merged[-1] != "":
                merged.append("")
            continue
        if not merged or merged[-1] == "":
            merged.append(ln)
            continue
        prev = merged[-1]
        # Do not merge if current line starts a heading, bullet, or step
        if (
            _match_heading(ln) is not None
            or STEP_RE.match(ln)
            or is_note(ln)
            or ln.startswith(("•", "-", "*", "▪", "●", "图", "表", "注", "Figure", "Table"))
            or _match_heading(prev) is not None
        ):
            merged.append(ln)
            continue
        # Merge if previous line did NOT end with sentence-final punctuation
        if not prev.endswith(("。", "！", "？", "；", "：", ":", ".", "!", "?", ";")):
            sep = "" if (re.search(r"[\u4e00-\u9fff]$", prev) and re.match(r"^[\u4e00-\u9fff]", ln)) else " "
            merged[-1] = prev + sep + ln
        else:
            merged.append(ln)
    return [m for m in merged if m]


def _extract_pdf_tables(page) -> list[dict[str, Any]]:
    """Extract structured tables from a PDF page via PyMuPDF find_tables()."""
    out: list[dict[str, Any]] = []
    try:
        tabs = page.find_tables()
    except Exception:
        return out
    for t in tabs.tables:
        raw = t.extract()
        if not raw or len(raw) < 2:
            continue
        cleaned_rows: list[list[str]] = []
        for r in raw:
            row = [clean_text(str(c or "")).replace("\n", " ").replace("|", "\\|") for c in r]
            if any(row):
                cleaned_rows.append(row)
        if len(cleaned_rows) < 2:
            continue
        width = max(len(r) for r in cleaned_rows)
        cleaned_rows = [r + [""] * (width - len(r)) for r in cleaned_rows]
        headers = cleaned_rows[0]
        rows = cleaned_rows[1:]
        md = "\n".join(
            [
                "| " + " | ".join(headers) + " |",
                "| " + " | ".join(["---"] * width) + " |",
                *["| " + " | ".join(r) + " |" for r in rows],
            ]
        )
        out.append({"headers": headers, "header_rows": [headers], "rows": rows, "row_notes": {},
                    "unresolved_notes": [], "markdown": md})
    return out


def clean_pdf_file(
    pdf_path: Path,
    *,
    doc_id: str,
    doc_type: str = "lab_requirement",
    image_dir: Path | None = None,
    rel_image_prefix: str = "assets/images",
) -> tuple[list[CleanElement], dict[str, Any], list[str]]:
    """
    Clean a PDF document with page-level triage, header/footer removal,
    CJK line-wrap repair, table extraction, and embedded image extraction.
    """
    doc = pymupdf.open(str(pdf_path))
    n_pages = len(doc)
    raw_pages_lines: list[list[str]] = []
    page_char_counts: list[int] = []
    page_img_counts: list[int] = []
    image_heavy_pages: list[int] = []

    for idx, page in enumerate(doc, 1):
        txt = clean_text(page.get_text("text"))
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        raw_pages_lines.append(lines)
        c_cnt = sum(len(x) for x in lines)
        i_cnt = len(page.get_images())
        page_char_counts.append(c_cnt)
        page_img_counts.append(i_cnt)
        if c_cnt < 80 and i_cnt > 0:
            image_heavy_pages.append(idx)

    repeated_hf = _detect_repeated_headers_footers(raw_pages_lines)

    triage_notes: list[str] = []
    if image_heavy_pages:
        triage_notes.append(
            f"image_heavy_or_diagram_pages={image_heavy_pages} (recommend VLM/OCR captioning for full visual recall)"
        )

    elements: list[CleanElement] = []
    heading_stack: list[tuple[int, str]] = []
    order_idx = 0
    stats = {
        "pages": n_pages,
        "total_chars": sum(page_char_counts),
        "image_heavy_pages": len(image_heavy_pages),
        "tables_extracted": 0,
        "images_extracted": 0,
        "headers_footers_stripped": 0,
    }

    seen_img_hashes: set[str] = set()

    def add_el(
        etype: str,
        text: str,
        page_num: int,
        *,
        table_data: dict[str, Any] | None = None,
        images: list[str] | None = None,
        notes: list[dict[str, Any]] | None = None,
    ):
        nonlocal order_idx
        text = clean_text(text)
        if not text and not images and not table_data:
            return
        hp = [t for _, t in heading_stack]
        lvl = heading_stack[-1][0] if heading_stack else 0
        elements.append(
            CleanElement(
                element_id=f"{doc_id}::e{order_idx:05d}",
                doc_id=doc_id,
                domain="experiment",
                doc_type=doc_type,
                clause_id="",
                heading_path=hp,
                level=lvl,
                element_type=etype,
                section_type=classify_experiment_section(hp, text),
                text=text,
                norm_hash=compute_norm_hash(text),
                table_data=table_data,
                images=images or [],
                notes=notes or [],
                cross_refs=extract_cross_refs(text),
                source_file=pdf_path.name,
                page_range=[page_num],
                order_idx=order_idx,
            )
        )
        order_idx += 1

    for page_idx, page in enumerate(doc, 1):
        # 1. Strip repeated headers/footers & page numbers
        filtered_lines: list[str] = []
        for ln in raw_pages_lines[page_idx - 1]:
            if ln in repeated_hf or PAGE_NUM_RE.match(ln):
                stats["headers_footers_stripped"] += 1
                continue
            filtered_lines.append(ln)

        repaired = _repair_cjk_line_wraps(filtered_lines)

        for para in repaired:
            lvl = _match_heading(para)
            if lvl is not None:
                while heading_stack and heading_stack[-1][0] >= lvl:
                    heading_stack.pop()
                heading_stack.append((lvl, para))
                continue
            etype = "note" if is_note(para) else "steps" if STEP_RE.match(para) else "paragraph"
            add_el(etype, para, page_idx)

        # 2. Extract structured tables on page
        for tbl in _extract_pdf_tables(page):
            stats["tables_extracted"] += 1
            note_cells = [c for r in tbl["rows"] for c in dict.fromkeys(r) if is_note(c)]
            add_el("table", tbl["markdown"], page_idx, table_data=tbl, notes=split_notes(note_cells))

        # 3. Extract meaningful images (skip tiny icons < 4KB)
        page_saved_imgs: list[str] = []
        for img_info in page.get_images(full=True):
            xref = img_info[0]
            try:
                base = doc.extract_image(xref)
            except Exception:
                continue
            blob = base.get("image", b"")
            if len(blob) < 4096:
                continue
            h = hashlib.md5(blob).hexdigest()[:12]
            if h in seen_img_hashes:
                continue
            seen_img_hashes.add(h)
            ext = base.get("ext", "png")
            fname = f"{h}.{ext}"
            if image_dir is not None:
                image_dir.mkdir(parents=True, exist_ok=True)
                dst = image_dir / fname
                if not dst.exists():
                    dst.write_bytes(blob)
                page_saved_imgs.append(f"{rel_image_prefix}/{fname}")
            else:
                page_saved_imgs.append(fname)
            stats["images_extracted"] += 1

        if page_saved_imgs:
            note = f"[Page {page_idx} Figures/Screenshots: {len(page_saved_imgs)} image(s) extracted]"
            if page_idx in image_heavy_pages:
                note += " [Image-heavy page: needs VLM/OCR captioning]"
            add_el("image", note, page_idx, images=page_saved_imgs)

    link_notes(elements)
    doc.close()
    return elements, stats, triage_notes
