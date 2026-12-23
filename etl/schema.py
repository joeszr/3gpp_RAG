"""Structured data models for the Telecom & Experiment RAG cleaning pipeline."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class DocManifest:
    doc_id: str
    domain: str                     # "3gpp" | "experiment"
    doc_type: str                   # "TS" | "TR" | "lab_requirement" | "lab_guide"
    source_files: list[str]         # relative paths under data/
    sha256: str
    lang: str = "en"                # "en" | "zh" | "zh-en"
    # 3GPP fields
    spec_id: str = ""               # e.g. "TS 38.101-1", "TR 38.803"
    spec_num: str = ""              # e.g. "38.101-1"
    release: str = ""               # e.g. "Rel-19"
    version: str = ""               # e.g. "19.5.0"
    version_num: int = 0            # sortable int, e.g. 190500
    pub_date: str = ""              # e.g. "2026-03"
    full_title: str = ""
    is_latest: bool = True
    # Experiment fields
    course: str = ""
    semester: str = ""
    topic: str = ""
    # Parsing / triage diagnostics
    parse_status: str = "pending"   # "ok" | "partial" | "failed"
    triage_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CleanElement:
    element_id: str
    doc_id: str
    domain: str
    doc_type: str
    clause_id: str                  # e.g. "6.2.2" or ""
    heading_path: list[str]         # e.g. ["6 Transmitter characteristics", "6.2.2 UE maximum output power"]
    level: int
    element_type: str               # "paragraph" | "table" | "formula" | "code" | "steps" | "image" | "note"
    section_type: str               # "body" | "annex" | "glossary" | "theory" | "procedure" | "requirement" | "grading"
    text: str
    norm_hash: str
    caption: str = ""
    table_data: dict[str, Any] | None = None  # {"headers", "header_rows", "rows", "row_notes", "unresolved_notes", "markdown"}
    formulas: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)   # see etl/notes.py for the structure
    cross_refs: list[str] = field(default_factory=list)
    source_file: str = ""
    page_range: list[int] = field(default_factory=list)
    order_idx: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ChangeHistoryEntry:
    spec_id: str
    doc_id: str
    version: str
    date: str = ""
    meeting: str = ""
    tdoc: str = ""
    cr: str = ""
    rev: str = ""
    cat: str = ""
    subject: str = ""
    new_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VersionedUnit:
    unit_id: str
    domain: str
    doc_type: str
    doc_id: str
    spec_id: str
    clause_id: str
    heading_path: list[str]
    element_type: str
    section_type: str
    text: str
    norm_hash: str
    caption: str = ""
    table_data: dict[str, Any] | None = None
    formulas: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    notes: list[dict[str, Any]] = field(default_factory=list)   # see etl/notes.py for the structure
    cross_refs: list[str] = field(default_factory=list)
    # Temporal & version-awareness fields
    versions: list[str] = field(default_factory=list)
    releases: list[str] = field(default_factory=list)
    pub_dates: list[str] = field(default_factory=list)
    valid_from: str = ""            # e.g. "19.5.0 (2026-03)"
    valid_to: str = ""              # e.g. "20.0.0 (2026-06)"
    is_latest: bool = True
    change_status: str = "unchanged"  # "unchanged" | "modified" | "superseded" | "added" | "deprecated" | "single_version"
    diff_group_id: str = ""
    supersedes: str = ""
    superseded_by: str = ""
    # Experiment metadata (empty for 3GPP)
    course: str = ""
    semester: str = ""
    topic: str = ""
    source_files: list[str] = field(default_factory=list)
    page_range: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VersionDiffRecord:
    diff_id: str
    diff_group_id: str
    spec_id: str
    clause_id: str
    heading_path: list[str]
    element_type: str
    caption: str
    from_version: str
    from_release: str
    from_date: str
    to_version: str
    to_release: str
    to_date: str
    change_type: str                # "modified" | "added" | "deprecated"
    diff_summary: str
    text_diff: str = ""
    table_row_diff: dict[str, Any] | None = None
    old_unit_id: str = ""
    new_unit_id: str = ""
    related_crs: list[dict[str, Any]] = field(default_factory=list)   # CRs whose subject matches this change
    cr_window_count: int = 0        # all CRs between from_version and to_version

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
