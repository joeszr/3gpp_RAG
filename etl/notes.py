"""NOTE handling: parse notes, resolve markers and link every note to the statement it explains.

A note is a dict:
  note_id  "6", "1-4", "*" or "" (unnumbered)
  text     full original wording
  scope    "referenced" (cited somewhere) | "table" (applies to the whole table) | "statement" (body text)
  source   "table" | "body" | "cross_table"
  anchors  where it applies: table cells (row, row_key, col_header, value) or sentences (sentence, element_id)
"""
from __future__ import annotations

import re
from typing import Any

from .ooxml_text import SUP_RE
from .text_utils import compute_norm_hash

NOTE_HEAD_RE = re.compile(
    r"^(?:NOTES?|Notes?)\s*(?P<id>\d+[a-z]?(?:\s*[-–~]\s*\d+)?|\*{1,3})?\s*[:：]\s*(?=\S)"
    r"|^NOTE\s+(?P<id2>\d+)\s+(?!(?:and|or|to|of|in|is|are)\b)(?=[A-Za-z(])"
    r"|^NOTE\s+(?=[A-Z][a-z])"
    r"|^Editor[’'`]?s?\s+[Nn]ote\s*[:：]?\s*(?=\S)"
    r"|^备?注\s*(?P<id3>\d+)?\s*[:：]\s*(?=\S)"
)
_NUMS = r"\d{1,2}(?:\s*(?:,|-|–|&|and|or|to)\s*(?:NOTES?\s*)?\d{1,2})*"
TEXT_REF_RE = re.compile(rf"\bNOTES?\s*({_NUMS})\b(?:\s*\)?\s*(?:of|in|from|under)\s+(Table\s+[A-Z0-9][\w.\-]*\w))?", re.I)
SUP_NUMS_RE = re.compile(rf"^\s*(?:NOTES?\s*)?({_NUMS})\s*$", re.I)
MARKER_RE = re.compile(r"\s*\[NOTE [\d,]+\??\]")
UNIT_BASE_RE = re.compile(r"(?:^|[\s/·⋅(\d])(?:km|cm|mm|m|s)$")
VARIABLE_BASE_RE = re.compile(r"(?:^|[^\w])(?:10|[A-Za-z])$")
SENT_RE = re.compile(r"(?<=[.。;；!?！？])\s+(?=[A-Z(（$\[\u4e00-\u9fff])|\n+")


def is_note(text: str) -> bool:
    return bool(NOTE_HEAD_RE.match(text))


def note_id_of(text: str) -> str:
    m = NOTE_HEAD_RE.match(text)
    raw = (m.group("id") or m.group("id2") or m.group("id3") or "") if m else ""
    return re.sub(r"\s*[-–~]\s*", "-", raw)


def expand_nums(spec: str) -> list[str]:
    """'1, 3-5' -> ['1','3','4','5']"""
    out: list[str] = []
    spec = re.sub(r"NOTES?", "", spec, flags=re.I)
    for a, b in re.findall(r"(\d+)(?:\s*(?:-|–|to)\s*(\d+))?", spec):
        hi = int(b) if b else int(a)
        out += [str(i) for i in range(int(a), hi + 1)] if int(a) <= hi <= int(a) + 40 else [a, b]
    return list(dict.fromkeys(out))


def covers(note_id: str, num: str) -> bool:
    if "-" in note_id:
        lo, hi = note_id.split("-")
        return int(lo) <= int(num) <= int(hi)
    return note_id == num


def new_note(text: str, source: str) -> dict[str, Any]:
    return {"note_id": note_id_of(text), "text": text, "scope": "table" if source == "table" else "statement",
            "source": source, "anchors": []}


def join_bare_heads(paragraphs: list[str]) -> list[str]:
    """'Note:' alone in a paragraph introduces the next one."""
    out: list[str] = []
    for p in paragraphs:
        if out and re.fullmatch(r"(?:NOTES?|Notes?)\s*\d*\s*:", out[-1].strip()):
            out[-1] = f"{out[-1].strip()} {p}"
        else:
            out.append(p)
    return out


def split_notes(paragraphs: list[str]) -> list[dict[str, Any]]:
    """Split note paragraphs into notes; unmarked paragraphs continue the previous note."""
    notes: list[dict[str, Any]] = []
    for para in join_bare_heads(paragraphs):
        for piece in re.split(r"\n+(?=(?:NOTE|Note)\s*\d*\s*:)", para):
            if not piece.strip():
                continue
            if is_note(piece) or not notes:
                notes.append(new_note(piece.strip(), "table"))
            else:
                notes[-1]["text"] += "\n" + piece.strip()
    return notes


