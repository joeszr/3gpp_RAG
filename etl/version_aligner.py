"""3GPP multi-version alignment, deduplication (merge identical), and diff modeling."""
from __future__ import annotations

import difflib
import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import replace
from typing import Any

from .notes import strip_markers
from .schema import ChangeHistoryEntry, CleanElement, DocManifest, VersionDiffRecord, VersionedUnit
from .text_utils import clean_text, compute_norm_hash

CAPTION_ID_RE = re.compile(r"^(Table|Figure)\s+([A-Z0-9]+(?:\.[A-Z0-9]+)*(?:-[A-Z0-9]+)?)", re.I)


def _normalize_caption_key(caption: str) -> str:
    if caption:
        if m := CAPTION_ID_RE.match(caption.strip()):
            return f"{m.group(1).lower()}_{m.group(2).lower()}"
        return compute_norm_hash(caption)[:8]
    return ""


def _clause_key(el: CleanElement) -> str:
    """Full clause number; numeric clauses inside an annex are kept apart from the body clauses."""
    root = el.heading_path[0] if el.heading_path else ""
    if m := re.match(r"^Annex\s+[A-Z]\b", root, re.I):
        if el.clause_id[:1].isdigit():
            return f"{m.group(0)}/{el.clause_id}"
    return el.clause_id or (" > ".join(el.heading_path) if el.heading_path else "root")


def _collapse_doc_to_alignment_units(
    manifest: DocManifest,
    elements: list[CleanElement],
) -> list[tuple[str, CleanElement]]:
    """
    Collapse fine-grained elements into stable alignment units:
      - Narrative elements (paragraph / steps / formula) within the same
        (clause_id, heading_path) are grouped into one clause_body unit.
      - Tables, code blocks, and images remain atomic units keyed by caption/seq.
    Returns list of (group_key, CleanElement); units sharing a group_key are told apart by content.
    """
    out: list[tuple[str, CleanElement]] = []
    # Buffer for current clause narrative
    buf_clause: str | None = None
    buf_hp: list[str] = []
    buf_els: list[CleanElement] = []
    unit_of: dict[str, CleanElement] = {}   # element_id -> unit that contains it

    def flush_buf():
        nonlocal buf_clause, buf_hp, buf_els
        if not buf_els:
            return
        merged_text = "\n\n".join(e.text for e in buf_els if e.text)
        merged_formulas = [f for e in buf_els for f in e.formulas]
        merged_refs = sorted({r for e in buf_els for r in e.cross_refs})[:30]
        pages = sorted({p for e in buf_els for p in e.page_range})
        first = buf_els[0]
        align_key = f"{_clause_key(first)}::clause_body"
        combined = CleanElement(
            element_id=first.element_id,
            doc_id=first.doc_id,
            domain=first.domain,
            doc_type=first.doc_type,
            clause_id=first.clause_id,
            heading_path=list(first.heading_path),
            level=first.level,
            element_type="clause_body",
            section_type=first.section_type,
            text=clean_text(merged_text),
            norm_hash=compute_norm_hash(merged_text),
            caption="",
            table_data=None,
            formulas=merged_formulas,
            images=list(dict.fromkeys(p for e in buf_els for p in e.images)),
            notes=[n for e in buf_els for n in e.notes],
            cross_refs=merged_refs,
            source_file=first.source_file,
            page_range=pages,
            order_idx=first.order_idx,
        )
        out.append((align_key, combined))
        unit_of.update({e.element_id: combined for e in buf_els})
        buf_clause = None
        buf_hp = []
        buf_els = []

    for el in elements:
        if el.element_type in ("table", "code", "image"):
            flush_buf()
            unit = replace(el, notes=list(el.notes))
            out.append((f"{_clause_key(el)}::{el.element_type}::{_normalize_caption_key(el.caption)}", unit))
            unit_of[el.element_id] = unit
        else:
            if buf_els and (el.clause_id != buf_clause or el.heading_path != buf_hp):
                flush_buf()
            buf_clause = el.clause_id
            buf_hp = list(el.heading_path)
            buf_els.append(el)

    flush_buf()

    # A table or figure can separate a note from its statement: give the statement's unit a copy as well
    for _, unit in list(out):
        for n in [n for n in unit.notes if n["source"] == "body"]:
            for target in {a["element_id"] for a in n["anchors"] if a.get("element_id") and a["link_type"] != "table"}:
                other = unit_of.get(target)
                if other is not None and other is not unit and n not in other.notes:
                    other.notes.append(n)
    return out


