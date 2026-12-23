"""Shared text normalization, hashing, 3GPP metadata parsing, and regex helpers."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path

# 3GPP filename pattern:
#   38101-1-j50_s06-06.docx  -> series=38, num=101, part=1, ver=j50, chunk=s06-06
#   38213-j50.docx           -> series=38, num=213, part=None, ver=j50, chunk=None
#   37911-i10.docx           -> series=37, num=911, part=None, ver=i10, chunk=None
#   38821-g20.docx           -> series=38, num=821, part=None, ver=g20, chunk=None
THREEGPP_FILE_RE = re.compile(
    r"^(?P<series>\d{2})(?P<num>\d{3})(?:-(?P<part>\d+))?-"
    r"(?P<v1>[0-9a-z])(?P<v2>[0-9a-z])(?P<v3>[0-9a-z])"
    r"(?:_(?P<chunk>.+))?$",
    re.IGNORECASE,
)

# 3GPP TR (Technical Report) numbering rule: xx.8xx and xx.9xx are TR; others are TS
PUB_DATE_RE = re.compile(r"\((\d{4}-\d{2})\)")
SPEC_HDR_RE = re.compile(r"3GPP\s+(TS|TR)\s+(\d{2}\.\d{3}(?:-\d+)?)\s+V(\d+\.\d+\.\d+)\s*\((\d{4}-\d{2})\)")

# Cross-references inside 3GPP text
XREF_SPEC_RE = re.compile(r"\b(?:3GPP\s+)?(?:TS|TR)\s+\d{2}\.\d{3}(?:-\d+)?\b")
XREF_CLAUSE_RE = re.compile(r"\b(?:[Cc]lause|[Ss]ubclause|[Aa]nnex)\s+(?:[A-Z]|\d+(?:\.\d+)*)\b")
XREF_TABLE_FIG_RE = re.compile(r"\b(?:Table|Figure)\s+[A-Z0-9]+(?:\.[A-Z0-9]+)*(?:-[A-Z0-9]+)?\b")

# Control / PUA / zero-width chars to strip
CTRL_PUA_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufeff\u200b-\u200f\u202a-\u202e\ue000-\uf8ff]")

# Experiment section_type classification keywords
EXP_SECTION_RULES = [
    ("grading", re.compile(r"评分|考核|成绩|提交|截止|报告要求|作业要求|考勤|注意事项|课程安排")),
    ("theory", re.compile(r"原理|背景|简介|概述|概念|结构|理论|基础|框架|时频|帧结构|定义")),
    ("procedure", re.compile(r"步骤|操作|配置|搭建|连线|测量|仿真|调试|实现|设计|实验内容|实验任务|实验题")),
    ("requirement", re.compile(r"目的|要求|目标|环境|器材|仪器|软件|准备")),
]


def _ver_char_to_int(c: str) -> int:
    c = c.lower()
    return int(c) if c.isdigit() else ord(c) - ord("a") + 10


def parse_3gpp_filename_info(filename: str) -> dict | None:
    """Parse 3GPP filename into structured spec metadata."""
    stem = Path(filename).stem
    m = THREEGPP_FILE_RE.match(stem)
    if not m:
        return None
    series = m.group("series")
    num = m.group("num")
    part = m.group("part")
    v1 = _ver_char_to_int(m.group("v1"))
    v2 = _ver_char_to_int(m.group("v2"))
    v3 = _ver_char_to_int(m.group("v3"))
    doc_type = "TR" if num.startswith(("8", "9")) else "TS"
    spec_num = f"{series}.{num}" + (f"-{part}" if part else "")
    spec_id = f"{doc_type} {spec_num}"
    version = f"{v1}.{v2}.{v3}"
    version_num = v1 * 10000 + v2 * 100 + v3
    chunk_part = (m.group("chunk") or "").strip()
    return {
        "doc_type": doc_type,
        "spec_num": spec_num,
        "spec_id": spec_id,
        "part": part or "",
        "release": f"Rel-{v1}",
        "version": version,
        "version_num": version_num,
        "chunk_part": chunk_part,
        "is_cover": chunk_part.lower() == "cover",
        "logical_key": f"{doc_type}_{spec_num}_v{version}",
    }


def part_sort_key(filename: str) -> tuple[int, str]:
    """Deterministic ordering for multi-part 3GPP docx files."""
    low = Path(filename).stem.lower()
    if low.endswith("_cover"):
        return (0, low)
    if "_sannex" in low:
        return (90, low)
    # Chapters are two-digit groups: s00-0504 < s0505-0505A02 < s0505A03 < s0505B < s06, i.e. text order.
    # Read as one number, "0505" would land after the annexes and be skipped with the change history.
    m = re.search(r"_s(\d.*)$", low)
    if m:
        return (10, m.group(1))
    return (50, low)


def clean_text(text: str) -> str:
    """Clean control chars, PUA garbage, smart spacing while preserving newlines."""
    if not text:
        return ""
    text = CTRL_PUA_RE.sub("", text)
    # Normalize non-breaking spaces and tabs
    text = text.replace("\xa0", " ").replace("\u3000", " ")
    # Collapse horizontal whitespace per line
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    # Collapse >2 consecutive blank lines
    out: list[str] = []
    blank_run = 0
    for ln in lines:
        if not ln:
            blank_run += 1
            if blank_run <= 1:
                out.append("")
        else:
            blank_run = 0
            out.append(ln)
    return "\n".join(out).strip()


def compute_norm_hash(text: str) -> str:
    """Canonical content hash insensitive to trivial whitespace/punctuation differences."""
    if not text:
        return hashlib.sha1(b"").hexdigest()[:16]
    norm = unicodedata.normalize("NFKC", text)
    norm = CTRL_PUA_RE.sub("", norm)
    # Strip markdown table separator dashes variations and whitespace
    norm = re.sub(r"\s+", " ", norm).strip().lower()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def extract_cross_refs(text: str) -> list[str]:
    """Extract sorted unique 3GPP cross-references (TS/TR, clause, Table, Figure)."""
    if not text:
        return []
    refs: set[str] = set()
    for rx in (XREF_SPEC_RE, XREF_CLAUSE_RE, XREF_TABLE_FIG_RE):
        for m in rx.findall(text):
            refs.add(re.sub(r"\s+", " ", m).strip())
    return sorted(refs)[:30]


def classify_experiment_section(heading_path: list[str], text: str) -> str:
    """Classify an experiment document section into semantic types."""
    probe = " ".join(heading_path) + " " + text[:120]
    for label, rx in EXP_SECTION_RULES:
        if rx.search(probe):
            return label
    return "body"


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def count_garbled_chars(text: str) -> int:
    """Count replacement characters / PUA characters for QA."""
    return sum(1 for ch in text if ch == "\ufffd" or ("\ue000" <= ch <= "\uf8ff"))