def render_superscripts(text: str, note_ids: list[str] | None = None) -> tuple[str, list[str], list[str]]:
    """
    Turn superscript markers into readable text. Returns (text, resolved note numbers, unresolved numbers).
    note_ids=None means "not a table": digits are exponents. In a table, digits are note numbers unless they
    follow a unit (km^2); a number without a matching note is flagged as [NOTE n?] and never glued to the value.
    """
    found: list[str] = []
    missing: list[str] = []

    def sub(m: re.Match) -> str:
        raw = m.group(1).strip()
        base = text[: m.start()].rstrip()
        if not re.search(r"\w|[+\-−*'′]", raw):
            return m.group(1)
        core = raw.strip(", ")
        nums = SUP_NUMS_RE.match(core)
        if note_ids is not None and nums and not UNIT_BASE_RE.search(base):
            wanted = expand_nums(nums.group(1))
            known = [n for n in wanted if any(covers(i, n) for i in note_ids)]
            lost = [n for n in wanted if n not in known]
            if known or not VARIABLE_BASE_RE.search(base):
                found.extend(known)
                missing.extend(lost)
                out = (f" [NOTE {','.join(known)}]" if known else "") + (f" [NOTE {','.join(lost)}?]" if lost else "")
                return out + (", " if raw.endswith(",") and re.match(r"\s*\w", text[m.end():]) else " ")
        if core in ("st", "nd", "rd", "th", "TM"):
            return m.group(1)
        return f"^{core}" if len(core) == 1 else f"^{{{core}}}"

    out = SUP_RE.sub(sub, text)
    out = re.sub(r"(\[NOTE [\d,]+\??\]) +(?=[,.;:)\]])", r"\1", out)
    return re.sub(r" {2,}", " ", out).strip(), found, missing


def text_refs(text: str) -> list[tuple[list[str], str]]:
    """Written references: 'NOTE 3', 'NOTES 1, 2', 'NOTE 12 of Table 5.2-1' -> [(numbers, table_id)]"""
    return [(expand_nums(m.group(1)), re.sub(r"^Table\s+", "", m.group(2) or "", flags=re.I))
            for m in TEXT_REF_RE.finditer(MARKER_RE.sub("", text))]


def strip_markers(text: str) -> str:
    return MARKER_RE.sub("", text).strip()


def attach(notes: list[dict[str, Any]], num: str, anchor: dict[str, Any]) -> bool:
    hit = False
    for n in notes:
        if covers(n["note_id"], num) if n["note_id"] and "*" not in n["note_id"] else False:
            if anchor not in n["anchors"]:
                n["anchors"].append(anchor)
            n["scope"] = "referenced"
            hit = True
    return hit


def sentences(text: str) -> list[str]:
    return [s.strip() for s in SENT_RE.split(text) if s.strip()]


def table_number(caption: str) -> str:
    m = re.match(r"^(?:Table|表)\s*([A-Z0-9][\w.\-]*\w)", caption, re.I)
    return m.group(1) if m else ""


ABOVE_TABLES_RE = re.compile(r"\bnotes?\b.{0,60}\b(?:above|preceding|previous)\s+table(s?)\b", re.I)


def _same_clause(a, b) -> bool:
    """Sub-headings such as "Table 5.5A.3.1-1a ~ Table 5.5A.3.1-1e" do not start a new clause."""
    return a.clause_id == b.clause_id if a.clause_id else a.heading_path == b.heading_path