def _tokens(el: CleanElement) -> Counter:
    return Counter(re.findall(r"\w+", el.text.lower())[:4000])


def _similarity(a: Counter, b: Counter) -> float:
    return sum((a & b).values()) / max(1, sum((a | b).values()))


def _match_versions(
    versions: list[list[tuple[str, CleanElement]]], min_similarity: float = 0.3
) -> list[dict[str, CleanElement]]:
    """
    Give units of successive versions the same key when they are the same content. Matching happens only
    inside one clause/caption group: identical text first, then the most similar leftovers. Inserting a
    clause or paragraph therefore never shifts its neighbours.
    """
    known: dict[str, list[tuple[str, CleanElement]]] = defaultdict(list)
    result: list[dict[str, CleanElement]] = []
    for pairs in versions:
        groups: dict[str, list[CleanElement]] = defaultdict(list)
        for g, el in pairs:
            groups[g].append(el)
        assigned: dict[int, str] = {}
        for g, els in groups.items():
            olds = known[g]
            free = set(range(len(olds)))
            rest: list[CleanElement] = []
            for el in els:
                hit = next((i for i in sorted(free) if olds[i][1].norm_hash == el.norm_hash), None)
                if hit is None:
                    rest.append(el)
                else:
                    free.discard(hit)
                    assigned[id(el)] = olds[hit][0]
                    olds[hit] = (olds[hit][0], el)
            if len(els) == 1 and len(olds) == 1 and rest and free:
                scored = [(1.0, 0, 0)]   # the clause/table exists once in both versions
            else:
                old_tok = {i: _tokens(olds[i][1]) for i in free} if rest else {}
                scored = sorted(((_similarity(old_tok[i], t), i, j) for j, t in enumerate(map(_tokens, rest)) for i in free),
                                key=lambda x: (-x[0], x[1], x[2]))
            done: set[int] = set()
            for score, i, j in scored:
                if score >= min_similarity and i in free and j not in done:
                    free.discard(i)
                    done.add(j)
                    assigned[id(rest[j])] = olds[i][0]
                    olds[i] = (olds[i][0], rest[j])
            for j, el in enumerate(rest):
                if j not in done:
                    key = f"{g}::{len(olds)}"
                    olds.append((key, el))
                    assigned[id(el)] = key
        result.append({assigned[id(el)]: el for _, el in pairs})
    return result


