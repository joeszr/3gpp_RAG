"""
End-to-end enterprise structured data cleaning pipeline for Telecom (3GPP) & Experiment RAG.

Outputs:
  data/staging/manifest.jsonl          - Canonical asset catalog
  data/cleaned/docs/<doc_id>.json      - Per-document structured IR
  data/cleaned/knowledge_units.jsonl   - Version-aware deduplicated structured knowledge units
  data/cleaned/version_diffs.jsonl     - Multi-version comparison & diff records
  data/cleaned/change_history.jsonl    - Structured 3GPP Annex Change History (CR logs)
  data/cleaned/glossary.json           - Global 3GPP abbreviations dictionary
  data/cleaned/assets/images/          - Deduplicated extracted figures/diagrams
  data/cleaned/qa_report.json & .md    - Automated Data QA Gate report

Documents that fail the quality gate are marked "quarantined" and never reach knowledge_units.jsonl.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .docx_cleaner import clean_docx_files, extract_3gpp_header_metadata
from .pdf_cleaner import clean_pdf_file
from .quality_gate import THRESHOLDS, check_document
from .schema import ChangeHistoryEntry, CleanElement, DocManifest
from .text_utils import (
    count_garbled_chars,
    file_sha256,
    parse_3gpp_filename_info,
    part_sort_key,
)
from .version_aligner import align_and_merge_versions

RAG_ROOT = Path(r"e:\PyProject\Learn\RAG")
RAW_DIR = RAG_ROOT / "data" / "raw"
STAGING_DIR = RAG_ROOT / "data" / "staging"
CLEANED_DIR = RAG_ROOT / "data" / "cleaned"
IMAGE_DIR = CLEANED_DIR / "assets" / "images"
DOCS_IR_DIR = CLEANED_DIR / "docs"

# Curated metadata enrichment for private experiment files whose filenames are brief
EXPERIMENT_META_HINTS: dict[str, dict[str, str]] = {
    "2022秋季学期信通院电子电路基础实验（下）课程要求.pdf": {
        "doc_id": "LAB_2022_ELECTRONIC_CIRCUIT_REQ",
        "doc_type": "lab_requirement",
        "course": "电子电路基础实验（下）",
        "semester": "2022-秋",
        "topic": "电子电路基础实验课程要求与考核安排",
    },
    "2024年现代通信技术实验-软件定义网络部分实验要求.pdf": {
        "doc_id": "LAB_2024_MODERN_COMM_SDN_REQ",
        "doc_type": "lab_requirement",
        "course": "现代通信技术实验",
        "semester": "2024",
        "topic": "软件定义网络（SDN）实验要求",
    },
    "FIR滤波器实验要求.docx": {
        "doc_id": "LAB_FIR_FILTER_REQ",
        "doc_type": "lab_requirement",
        "course": "数字信号处理/通信原理实验",
        "semester": "",
        "topic": "FIR数字滤波器设计与实现",
    },
    "实验二指导.pdf": {
        "doc_id": "LAB_EXP2_AM_SIGNAL_GUIDE",
        "doc_type": "lab_guide",
        "course": "通信电子电路/通信原理实验",
        "semester": "",
        "topic": "实验二：AM信号产生与测量指导",
    },
    "指定实验4：5G NR时频帧结构.pdf": {
        "doc_id": "LAB_EXP4_5G_NR_FRAME_STRUCT",
        "doc_type": "lab_guide",
        "course": "移动网络仿真与规划课程设计",
        "semester": "",
        "topic": "指定实验4：5G NR时频帧结构",
    },
}


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def build_manifests() -> tuple[list[DocManifest], dict[str, list[Path]]]:
    """Discover all raw + staged files, group multi-part 3GPP specs, and build manifests."""
    manifests: list[DocManifest] = []
    doc_files_map: dict[str, list[Path]] = {}

    # --- 1. 3GPP documents ---
    gpp_raw = RAW_DIR / "3GPP"
    gpp_staged = STAGING_DIR / "3GPP"
    grouped: dict[str, list[tuple[Path, dict[str, Any]]]] = defaultdict(list)

    for p in sorted(gpp_raw.iterdir()):
        if not p.is_file():
            continue
        info = parse_3gpp_filename_info(p.name)
        if not info:
            continue
        actual_path = p
        # Use converted docx from staging if raw is legacy .doc
        if p.suffix.lower() == ".doc":
            cand = gpp_staged / (p.stem + ".docx")
            if cand.exists():
                actual_path = cand
        grouped[info["logical_key"]].append((actual_path, info))

    # Determine latest version per spec_id
    max_ver_by_spec: dict[str, int] = defaultdict(int)
    for lkey, items in grouped.items():
        info = items[0][1]
        max_ver_by_spec[info["spec_id"]] = max(max_ver_by_spec[info["spec_id"]], info["version_num"])

    for lkey, items in sorted(grouped.items()):
        items.sort(key=lambda x: part_sort_key(x[0].name))
        paths = [x[0] for x in items]
        info = items[0][1]
        doc_id = f"3GPP_{lkey}"

        # Extract pub_date and full_title from cover or first file
        hdr_meta = {"pub_date": "", "full_title": ""}
        for cand_p in paths:
            if cand_p.suffix.lower() == ".docx":
                m_meta = extract_3gpp_header_metadata(cand_p)
                if m_meta["pub_date"] and not hdr_meta["pub_date"]:
                    hdr_meta["pub_date"] = m_meta["pub_date"]
                if m_meta["full_title"] and not hdr_meta["full_title"]:
                    hdr_meta["full_title"] = m_meta["full_title"]
                if hdr_meta["pub_date"] and hdr_meta["full_title"]:
                    break

        combined_hash = hashlib.sha256(
            "".join(file_sha256(p) for p in paths).encode("utf-8")
        ).hexdigest()

        rel_sources = [str(p.relative_to(RAG_ROOT / "data")).replace("\\", "/") for p in paths]
        manifests.append(
            DocManifest(
                doc_id=doc_id,
                domain="3gpp",
                doc_type=info["doc_type"],
                source_files=rel_sources,
                sha256=combined_hash,
                lang="en",
                spec_id=info["spec_id"],
                spec_num=info["spec_num"],
                release=info["release"],
                version=info["version"],
                version_num=info["version_num"],
                pub_date=hdr_meta["pub_date"],
                full_title=hdr_meta["full_title"],
                is_latest=(info["version_num"] == max_ver_by_spec[info["spec_id"]]),
            )
        )
        doc_files_map[doc_id] = paths

    # --- 2. Private experiment documents ---
    exp_raw = RAW_DIR / "experiment"
    for p in sorted(exp_raw.iterdir()):
        if not p.is_file() or p.suffix.lower() not in (".pdf", ".docx"):
            continue
        hint = EXPERIMENT_META_HINTS.get(p.name, {})
        doc_id = hint.get("doc_id") or f"LAB_{re.sub(r'[^A-Za-z0-9_]+', '_', p.stem)[:32]}"
        rel_src = str(p.relative_to(RAG_ROOT / "data")).replace("\\", "/")
        manifests.append(
            DocManifest(
                doc_id=doc_id,
                domain="experiment",
                doc_type=hint.get("doc_type", "lab_requirement"),
                source_files=[rel_src],
                sha256=file_sha256(p),
                lang="zh-en",
                full_title=hint.get("topic", p.stem),
                is_latest=True,
                course=hint.get("course", ""),
                semester=hint.get("semester", ""),
                topic=hint.get("topic", p.stem),
            )
        )
        doc_files_map[doc_id] = [p]

    return manifests, doc_files_map


def _clean_one(m: DocManifest, paths: list[Path]):
    """Clean one logical document (runs in a worker process)."""
    t0 = time.time()
    triage: list[str] = []
    if paths[0].suffix.lower() == ".pdf":
        els, st, triage = clean_pdf_file(paths[0], doc_id=m.doc_id, doc_type=m.doc_type, image_dir=IMAGE_DIR)
        gl: dict[str, str] = {}
        ch: list[ChangeHistoryEntry] = []
    else:
        els, gl, ch, st = clean_docx_files(
            paths, doc_id=m.doc_id, domain=m.domain, doc_type=m.doc_type,
            spec_id=m.spec_id, version=m.version, image_dir=IMAGE_DIR,
        )
        if st.get("ole_math_images", 0) > 0:
            triage.append(f"contains_{st['ole_math_images']}_legacy_OLE_formula_or_VML_images")
    return els, gl, ch, {**st, "elapsed_sec": round(time.time() - t0, 2)}, triage


def run_pipeline() -> dict[str, Any]:
    t0 = time.time()
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    CLEANED_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_IR_DIR.mkdir(parents=True, exist_ok=True)
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)

    print("[1/4] Building asset manifests...", flush=True)
    manifests, doc_files_map = build_manifests()
    print(f"      Found {len(manifests)} logical documents.", flush=True)

    doc_elements: dict[str, list[CleanElement]] = {}
    global_glossary: dict[str, dict[str, Any]] = {}
    all_change_history: list[ChangeHistoryEntry] = []
    per_doc_stats: dict[str, Any] = {}

    print("[2/4] Cleaning documents into structured IR...", flush=True)
    results: dict[str, Any] = {}
    workers = min(3, os.cpu_count() or 1)   # more workers only compete for memory bandwidth
    with ProcessPoolExecutor(max_workers=workers) as pool:
        # Largest documents first, so the pool stays busy until the end
        size = {m.doc_id: sum(p.stat().st_size for p in doc_files_map[m.doc_id]) for m in manifests}
        futures = {pool.submit(_clean_one, m, doc_files_map[m.doc_id]): m
                   for m in sorted(manifests, key=lambda x: -size[x.doc_id])}
        for fut in as_completed(futures):
            m = futures[fut]
            try:
                results[m.doc_id] = fut.result()
                els, st = results[m.doc_id][0], results[m.doc_id][3]
                print(f"      [OK] {m.doc_id:<36} | elements={len(els):<5} | tables={st.get('tables_extracted', 0):<4} "
                      f"| pub={m.pub_date or '-':<7} | {st['elapsed_sec']}s", flush=True)
            except Exception as exc:
                m.parse_status = "failed"
                m.triage_notes.append(f"error: {exc!r}")
                print(f"      [FAIL] {m.doc_id}: {exc!r}", flush=True)

    # Merge in manifest order so that the output does not depend on scheduling
    for m in manifests:
        if m.doc_id not in results:
            continue
        els, gl, ch, st, triage = results[m.doc_id]
        m.triage_notes.extend(triage)
        m.parse_status = "ok" if els else "partial"
        doc_elements[m.doc_id] = els
        all_change_history.extend(ch)
        for term, defn in gl.items():
            entry = global_glossary.setdefault(term, {"definition": defn, "sources": []})
            if (m.spec_id or m.doc_id) not in entry["sources"]:
                entry["sources"].append(m.spec_id or m.doc_id)
        ir_payload = {"manifest": m.to_dict(), "stats": st, "elements": [e.to_dict() for e in els]}
        (DOCS_IR_DIR / f"{m.doc_id}.json").write_text(json.dumps(ir_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        per_doc_stats[m.doc_id] = {**st, "elements_count": len(els)}

    global_glossary = dict(sorted(global_glossary.items()))
    _write_jsonl(CLEANED_DIR / "change_history.jsonl", [c.to_dict() for c in all_change_history])
    (CLEANED_DIR / "glossary.json").write_text(json.dumps(global_glossary, ensure_ascii=False, indent=2), encoding="utf-8")
    qa_report = _align_and_report(manifests, doc_elements, all_change_history, global_glossary, per_doc_stats, t0)
    print(f"Done in {qa_report['elapsed_sec']}s! QA report saved to data/cleaned/qa_report.md")
    return qa_report


def _align_and_report(
    manifests: list[DocManifest],
    doc_elements: dict[str, list[CleanElement]],
    change_history: list[ChangeHistoryEntry],
    glossary: dict[str, Any],
    per_doc_stats: dict[str, Any],
    t0: float,
) -> dict[str, Any]:
    """Quality gate -> version alignment -> knowledge units, diffs and QA report."""
    print("[3/4] Running quality gate and multi-version alignment...", flush=True)
    gate: dict[str, Any] = {}
    for m in manifests:
        if m.doc_id not in doc_elements:
            continue
        gate[m.doc_id] = check_document(m, doc_elements[m.doc_id], per_doc_stats.get(m.doc_id, {}))
        if gate[m.doc_id]["failed"]:
            m.parse_status = "quarantined"
            print(f"      [QUARANTINE] {m.doc_id}: {gate[m.doc_id]['failed']}", flush=True)
        elif m.parse_status == "quarantined":
            m.parse_status = "ok"
    _write_jsonl(STAGING_DIR / "manifest.jsonl", [m.to_dict() for m in manifests])

    accepted = [m for m in manifests if m.parse_status == "ok"]
    units, diffs, align_stats = align_and_merge_versions(accepted, doc_elements, change_history)
    _write_jsonl(CLEANED_DIR / "knowledge_units.jsonl", [u.to_dict() for u in units])
    _write_jsonl(CLEANED_DIR / "version_diffs.jsonl", [d.to_dict() for d in diffs])

    print("[4/4] Writing QA report...", flush=True)
    total_chars = sum(len(u.text) for u in units)
    garbled = sum(count_garbled_chars(u.text) for u in units)
    empty_units = sum(1 for u in units if not u.text.strip() and not u.images)
    status_counts = Counter(u.change_status for u in units)
    type_counts = Counter(u.element_type for u in units)
    domain_counts = Counter(u.domain for u in units)
    missing_pub_date = [m.doc_id for m in manifests if m.domain == "3gpp" and not m.pub_date]

    qa_report = {
        "elapsed_sec": round(time.time() - t0, 2),
        "documents": {
            "total_logical_docs": len(manifests),
            "parsed_ok": sum(1 for m in manifests if m.parse_status == "ok"),
            "failed": [m.doc_id for m in manifests if m.parse_status == "failed"],
            "quarantined": [m.doc_id for m in manifests if m.parse_status == "quarantined"],
            "missing_3gpp_pub_date": missing_pub_date,
        },
        "knowledge_units": {
            "total_units": len(units),
            "latest_units": sum(1 for u in units if u.is_latest),
            "historical_only_units": sum(1 for u in units if not u.is_latest),
            "by_domain": dict(domain_counts),
            "by_element_type": dict(type_counts),
            "by_change_status": dict(status_counts),
        },
        "version_diffs": {
            "total_diff_records": len(diffs),
            "by_change_type": dict(Counter(d.change_type for d in diffs)),
            "alignment_summary": align_stats["multi_version_specs"],
        },
        "auxiliary_assets": {
            "glossary_terms": len(glossary),
            "change_history_entries": len(change_history),
            "extracted_images_on_disk": len(list(IMAGE_DIR.glob("*"))) if IMAGE_DIR.exists() else 0,
        },
        "quality_metrics": {
            "total_chars": total_chars,
            "garbled_chars": garbled,
            "garbled_rate_pct": round((garbled / max(1, total_chars)) * 100, 5),
            "empty_units": empty_units,
        },
        "quality_gate": {"thresholds": {k: f"{'>=' if kind == 'min' else '<='} {v}" for k, (v, kind) in THRESHOLDS.items()},
                         "documents": gate},
        "per_doc_stats": per_doc_stats,
        "triage_warnings": {m.doc_id: m.triage_notes for m in manifests if m.triage_notes},
    }

    (CLEANED_DIR / "qa_report.json").write_text(
        json.dumps(qa_report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _write_qa_markdown(CLEANED_DIR / "qa_report.md", qa_report, manifests)
    return qa_report


def _write_qa_markdown(path: Path, qa: dict[str, Any], manifests: list[DocManifest]) -> None:
    lines = [
        "# RAG 数据清洗与多版本对齐质检报告（QA Report）",
        "",
        f"- **总耗时**：{qa['elapsed_sec']} s",
        f"- **逻辑文档总数**：{qa['documents']['total_logical_docs']}（成功 {qa['documents']['parsed_ok']}，失败 {len(qa['documents']['failed'])}，隔离 {len(qa['documents']['quarantined'])}）",
        f"- **最终知识单元总数 (`knowledge_units.jsonl`)**：{qa['knowledge_units']['total_units']}（最新版可用 {qa['knowledge_units']['latest_units']}，历史留存 {qa['knowledge_units']['historical_only_units']}）",
        f"- **版本差异记录总数 (`version_diffs.jsonl`)**：{qa['version_diffs']['total_diff_records']}",
        f"- **全局缩略语词条 (`glossary.json`)**：{qa['auxiliary_assets']['glossary_terms']}",
        f"- **结构化变更历史 (`change_history.jsonl`)**：{qa['auxiliary_assets']['change_history_entries']}",
        f"- **去重提取图片数 (`assets/images/`)**：{qa['auxiliary_assets']['extracted_images_on_disk']}",
        f"- **乱码/私有区字符占比**：{qa['quality_metrics']['garbled_rate_pct']}%（{qa['quality_metrics']['garbled_chars']} / {qa['quality_metrics']['total_chars']}）",
        "",
        "## 1. 逻辑文档资产清单",
        "",
        "| Doc ID | 领域 | 类型 | 规范/课程 | 版本 | 发布日期 | 最新版 | 元素数 | 表格数 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :---: | ---: | ---: |",
    ]
    for m in manifests:
        st = qa["per_doc_stats"].get(m.doc_id, {})
        spec_or_course = m.spec_id or m.course or m.topic
        lines.append(
            f"| `{m.doc_id}` | {m.domain} | {m.doc_type} | {spec_or_course} | "
            f"{m.version or '-'} | {m.pub_date or '-'} | {'✅' if m.is_latest else '旧版'} | "
            f"{st.get('elements_count', 0)} | {st.get('tables_extracted', 0)} |"
        )

    lines += [
        "",
        "## 2. 3GPP 多版本对齐与去重统计",
        "",
        "| 规范 | 对齐版本 | 对齐单元总数 | 完全一致已合并 | 内容有修改(拆存+Diff) | 新版新增 | 旧版删除/移位 | 合并去重率 |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for spec_id, s in qa["version_diffs"]["alignment_summary"].items():
        tot = max(1, s["total_aligned_keys"])
        rate = round(s["unchanged_merged"] / tot * 100, 1)
        lines.append(
            f"| `{spec_id}` | {' → '.join(s['versions'])} | {s['total_aligned_keys']} | "
            f"{s['unchanged_merged']} | {s['modified_pairs']} | {s['added']} | {s['deprecated']} | **{rate}%** |"
        )

    lines += ["", "## 3. 质量闸门（不达标的文档会被隔离，不进入知识库）", "",
              "| 文档 | 条款号一致 | 层级正确 | 注释数 | 注释保留 | 注释已关联 | 表内标记数 | 漏连标记 | 原文缺注释 | 未识别符号 | 结论 |",
              "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |"]
    for did, g in qa["quality_gate"]["documents"].items():
        verdict = "通过" if not g["failed"] else "隔离：" + "、".join(g["failed"])
        lines.append(
            f"| `{did}` | {g['clause_id_match_pct']}% | {g['heading_path_valid_pct']}% | {g['notes']} | {g['note_text_kept_pct']}% | "
            f"{g['note_linked_pct']}% | {g['note_markers']} | {g['note_link_errors']} | {len(g['notes_missing_in_source'])} | {g['unmapped_symbols']} | {verdict} |"
        )

    missing = [(d, x) for d, g in qa["quality_gate"]["documents"].items() for x in g["notes_missing_in_source"]]
    if missing:
        lines += ["", "原文引用了但没有给出定义的注释（正文中保留为 `[NOTE n?]`，不与数值粘连）：", ""]
        lines += [f"- `{d}` {x}" for d, x in missing]

    if qa["triage_warnings"]:
        lines += ["", "## 4. 人工关注 / 后续多模态增强提示（Triage Warnings）", ""]
        for did, notes in qa["triage_warnings"].items():
            lines.append(f"- `{did}`: {'; '.join(notes)}")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def refresh_alignment_from_ir() -> dict[str, Any]:
    """Fast re-run of manifest pub_date extraction + multi-version alignment + QA using cached IR."""
    t0 = time.time()
    manifests, _ = build_manifests()
    doc_elements: dict[str, list[CleanElement]] = {}
    per_doc_stats: dict[str, Any] = {}

    for m in manifests:
        ir_path = DOCS_IR_DIR / f"{m.doc_id}.json"
        if not ir_path.exists():
            continue
        payload = json.loads(ir_path.read_text(encoding="utf-8"))
        old_m = payload["manifest"]
        m.parse_status = old_m.get("parse_status", "ok")
        m.triage_notes = old_m.get("triage_notes", [])
        payload["manifest"] = m.to_dict()
        ir_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        doc_elements[m.doc_id] = [CleanElement(**e) for e in payload["elements"]]
        per_doc_stats[m.doc_id] = {**payload.get("stats", {}), "elements_count": len(payload["elements"])}

    ch_path = CLEANED_DIR / "change_history.jsonl"
    all_ch = [
        ChangeHistoryEntry(**json.loads(l)) for l in ch_path.read_text(encoding="utf-8").splitlines() if l.strip()
    ] if ch_path.exists() else []
    glossary = json.loads((CLEANED_DIR / "glossary.json").read_text(encoding="utf-8"))
    qa_report = _align_and_report(manifests, doc_elements, all_ch, glossary, per_doc_stats, t0)
    print(f"Refreshed alignment & QA in {qa_report['elapsed_sec']}s; missing_pub_date={qa_report['documents']['missing_3gpp_pub_date']}")
    return qa_report


if __name__ == "__main__":
    import sys

    if "--realign-only" in sys.argv:
        refresh_alignment_from_ir()
    else:
        run_pipeline()
