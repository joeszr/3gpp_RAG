"""Quality gate: per-document checks that decide whether a document may enter the knowledge base."""
from __future__ import annotations

import re
from typing import Any

from .docx_cleaner import CLAUSE_RE
from .notes import covers
from .schema import CleanElement, DocManifest

# metric -> (threshold, "min" | "max")
THRESHOLDS: dict[str, tuple[float, str]] = {
    "clause_id_match_pct": (99.5, "min"),        # clause_id equals the number printed in the heading
    "heading_path_valid_pct": (99.5, "min"),     # every clause sits under its real parent
    "note_text_kept_pct": (100.0, "min"),        # every NOTE is present in the searchable text
    "note_linked_pct": (100.0, "min"),           # every NOTE has an anchor or applies to its whole table
    "note_link_errors": (0, "max"),              # marker and NOTE are both present but were not linked
    "unmapped_symbols": (0, "max"),
    "change_history_missing": (0, "max"),
    "empty_source_files": (0, "max"),            # every source file must contribute content
}
# First word of a heading that looks like a number, matched independently of CLAUSE_RE
_PRINTED_NUM_RE = re.compile(r"^((?:\d(?!GPP)|[A-Z]\d*\.)[\w.]*)\s")


def _pct(good: int, total: int) -> float:
    return 100.0 if not total else round(good / total * 100, 3)


def check_document(m: DocManifest, elements: list[CleanElement], stats: dict[str, Any]) -> dict[str, Any]:
    """Return metrics plus the list of failed checks."""
    numbered = matched = nested = valid = 0
    notes = kept = linked = markers = link_errors = 0
    missing_in_source: list[str] = []   # the specification cites a NOTE that it never defines
    for el in elements:
        if m.domain == "3gpp" and el.heading_path:
            if p := _PRINTED_NUM_RE.match(el.heading_path[-1]):
                numbered += 1
                matched += p.group(1) == el.clause_id
            ids = [c.group(1) for h in el.heading_path if (c := CLAUSE_RE.match(h))]
            if len(ids) > 1:
                nested += 1
                valid += all(b.startswith(a + ".") for a, b in zip(ids, ids[1:]))
        flat = re.sub(r"\s+", " ", el.text) if el.notes else ""
        for n in el.notes:
            if n["source"] == "cross_table":
                continue
            notes += 1
            kept += re.sub(r"\s+", " ", n["text"]) in flat
            linked += bool(n["anchors"]) or n["scope"] == "table"
        if el.table_data:
            ids_here = [n["note_id"] for n in el.notes if n["source"] == "table" and n["note_id"] and "*" not in n["note_id"]]
            for refs in el.table_data["row_notes"].values():
                markers += len(refs)
                link_errors += sum(not any(covers(i, r) for i in ids_here) for r in refs)
            for num in el.table_data["unresolved_notes"]:
                if re.search(rf"\bNOTE\s*{num}\s*:", el.text, re.I):
                    link_errors += 1
                else:
                    missing_in_source.append(f"{el.caption[:60] or el.clause_id}: NOTE {num}")
    produced = {el.source_file for el in elements}
    silent = [f for f in m.source_files if not f.lower().rsplit(".", 1)[0].endswith("_cover") and f.rsplit("/", 1)[-1] not in produced]
    metrics = {
        "clause_id_match_pct": _pct(matched, numbered),
        "heading_path_valid_pct": _pct(valid, nested),
        "notes": notes,
        "note_text_kept_pct": _pct(kept, notes),
        "note_linked_pct": _pct(linked, notes),
        "note_markers": markers,
        "note_link_errors": link_errors,
        "notes_missing_in_source": missing_in_source,
        "empty_source_files": len(silent),
        "unmapped_symbols": sum(stats.get("unmapped_symbols", {}).values()),
        "change_history_missing": int(stats.get("change_history_sections", 0) > 0 and not stats.get("change_history_rows")),
    }
    failed = [k for k, (limit, kind) in THRESHOLDS.items()
              if (metrics[k] < limit if kind == "min" else metrics[k] > limit)]
    if not elements:
        failed.append("empty_document")
    return {**metrics, "failed": failed}