def _diff_tables(old_tbl: dict[str, Any] | None, new_tbl: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compute row-level diff for modified tables using column 0 (e.g. Band/Param) as row key."""
    if not old_tbl or not new_tbl:
        return None
    old_rows = old_tbl.get("rows", [])
    new_rows = new_tbl.get("rows", [])
    old_headers = old_tbl.get("headers", [])
    new_headers = new_tbl.get("headers", [])

    # Drop identical rows first, then pair the remaining ones by row label and order of appearance
    same = Counter(map(tuple, old_rows)) & Counter(map(tuple, new_rows))

    def leftovers(rows: list[list[str]]) -> dict[str, list[str]]:
        budget, seen, out = same.copy(), Counter(), {}
        for r in rows:
            if budget[tuple(r)] > 0:
                budget[tuple(r)] -= 1
                continue
            label = strip_markers(r[0]) if r else ""
            seen[label] += 1
            out[label if seen[label] == 1 else f"{label}#{seen[label]}"] = r
        return out

    old_map, new_map = leftovers(old_rows), leftovers(new_rows)
    added = [{"key": k, "row": r} for k, r in new_map.items() if k not in old_map]
    removed = [{"key": k, "row": r} for k, r in old_map.items() if k not in new_map]
    modified = [{"key": k, "old_row": old_map[k], "new_row": r} for k, r in new_map.items() if k in old_map]

    return {
        "headers_changed": old_headers != new_headers,
        "old_row_count": len(old_rows),
        "new_row_count": len(new_rows),
        "added_count": len(added),
        "removed_count": len(removed),
        "modified_count": len(modified),
        "added_rows": added,
        "removed_rows": removed,
        "modified_rows": modified,
        "added_rows_sample": added[:15],
        "removed_rows_sample": removed[:15],
        "modified_rows_sample": modified[:15],
    }


def _diff_notes(old_el: CleanElement, new_el: CleanElement) -> dict[str, list[str]]:
    old_n = {n["text"] for n in old_el.notes if n["source"] == "table"}
    new_n = {n["text"] for n in new_el.notes if n["source"] == "table"}
    return {"added": sorted(new_n - old_n), "removed": sorted(old_n - new_n)}


_CR_TOKEN_RE = re.compile(
    r"\b(?:CA|DC|SUL|V2X)_[\w()\-]+|\bNS_\d+\w*|\bn\d{1,3}[A-Z]?\b|\b\d{1,2}[A-Z]?(?:\.\d+[A-Za-z]{0,2}\d?){1,6}\b"
)


def _ver_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def _related_crs(crs: list[dict[str, str]], old_ver: str, new_ver: str, clause: str, changed: str) -> tuple[list[dict[str, Any]], int]:
    """
    CRs approved between the two versions whose subject names this clause or a changed band/combination.
    A CR is linked only when at least half of the identifiers in its subject occur in the change.
    """
    window = [c for c in crs if _ver_tuple(old_ver) < _ver_tuple(c["new_version"]) <= _ver_tuple(new_ver)]
    here = set(_CR_TOKEN_RE.findall(changed)) | {clause}
    scored = []
    for c in window:
        ids = {t for t in _CR_TOKEN_RE.findall(re.sub(r"\b(?:TS|TR)?\s*\d{2}\.\d{3}(?:-\d+)?", " ", c["subject"]))}
        hit = ids & here
        if hit and len(hit) * 2 >= len(ids):
            scored.append((len(hit) / len(ids), len(hit), {**c, "matched_on": sorted(hit)}))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [c for _, _, c in scored[:5]], len(window)


def _make_text_diff(old_text: str, new_text: str, old_label: str, new_label: str, max_chars: int = 2000) -> tuple[str, str]:
    """Return (unified_diff_snippet, short_summary)."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    diff_lines = list(
        difflib.unified_diff(old_lines, new_lines, fromfile=old_label, tofile=new_label, lineterm="", n=1)
    )
    added_n = sum(1 for l in diff_lines if l.startswith("+") and not l.startswith("+++"))
    removed_n = sum(1 for l in diff_lines if l.startswith("-") and not l.startswith("---"))
    joined = "\n".join(diff_lines)
    if len(joined) > max_chars:
        joined = joined[:max_chars] + "\n... [diff truncated]"
    summary = f"文本发生变更（+{added_n} 行 / -{removed_n} 行）"
    return joined, summary


def _fmt_ver_date(version: str, pub_date: str) -> str:
    return f"{version} ({pub_date})" if pub_date else version


def _make_unit_id(prefix: str, key: str, version: str) -> str:
    h = hashlib.md5(f"{prefix}|{key}|{version}".encode("utf-8")).hexdigest()[:12]
    return f"{prefix}::{h}"


def _element_to_single_unit(manifest: DocManifest, el: CleanElement, align_key: str) -> VersionedUnit:
    ver_label = _fmt_ver_date(manifest.version, manifest.pub_date) if manifest.version else ""
    return VersionedUnit(
        unit_id=_make_unit_id(manifest.doc_id, align_key, manifest.version or "1"),
        domain=manifest.domain,
        doc_type=manifest.doc_type,
        doc_id=manifest.doc_id,
        spec_id=manifest.spec_id,
        clause_id=el.clause_id,
        heading_path=el.heading_path,
        element_type=el.element_type,
        section_type=el.section_type,
        text=el.text,
        norm_hash=el.norm_hash,
        caption=el.caption,
        table_data=el.table_data,
        formulas=el.formulas,
        images=el.images,
        notes=el.notes,
        cross_refs=el.cross_refs,
        versions=[manifest.version] if manifest.version else [],
        releases=[manifest.release] if manifest.release else [],
        pub_dates=[manifest.pub_date] if manifest.pub_date else [],
        valid_from=ver_label,
        valid_to=ver_label,
        is_latest=manifest.is_latest,
        change_status="single_version",
        diff_group_id="",
        course=manifest.course,
        semester=manifest.semester,
        topic=manifest.topic,
        source_files=[el.source_file] if el.source_file else list(manifest.source_files),
        page_range=el.page_range,
    )