def _link_shared_notes(elements: list) -> set[str]:
    """
    Large tables are split into a series (Table x-1a, -1b, ...) followed by "The following notes are applied
    to the above tables: NOTE 1 ...". Give each table those notes, resolve its open markers against them and
    point the notes back at the cells. Returns the ids of the body notes handled here.
    """
    handled: set[str] = set()
    i = 0
    while i < len(elements):
        if elements[i].element_type != "note":
            i += 1
            continue
        j = i
        while j < len(elements) and elements[j].element_type == "note" and _same_clause(elements[j], elements[i]):
            j += 1
        block, start = elements[i:j], i
        i = j
        k = start
        while k > 0 and _same_clause(elements[k - 1], block[0]):
            k -= 1
        tables = [e for e in elements[k:start] if e.element_type == "table"]
        intro = ABOVE_TABLES_RE.search(elements[start - 1].text) if start > k and elements[start - 1].element_type != "table" else None
        ids = [note_id_of(n.text) for n in block]
        targets = tables if intro and intro.group(1) else tables[-1:] if intro else [
            t for t in tables if any(covers(nid, num) for num, _ in t.table_data.get("_pending", []) for nid in ids if nid and "*" not in nid)]
        if not targets:
            continue
        if not intro:   # no introducing sentence: share only the notes that the tables really cite
            cited = {num for t in targets for num, _ in t.table_data.get("_pending", [])}
            block = [n for n, nid in zip(block, ids) if nid and "*" not in nid and any(covers(nid, c) for c in cited)]
            ids = [note_id_of(n.text) for n in block]
        for t in targets:
            data = t.table_data
            own = {n["note_id"] for n in t.notes if n["source"] == "table"}
            shared = [{**new_note(n.text, "table"), "defined_in": n.element_id} for n, nid in zip(block, ids) if nid not in own]
            solved: set[str] = set()
            for num, anchor in data.get("_pending", []):
                if attach(shared, num, anchor):
                    solved.add(num)
                    if anchor["link_type"] == "cell":
                        lst = data["row_notes"].setdefault(str(anchor["row"]), [])
                        if num not in lst:
                            lst.append(num)
                            lst.sort(key=int)

            def fix(text: str) -> str:
                def one(m: re.Match) -> str:
                    nums = m.group(1).split(",")
                    ok, bad = [n for n in nums if n in solved], [n for n in nums if n not in solved]
                    return " ".join(([f"[NOTE {','.join(ok)}]"] if ok else []) + ([f"[NOTE {','.join(bad)}?]"] if bad else []))
                return re.sub(r"\[NOTE ([\d,]+)\?\]", one, text)

            tail = "\n" + "\n".join(n["text"] for n in shared) if shared else ""
            data["headers"] = [fix(c) for c in data["headers"]]
            data["header_rows"] = [[fix(c) for c in r] for r in data["header_rows"]]
            data["rows"] = [[fix(c) for c in r] for r in data["rows"]]
            data["markdown"] = fix(data["markdown"]) + tail
            data["unresolved_notes"] = [n for n in data["unresolved_notes"] if n not in solved]
            data["_pending"] = [(n, a) for n, a in data.get("_pending", []) if n not in solved]
            t.caption, t.text = fix(t.caption), fix(t.text) + tail
            t.notes += shared
            t.norm_hash = compute_norm_hash("\n".join([t.text, *t.images]))
        for n in block:
            note = new_note(n.text, "body")
            note["anchors"] = [{"link_type": "table", "sentence": t.caption, "element_id": t.element_id} for t in targets]
            n.notes.insert(0, note)
            handled.add(n.element_id)
    for el in elements:
        if el.table_data:
            el.table_data.pop("_pending", None)
    return handled


def link_notes(elements: list) -> None:
    """Link body notes to the sentence they explain, and resolve 'NOTE n of Table X' across the document."""
    handled = _link_shared_notes(elements)
    tables: dict[str, list] = {}
    for el in elements:
        if el.element_type == "table" and (num := table_number(el.caption)):
            tables.setdefault(num, []).append(el)

    clause_start = 0
    for i, el in enumerate(elements):
        if i and (el.heading_path != elements[i - 1].heading_path or el.clause_id != elements[i - 1].clause_id):
            clause_start = i
        if el.element_type != "note":
            continue
        nid = note_id_of(el.text)
        if el.element_id in handled:
            note = el.notes[0]     # already linked to tables; sentences may cite it as well
        else:
            note = new_note(el.text, "body")
            el.notes.insert(0, note)
        begin = clause_start
        for j in range(i - 1, clause_start - 1, -1):   # numbering restarts: stop at the previous note of the same id
            if elements[j].element_type == "note" and nid and note_id_of(elements[j].text) == nid:
                begin = j + 1
                break
        if nid.isdigit():
            for cand in elements[begin:i]:
                for s in sentences(cand.text) if cand.element_type not in ("table", "note") else []:
                    if any(nid in nums and not tbl for nums, tbl in text_refs(s)):
                        note["anchors"].append({"link_type": "explicit", "sentence": s, "element_id": cand.element_id})
        if note["anchors"]:
            continue
        prev = next((elements[j] for j in range(i - 1, clause_start - 1, -1) if elements[j].element_type != "note"), None)
        if prev is not None:
            sents = sentences(prev.text) if prev.element_type != "table" else []
            note["anchors"].append({"link_type": "preceding", "sentence": prev.caption or (sents[-1] if sents else ""),
                                    "element_id": prev.element_id})
        else:
            note["anchors"].append({"link_type": "clause", "element_id": "",
                                    "sentence": el.heading_path[-1] if el.heading_path else ""})

    for el in elements:
        if el.element_type == "table":
            blocks = [n["text"] for n in el.notes] + [c for r in (el.table_data or {}).get("rows", []) for c in dict.fromkeys(r)]
        else:
            blocks = [el.text]
        for s in (s for b in blocks if "ote" in b.lower() for s in sentences(b)):
            for nums, tbl in text_refs(s):
                if not tbl or tbl == table_number(el.caption):
                    continue
                for num in nums:
                    src = next((n for t in tables.get(tbl, []) for n in t.notes
                                if n["source"] == "table" and n["note_id"] and "*" not in n["note_id"]
                                and covers(n["note_id"], num)), None)
                    entry = {"note_id": num, "text": src["text"] if src else "", "scope": "referenced",
                             "source": "cross_table", "target_table": tbl, "resolved": src is not None,
                             "anchors": [{"link_type": "explicit", "sentence": s, "element_id": el.element_id}]}
                    if entry not in el.notes:
                        el.notes.append(entry)