def align_and_merge_versions(
    manifests: list[DocManifest],
    doc_elements: dict[str, list[CleanElement]],
    change_histories: list[ChangeHistoryEntry],
) -> tuple[list[VersionedUnit], list[VersionDiffRecord], dict[str, Any]]:
    """
    Align multi-version 3GPP specs (merge unchanged, split modified/added/deprecated,
    and emit VersionDiffRecords); pass single-version & experiment docs through cleanly.
    """
    all_units: list[VersionedUnit] = []
    all_diffs: list[VersionDiffRecord] = []
    alignment_stats: dict[str, Any] = {"multi_version_specs": {}}

    # Successive versions repeat the older part of the history table: keep each CR once
    crs_by_spec: dict[str, list[dict[str, str]]] = defaultdict(list)
    for ch in change_histories:
        cr = {"cr": ch.cr, "date": ch.date, "cat": ch.cat, "subject": ch.subject, "new_version": ch.new_version}
        if cr not in crs_by_spec[ch.spec_id]:
            crs_by_spec[ch.spec_id].append(cr)

    # Group 3GPP docs by spec_id; experiments stay standalone
    gpp_groups: dict[str, list[DocManifest]] = defaultdict(list)
    standalone_docs: list[DocManifest] = []

    for m in manifests:
        if m.domain == "3gpp" and m.spec_id:
            gpp_groups[m.spec_id].append(m)
        else:
            standalone_docs.append(m)

    # 1. Standalone experiment documents
    for m in standalone_docs:
        els = doc_elements.get(m.doc_id, [])
        for akey, el in _match_versions([_collapse_doc_to_alignment_units(m, els)])[0].items():
            all_units.append(_element_to_single_unit(m, el, akey))

    # 2. 3GPP specs (single or multi-version)
    for spec_id, group in sorted(gpp_groups.items()):
        group.sort(key=lambda x: x.version_num)
        if len(group) == 1:
            m = group[0]
            els = doc_elements.get(m.doc_id, [])
            for akey, el in _match_versions([_collapse_doc_to_alignment_units(m, els)])[0].items():
                all_units.append(_element_to_single_unit(m, el, akey))
            continue

        # Multi-version alignment (supports 2+ versions chronologically)
        # Collapse each version into ordered dict: align_key -> CleanElement
        matched = _match_versions([_collapse_doc_to_alignment_units(m, doc_elements.get(m.doc_id, [])) for m in group])
        ver_maps = [(m, dmap, list(dmap)) for m, dmap in zip(group, matched)]

        # Collect union of all alignment keys preserving latest-first / chronological order
        all_keys: list[str] = []
        seen_k: set[str] = set()
        for _, _, order in ver_maps:
            for k in order:
                if k not in seen_k:
                    seen_k.add(k)
                    all_keys.append(k)

        spec_stat = {
            "versions": [f"{m.version} ({m.pub_date})" for m, _, _ in ver_maps],
            "total_aligned_keys": len(all_keys),
            "unchanged_merged": 0,
            "modified_pairs": 0,
            "added": 0,
            "deprecated": 0,
        }

        latest_manifest = group[-1]

        for akey in all_keys:
            # Build timeline of appearances: list of (manifest, element)
            present = [(m, dmap[akey]) for m, dmap, _ in ver_maps if akey in dmap]
            if not present:
                continue

            # Group consecutive identical norm_hash runs across versions
            runs: list[list[tuple[DocManifest, CleanElement]]] = []
            for item in present:
                if runs and runs[-1][-1][1].norm_hash == item[1].norm_hash:
                    runs[-1].append(item)
                else:
                    runs.append([item])

            diff_group_id = f"{spec_id}::{akey}"

            def unit_scope(el: CleanElement) -> str:
                rows = (el.table_data or {}).get("rows", [])
                return " ".join([el.caption, *(strip_markers(r[0]) for r in rows if r)])

            # Case A: Present in ALL versions and identical across all -> 1 merged unchanged unit
            if len(runs) == 1 and len(present) == len(ver_maps):
                run = runs[0]
                first_m, el = run[0]
                last_m, last_el = run[-1]
                all_units.append(
                    VersionedUnit(
                        unit_id=_make_unit_id(spec_id.replace(" ", "_"), akey, "merged"),
                        domain="3gpp",
                        doc_type=last_m.doc_type,
                        doc_id=last_m.doc_id,
                        spec_id=spec_id,
                        clause_id=last_el.clause_id,
                        heading_path=last_el.heading_path,
                        element_type=last_el.element_type,
                        section_type=last_el.section_type,
                        text=last_el.text,
                        norm_hash=last_el.norm_hash,
                        caption=last_el.caption,
                        table_data=last_el.table_data,
                        formulas=last_el.formulas,
                        images=last_el.images,
                        notes=last_el.notes,
                        cross_refs=last_el.cross_refs,
                        versions=[m.version for m, _ in run],
                        releases=list(dict.fromkeys(m.release for m, _ in run)),
                        pub_dates=[m.pub_date for m, _ in run if m.pub_date],
                        valid_from=_fmt_ver_date(first_m.version, first_m.pub_date),
                        valid_to=_fmt_ver_date(last_m.version, last_m.pub_date),
                        is_latest=True,
                        change_status="unchanged",
                        diff_group_id="",
                        source_files=list(dict.fromkeys(e.source_file for _, e in run if e.source_file)),
                    )
                )
                spec_stat["unchanged_merged"] += 1
                continue

            # Case B: Added only in latest version(s)
            if len(runs) == 1 and present[0][0].version_num > group[0].version_num and present[-1][0].version_num == latest_manifest.version_num:
                run = runs[0]
                first_m, el = run[0]
                last_m, last_el = run[-1]
                uid = _make_unit_id(last_m.doc_id, akey, last_m.version)
                all_units.append(
                    VersionedUnit(
                        unit_id=uid,
                        domain="3gpp",
                        doc_type=last_m.doc_type,
                        doc_id=last_m.doc_id,
                        spec_id=spec_id,
                        clause_id=last_el.clause_id,
                        heading_path=last_el.heading_path,
                        element_type=last_el.element_type,
                        section_type=last_el.section_type,
                        text=last_el.text,
                        norm_hash=last_el.norm_hash,
                        caption=last_el.caption,
                        table_data=last_el.table_data,
                        formulas=last_el.formulas,
                        images=last_el.images,
                        notes=last_el.notes,
                        cross_refs=last_el.cross_refs,
                        versions=[m.version for m, _ in run],
                        releases=list(dict.fromkeys(m.release for m, _ in run)),
                        pub_dates=[m.pub_date for m, _ in run if m.pub_date],
                        valid_from=_fmt_ver_date(first_m.version, first_m.pub_date),
                        valid_to=_fmt_ver_date(last_m.version, last_m.pub_date),
                        is_latest=True,
                        change_status="added",
                        diff_group_id=diff_group_id,
                        source_files=list(dict.fromkeys(e.source_file for _, e in run if e.source_file)),
                    )
                )
                prev_m = group[group.index(first_m) - 1]
                crs, window = _related_crs(crs_by_spec[spec_id], prev_m.version, first_m.version, last_el.clause_id, unit_scope(last_el))
                all_diffs.append(
                    VersionDiffRecord(
                        diff_id=f"diff::{hashlib.md5(f'{diff_group_id}::added'.encode()).hexdigest()[:12]}",
                        diff_group_id=diff_group_id,
                        spec_id=spec_id,
                        clause_id=last_el.clause_id,
                        heading_path=last_el.heading_path,
                        element_type=last_el.element_type,
                        caption=last_el.caption,
                        from_version=prev_m.version,
                        from_release=prev_m.release,
                        from_date=prev_m.pub_date,
                        to_version=first_m.version,
                        to_release=first_m.release,
                        to_date=first_m.pub_date,
                        change_type="added",
                        diff_summary=f"在 {first_m.release} v{first_m.version} ({first_m.pub_date}) 中新增该{last_el.element_type}内容。",
                        new_unit_id=uid,
                        related_crs=crs,
                        cr_window_count=window,
                    )
                )
                spec_stat["added"] += 1
                continue

            # Case C: Deprecated (present in older version(s), absent in latest)
            if present[-1][0].version_num < latest_manifest.version_num:
                run = runs[-1]
                first_m, _ = runs[0][0]
                last_m, last_el = run[-1]
                uid = _make_unit_id(last_m.doc_id, akey, last_m.version)
                all_units.append(
                    VersionedUnit(
                        unit_id=uid,
                        domain="3gpp",
                        doc_type=last_m.doc_type,
                        doc_id=last_m.doc_id,
                        spec_id=spec_id,
                        clause_id=last_el.clause_id,
                        heading_path=last_el.heading_path,
                        element_type=last_el.element_type,
                        section_type=last_el.section_type,
                        text=last_el.text,
                        norm_hash=last_el.norm_hash,
                        caption=last_el.caption,
                        table_data=last_el.table_data,
                        formulas=last_el.formulas,
                        images=last_el.images,
                        notes=last_el.notes,
                        cross_refs=last_el.cross_refs,
                        versions=[m.version for m, _ in present],
                        releases=list(dict.fromkeys(m.release for m, _ in present)),
                        pub_dates=[m.pub_date for m, _ in present if m.pub_date],
                        valid_from=_fmt_ver_date(first_m.version, first_m.pub_date),
                        valid_to=_fmt_ver_date(last_m.version, last_m.pub_date),
                        is_latest=False,
                        change_status="deprecated",
                        diff_group_id=diff_group_id,
                        source_files=list(dict.fromkeys(e.source_file for _, e in present if e.source_file)),
                    )
                )
                crs, window = _related_crs(crs_by_spec[spec_id], last_m.version, latest_manifest.version, last_el.clause_id, unit_scope(last_el))
                all_diffs.append(
                    VersionDiffRecord(
                        diff_id=f"diff::{hashlib.md5(f'{diff_group_id}::deprecated'.encode()).hexdigest()[:12]}",
                        diff_group_id=diff_group_id,
                        spec_id=spec_id,
                        clause_id=last_el.clause_id,
                        heading_path=last_el.heading_path,
                        element_type=last_el.element_type,
                        caption=last_el.caption,
                        from_version=last_m.version,
                        from_release=last_m.release,
                        from_date=last_m.pub_date,
                        to_version=latest_manifest.version,
                        to_release=latest_manifest.release,
                        to_date=latest_manifest.pub_date,
                        change_type="deprecated",
                        diff_summary=f"该内容在 {last_m.release} v{last_m.version} ({last_m.pub_date}) 存在，但在 {latest_manifest.release} v{latest_manifest.version} ({latest_manifest.pub_date}) 中已删除或移位。",
                        old_unit_id=uid,
                        related_crs=crs,
                        cr_window_count=window,
                    )
                )
                spec_stat["deprecated"] += 1
                continue

            # Case D: Modified across versions -> emit each distinct version run + pairwise DiffRecords
            run_unit_ids: list[str] = []
            for r_idx, run in enumerate(runs):
                first_m, _ = run[0]
                last_m, last_el = run[-1]
                is_last_run = r_idx == len(runs) - 1
                uid = _make_unit_id(last_m.doc_id, akey, last_m.version)
                run_unit_ids.append(uid)
                prev_ver = runs[r_idx - 1][-1][0].version if r_idx > 0 else ""
                next_ver = runs[r_idx + 1][0][0].version if not is_last_run else ""
                all_units.append(
                    VersionedUnit(
                        unit_id=uid,
                        domain="3gpp",
                        doc_type=last_m.doc_type,
                        doc_id=last_m.doc_id,
                        spec_id=spec_id,
                        clause_id=last_el.clause_id,
                        heading_path=last_el.heading_path,
                        element_type=last_el.element_type,
                        section_type=last_el.section_type,
                        text=last_el.text,
                        norm_hash=last_el.norm_hash,
                        caption=last_el.caption,
                        table_data=last_el.table_data,
                        formulas=last_el.formulas,
                        images=last_el.images,
                        notes=last_el.notes,
                        cross_refs=last_el.cross_refs,
                        versions=[m.version for m, _ in run],
                        releases=list(dict.fromkeys(m.release for m, _ in run)),
                        pub_dates=[m.pub_date for m, _ in run if m.pub_date],
                        valid_from=_fmt_ver_date(first_m.version, first_m.pub_date),
                        valid_to=_fmt_ver_date(last_m.version, last_m.pub_date),
                        is_latest=is_last_run and (last_m.version_num == latest_manifest.version_num),
                        change_status="modified" if is_last_run else "superseded",
                        diff_group_id=diff_group_id,
                        supersedes=prev_ver,
                        superseded_by=next_ver,
                        source_files=list(dict.fromkeys(e.source_file for _, e in run if e.source_file)),
                    )
                )

            # Emit DiffRecords between consecutive distinct runs
            for r_idx in range(len(runs) - 1):
                old_m, old_el = runs[r_idx][-1]
                new_m, new_el = runs[r_idx + 1][0]
                old_lbl = f"{spec_id} v{old_m.version} ({old_m.pub_date})"
                new_lbl = f"{spec_id} v{new_m.version} ({new_m.pub_date})"
                tbl_diff = _diff_tables(old_el.table_data, new_el.table_data) if new_el.element_type == "table" else None
                txt_diff, txt_sum = _make_text_diff(old_el.text, new_el.text, old_lbl, new_lbl)
                if tbl_diff:
                    changed_rows = [r for kind in ("added_rows", "removed_rows", "modified_rows") for r in tbl_diff.pop(kind)]
                    changed = " ".join(str(v) for r in changed_rows for v in r.values())
                    tbl_diff["notes_changed"] = _diff_notes(old_el, new_el)
                else:
                    changed = "\n".join(l for l in difflib.ndiff(old_el.text.splitlines(), new_el.text.splitlines()) if l[:1] in "+-") \
                        if len(old_el.text) + len(new_el.text) < 60000 else ""
                crs, window = _related_crs(crs_by_spec[spec_id], old_m.version, new_m.version, new_el.clause_id, changed)
                if tbl_diff:
                    summary = (
                        f"表格变更（{old_lbl} → {new_lbl}）："
                        f"新增 {tbl_diff['added_count']} 行，修改 {tbl_diff['modified_count']} 行，删除 {tbl_diff['removed_count']} 行；"
                        f"注释新增/改写 {len(tbl_diff['notes_changed']['added'])} 条，移除 {len(tbl_diff['notes_changed']['removed'])} 条。"
                    )
                else:
                    summary = f"{old_lbl} → {new_lbl}：{txt_sum}"
                all_diffs.append(
                    VersionDiffRecord(
                        diff_id=f"diff::{hashlib.md5(f'{diff_group_id}::{old_m.version}->{new_m.version}'.encode()).hexdigest()[:12]}",
                        diff_group_id=diff_group_id,
                        spec_id=spec_id,
                        clause_id=new_el.clause_id or old_el.clause_id,
                        heading_path=new_el.heading_path or old_el.heading_path,
                        element_type=new_el.element_type,
                        caption=new_el.caption or old_el.caption,
                        from_version=old_m.version,
                        from_release=old_m.release,
                        from_date=old_m.pub_date,
                        to_version=new_m.version,
                        to_release=new_m.release,
                        to_date=new_m.pub_date,
                        change_type="modified",
                        diff_summary=summary,
                        text_diff=txt_diff,
                        table_row_diff=tbl_diff,
                        old_unit_id=run_unit_ids[r_idx],
                        new_unit_id=run_unit_ids[r_idx + 1],
                        related_crs=crs,
                        cr_window_count=window,
                    )
                )
            spec_stat["modified_pairs"] += 1

        alignment_stats["multi_version_specs"][spec_id] = spec_stat

    repeated = [uid for uid, n in Counter(u.unit_id for u in all_units).items() if n > 1]
    if repeated:
        raise ValueError(f"duplicate unit_id: {repeated[:3]}")
    return all_units, all_diffs, alignment_stats
