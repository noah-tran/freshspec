#!/usr/bin/env python3
"""
FreshSpec Engine — Local-first, zero-dependency Document-to-Document Drift & Stale-Doc Detector.

Strictly uses Python 3.9+ Standard Library only.
Subcommands:
  scan           Incrementally index workspace and output top candidate drift pairs.
  check <file>   Check drift impact for a specific file against the rest of the workspace.
  apply          Apply surgical SEARCH -> REPLACE patches to .md, .txt, or .docx files.
  cache-verdict  Cache an LLM adjudication verdict so unchanged pairs cost 0 tokens next run.
  stats          Display local SQLite index statistics.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# Constants & Configuration
# ---------------------------------------------------------------------------

SUPPORTED_EXTENSIONS = {".md", ".markdown", ".txt", ".docx", ".pdf"}

IGNORED_DIRS = {
    ".git",
    ".freshspec",
    ".svn",
    ".hg",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".tox",
    ".pytest_cache",
    ".mypy_cache",
    "dist",
    "build",
}

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
    "can", "could", "did", "do", "does", "done", "for", "from", "get", "got",
    "had", "has", "have", "he", "her", "here", "hers", "him", "his", "how",
    "if", "in", "into", "is", "it", "its", "just", "may", "me", "might",
    "more", "most", "must", "my", "no", "not", "now", "of", "off", "on",
    "only", "or", "other", "our", "out", "over", "own", "per", "re", "same",
    "she", "should", "so", "some", "such", "than", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "those", "through",
    "to", "too", "under", "until", "up", "us", "use", "used", "using", "very",
    "was", "we", "were", "what", "when", "where", "which", "while", "who",
    "will", "with", "would", "you", "your", "all", "any", "each", "also",
    "new", "old", "due", "via", "etc", "note", "notes", "item", "items",
    "section", "document", "doc", "file", "date", "status", "version",
}

CHANGE_TRIGGERS = [
    r"\bdeprecated\b",
    r"\bremoved\b",
    r"\bpostponed\b",
    r"\bdelayed\b",
    r"\breplaced\b",
    r"\bincreased\b",
    r"\braised\b",
    r"\bdecreased\b",
    r"\breduced\b",
    r"\bdropped\b",
    r"\bpro\s+only\b",
    r"\benterprise\s+only\b",
    r"\bno\s+longer\b",
    r"\brestricted\s+to\b",
    r"\bmoved\s+(?:from|to)\b",
    r"\bpushed\s+(?:back|to)\b",
    r"\bsunset(?:ting|ted)?\b",
    r"\bdiscontinued\b",
    r"\bchanged\s+(?:from|to)\b",
    r"\bupdated\s+(?:from|to)\b",
    r"\bdecided\s+to\b",
    r"\bsuperseded\b",
]
CHANGE_TRIGGER_RE = re.compile("|".join(CHANGE_TRIGGERS), re.IGNORECASE)

HIGH_AUTHORITY_TOKENS = {"final", "approved", "signed", "master", "canonical", "published"}
MED_AUTHORITY_TOKENS = {"prd", "spec", "specs", "sop", "pricing", "policy", "contract", "proposal", "template", "templates", "faq"}
LOW_AUTHORITY_TOKENS = {"notes", "note", "sync", "meeting", "minutes", "draft", "wip", "scratch", "standup"}

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------


@dataclass
class ParsedChunk:
    heading_path: str
    line_start: int
    line_end: int
    content: str
    chunk_hash: str = ""

    def __post_init__(self) -> None:
        if not self.chunk_hash:
            self.chunk_hash = sha256_text(f"{self.heading_path}\n{self.content.strip()}")


@dataclass
class ParsedDocument:
    file_path: str
    file_hash: str
    mtime: float
    authority_rank: int
    doc_date: str
    frontmatter: Dict[str, str] = field(default_factory=dict)
    chunks: List[ParsedChunk] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


@dataclass
class ExtractedFact:
    fact_type: str
    subject_key: str
    raw_value: str
    normalized_value: str


# ---------------------------------------------------------------------------
# Utility Helpers
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def tokenize_keywords(text: str) -> List[str]:
    tokens = re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{2,}", text.lower())
    return [t for t in tokens if t not in STOPWORDS]


def normalize_rel_path(path: Path, root: Path) -> str:
    try:
        rel = path.resolve().relative_to(root.resolve())
    except ValueError:
        rel = path
    return rel.as_posix()


def extract_date_from_string(text: str) -> Optional[str]:
    m = re.search(r"\b(20\d{2})[-_/](\d{2})[-_/](\d{2})\b", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def compute_authority_rank(rel_path: str, frontmatter: Dict[str, str]) -> int:
    status = frontmatter.get("status", "").strip().lower()
    if any(tok in status for tok in HIGH_AUTHORITY_TOKENS):
        return 1
    if any(tok in status for tok in LOW_AUTHORITY_TOKENS):
        return 3

    path_tokens = set(re.findall(r"[a-z0-9]+", rel_path.lower()))
    if path_tokens & HIGH_AUTHORITY_TOKENS:
        return 1
    if path_tokens & LOW_AUTHORITY_TOKENS:
        return 3
    if path_tokens & MED_AUTHORITY_TOKENS:
        return 2
    return 2


def compute_doc_date(rel_path: str, frontmatter: Dict[str, str], mtime: float) -> str:
    for key in ("updated", "last_updated", "effective_date", "date"):
        val = frontmatter.get(key, "").strip()
        if val:
            extracted = extract_date_from_string(val)
            if extracted:
                return extracted
            if re.match(r"^20\d{2}-\d{2}-\d{2}$", val):
                return val

    from_name = extract_date_from_string(rel_path)
    if from_name:
        return from_name

    return datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%d")


def truncate_excerpt(text: str, max_chars: int = 360) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


# ---------------------------------------------------------------------------
# Multi-Format Lightweight Parsers (Stdlib Only)
# ---------------------------------------------------------------------------


def parse_frontmatter(lines: List[str]) -> Tuple[Dict[str, str], int]:
    """Parse simple YAML frontmatter at top of file. Returns (dict, content_start_line_idx)."""
    if not lines or lines[0].strip() != "---":
        return {}, 0

    fm: Dict[str, str] = {}
    for idx in range(1, min(len(lines), 60)):
        line = lines[idx].strip()
        if line == "---":
            return fm, idx + 1
        if ":" in line and not line.startswith("#"):
            k, v = line.split(":", 1)
            k = k.strip().lower()
            v = v.strip().strip('"').strip("'")
            if k:
                fm[k] = v
    return {}, 0


def parse_markdown_or_text(path: Path, rel_path: str, raw_bytes: bytes, mtime: float) -> ParsedDocument:
    text = raw_bytes.decode("utf-8", errors="replace")
    lines = text.splitlines()
    frontmatter, start_idx = parse_frontmatter(lines)

    authority_rank = compute_authority_rank(rel_path, frontmatter)
    doc_date = compute_doc_date(rel_path, frontmatter, mtime)
    default_title = frontmatter.get("title") or path.stem

    chunks: List[ParsedChunk] = []
    heading_stack: List[Tuple[int, str]] = []
    current_lines: List[str] = []
    current_start = start_idx + 1  # 1-based line number
    current_heading = default_title

    heading_re = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")

    def flush_chunk(end_line: int) -> None:
        body = "\n".join(current_lines).strip()
        if body:
            chunks.append(
                ParsedChunk(
                    heading_path=current_heading,
                    line_start=current_start,
                    line_end=max(current_start, end_line),
                    content=body,
                )
            )

    for i in range(start_idx, len(lines)):
        line_no = i + 1
        line = lines[i]
        m = heading_re.match(line)
        if m:
            flush_chunk(line_no - 1)
            level = len(m.group(1))
            title = m.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            current_heading = " > ".join(h[1] for h in heading_stack)
            current_lines = [line]
            current_start = line_no
        else:
            if not current_lines and not line.strip():
                current_start = line_no + 1
                continue
            current_lines.append(line)

    flush_chunk(len(lines))

    # If plain text file had no headings and produced one giant chunk, split by blank-line paragraphs if large
    if len(chunks) == 1 and len(chunks[0].content) > 1200 and not heading_stack:
        chunks = _split_large_text_into_paragraphs(lines, start_idx, default_title)

    return ParsedDocument(
        file_path=rel_path,
        file_hash=sha256_bytes(raw_bytes),
        mtime=mtime,
        authority_rank=authority_rank,
        doc_date=doc_date,
        frontmatter=frontmatter,
        chunks=chunks,
    )


def _split_large_text_into_paragraphs(lines: List[str], start_idx: int, title: str) -> List[ParsedChunk]:
    chunks: List[ParsedChunk] = []
    buf: List[str] = []
    p_start = start_idx + 1
    p_idx = 0
    for i in range(start_idx, len(lines)):
        line_no = i + 1
        if not lines[i].strip():
            if buf:
                p_idx += 1
                chunks.append(
                    ParsedChunk(
                        heading_path=f"{title} > Section {p_idx}",
                        line_start=p_start,
                        line_end=line_no - 1,
                        content="\n".join(buf).strip(),
                    )
                )
                buf = []
            p_start = line_no + 1
        else:
            if not buf:
                p_start = line_no
            buf.append(lines[i])
    if buf:
        p_idx += 1
        chunks.append(
            ParsedChunk(
                heading_path=f"{title} > Section {p_idx}",
                line_start=p_start,
                line_end=len(lines),
                content="\n".join(buf).strip(),
            )
        )
    return chunks


def parse_docx(path: Path, rel_path: str, raw_bytes: bytes, mtime: float) -> ParsedDocument:
    warnings: List[str] = []
    frontmatter: Dict[str, str] = {}
    chunks: List[ParsedChunk] = []

    try:
        with zipfile.ZipFile(path, "r") as zf:
            if "docProps/core.xml" in zf.namelist():
                try:
                    core_root = ET.fromstring(zf.read("docProps/core.xml"))
                    for elem in core_root.iter():
                        tag = elem.tag.split("}")[-1].lower()
                        if tag in ("modified", "created") and elem.text:
                            d = extract_date_from_string(elem.text)
                            if d and "date" not in frontmatter:
                                frontmatter["date"] = d
                        elif tag == "title" and elem.text:
                            frontmatter["title"] = elem.text.strip()
                except ET.ParseError:
                    pass

            if "word/document.xml" not in zf.namelist():
                warnings.append(f"{rel_path}: missing word/document.xml")
                return ParsedDocument(
                    file_path=rel_path,
                    file_hash=sha256_bytes(raw_bytes),
                    mtime=mtime,
                    authority_rank=compute_authority_rank(rel_path, frontmatter),
                    doc_date=compute_doc_date(rel_path, frontmatter, mtime),
                    frontmatter=frontmatter,
                    chunks=[],
                    warnings=warnings,
                )

            xml_bytes = zf.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
    except (zipfile.BadZipFile, ET.ParseError, OSError) as exc:
        warnings.append(f"{rel_path}: failed to parse DOCX ({exc})")
        return ParsedDocument(
            file_path=rel_path,
            file_hash=sha256_bytes(raw_bytes),
            mtime=mtime,
            authority_rank=compute_authority_rank(rel_path, frontmatter),
            doc_date=compute_doc_date(rel_path, frontmatter, mtime),
            frontmatter=frontmatter,
            chunks=[],
            warnings=warnings,
        )

    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    default_title = frontmatter.get("title") or path.stem
    heading_stack: List[Tuple[int, str]] = []
    current_heading = default_title
    current_lines: List[str] = []
    current_start = 1
    para_idx = 0

    def flush_docx_chunk(end_para: int) -> None:
        body = "\n".join(current_lines).strip()
        if body:
            chunks.append(
                ParsedChunk(
                    heading_path=current_heading,
                    line_start=current_start,
                    line_end=max(current_start, end_para),
                    content=body,
                )
            )

    for p in root.iter(f"{{{ns['w']}}}p"):
        para_idx += 1
        # Collect text inside paragraph
        parts: List[str] = []
        for elem in p.iter():
            tag = elem.tag.split("}")[-1]
            if tag == "t" and elem.text:
                parts.append(elem.text)
            elif tag == "tab":
                parts.append("\t")
            elif tag == "br":
                parts.append("\n")
        p_text = "".join(parts).strip()
        if not p_text:
            continue

        # Detect heading style
        style_el = p.find("./w:pPr/w:pStyle", ns)
        style_val = style_el.attrib.get(f"{{{ns['w']}}}val", "") if style_el is not None else ""
        h_match = re.match(r"^(?:Heading|Title)(\d*)$", style_val, re.IGNORECASE)
        if h_match:
            flush_docx_chunk(para_idx - 1)
            level = int(h_match.group(1)) if h_match.group(1) else 1
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, p_text))
            current_heading = " > ".join(h[1] for h in heading_stack)
            current_lines = [p_text]
            current_start = para_idx
        else:
            if not current_lines:
                current_start = para_idx
            current_lines.append(p_text)

    flush_docx_chunk(para_idx)

    return ParsedDocument(
        file_path=rel_path,
        file_hash=sha256_bytes(raw_bytes),
        mtime=mtime,
        authority_rank=compute_authority_rank(rel_path, frontmatter),
        doc_date=compute_doc_date(rel_path, frontmatter, mtime),
        frontmatter=frontmatter,
        chunks=chunks,
        warnings=warnings,
    )


def _unescape_pdf_string(s: str) -> str:
    s = s.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
    s = s.replace(r"\n", "\n").replace(r"\r", "\r").replace(r"\t", "\t")
    return s


def _extract_text_from_pdf_stream(stream_text: str) -> List[str]:
    extracted: List[str] = []
    # Find BT ... ET text blocks
    for bt_block in re.findall(r"BT\b(.*?)\bET", stream_text, re.DOTALL):
        # Match TJ arrays: [(abc) -20 (def)] TJ
        for tj_array in re.findall(r"\[(.*?)\]\s*TJ", bt_block, re.DOTALL):
            parts = re.findall(r"\((?:\\.|[^\\()])*\)", tj_array)
            if parts:
                line = "".join(_unescape_pdf_string(p[1:-1]) for p in parts)
                if line.strip():
                    extracted.append(line.strip())
        # Match simple Tj / ' / " strings: (Hello World) Tj
        for simple_str in re.findall(r"\(((?:\\.|[^\\()])*)\)\s*(?:Tj|'|\"|\s*T\*)", bt_block):
            cleaned = _unescape_pdf_string(simple_str).strip()
            if cleaned:
                extracted.append(cleaned)
    return extracted


def parse_pdf(path: Path, rel_path: str, raw_bytes: bytes, mtime: float) -> ParsedDocument:
    warnings: List[str] = []
    frontmatter: Dict[str, str] = {}

    if b"/Encrypt" in raw_bytes:
        warnings.append(f"{rel_path}: PDF appears encrypted; text extraction skipped.")
        return ParsedDocument(
            file_path=rel_path,
            file_hash=sha256_bytes(raw_bytes),
            mtime=mtime,
            authority_rank=compute_authority_rank(rel_path, frontmatter),
            doc_date=compute_doc_date(rel_path, frontmatter, mtime),
            frontmatter=frontmatter,
            chunks=[],
            warnings=warnings,
        )

    extracted_lines: List[str] = []

    # Scan streams (both compressed FlateDecode and uncompressed)
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw_bytes, re.DOTALL):
        stream_data = match.group(1)
        decoded_bytes: Optional[bytes] = None
        try:
            decoded_bytes = zlib.decompress(stream_data)
        except zlib.error:
            try:
                decoded_bytes = zlib.decompress(stream_data, -zlib.MAX_WBITS)
            except zlib.error:
                decoded_bytes = stream_data

        text_cand = decoded_bytes.decode("latin-1", errors="ignore")
        if "BT" in text_cand and ("Tj" in text_cand or "TJ" in text_cand):
            extracted_lines.extend(_extract_text_from_pdf_stream(text_cand))

    # Deduplicate consecutive identical lines while preserving order
    clean_lines: List[str] = []
    for line in extracted_lines:
        printable = "".join(ch for ch in line if ch.isprintable() or ch in "\t ")
        printable = re.sub(r"\s+", " ", printable).strip()
        if printable and (not clean_lines or clean_lines[-1] != printable):
            clean_lines.append(printable)

    if not clean_lines:
        warnings.append(
            f"{rel_path}: no readable text streams found (PDF may be scanned/image-only or use unsupported font encoding)."
        )
        return ParsedDocument(
            file_path=rel_path,
            file_hash=sha256_bytes(raw_bytes),
            mtime=mtime,
            authority_rank=compute_authority_rank(rel_path, frontmatter),
            doc_date=compute_doc_date(rel_path, frontmatter, mtime),
            frontmatter=frontmatter,
            chunks=[],
            warnings=warnings,
        )

    # Group into chunks of ~12 lines each
    chunks: List[ParsedChunk] = []
    chunk_size = 12
    for idx in range(0, len(clean_lines), chunk_size):
        slice_lines = clean_lines[idx : idx + chunk_size]
        part_num = (idx // chunk_size) + 1
        chunks.append(
            ParsedChunk(
                heading_path=f"{path.stem} > Part {part_num}",
                line_start=idx + 1,
                line_end=idx + len(slice_lines),
                content="\n".join(slice_lines),
            )
        )

    return ParsedDocument(
        file_path=rel_path,
        file_hash=sha256_bytes(raw_bytes),
        mtime=mtime,
        authority_rank=compute_authority_rank(rel_path, frontmatter),
        doc_date=compute_doc_date(rel_path, frontmatter, mtime),
        frontmatter=frontmatter,
        chunks=chunks,
        warnings=warnings,
    )


def parse_document(path: Path, root: Path) -> ParsedDocument:
    rel_path = normalize_rel_path(path, root)
    raw_bytes = path.read_bytes()
    mtime = path.stat().st_mtime
    ext = path.suffix.lower()

    if ext in (".md", ".markdown", ".txt"):
        return parse_markdown_or_text(path, rel_path, raw_bytes, mtime)
    if ext == ".docx":
        return parse_docx(path, rel_path, raw_bytes, mtime)
    if ext == ".pdf":
        return parse_pdf(path, rel_path, raw_bytes, mtime)

    return ParsedDocument(
        file_path=rel_path,
        file_hash=sha256_bytes(raw_bytes),
        mtime=mtime,
        authority_rank=2,
        doc_date=compute_doc_date(rel_path, {}, mtime),
        warnings=[f"{rel_path}: unsupported extension {ext}"],
    )


# ---------------------------------------------------------------------------
# Deterministic Fact Extraction
# ---------------------------------------------------------------------------


def _build_subject_key(heading_path: str, line_text: str, raw_value: str) -> str:
    context = line_text.replace(raw_value, " ")
    line_kws = tokenize_keywords(context)
    heading_kws = tokenize_keywords(heading_path)
    # Prioritize keywords from the same line, supplemented by heading
    seen: Set[str] = set()
    ordered: List[str] = []
    for kw in line_kws + heading_kws:
        if kw not in seen:
            seen.add(kw)
            ordered.append(kw)
        if len(ordered) >= 6:
            break
    return " ".join(sorted(ordered)) if ordered else "general"


def _normalize_number(num_str: str, suffix: str = "") -> str:
    val = float(num_str.replace(",", ""))
    suf = suffix.lower()
    if suf == "k":
        val *= 1_000
    elif suf == "m":
        val *= 1_000_000
    if val == int(val):
        return str(int(val))
    return f"{val:.2f}".rstrip("0").rstrip(".")


def extract_facts_from_chunk(heading_path: str, content: str) -> List[ExtractedFact]:
    facts: List[ExtractedFact] = []
    seen_keys: Set[Tuple[str, str, str]] = set()

    def add_fact(fact_type: str, subject_key: str, raw_val: str, norm_val: str) -> None:
        key = (fact_type, subject_key, norm_val)
        if key not in seen_keys:
            seen_keys.add(key)
            facts.append(ExtractedFact(fact_type, subject_key, raw_val, norm_val))

    for line in content.splitlines():
        if not line.strip():
            continue

        # 1. CURRENCY: $500, $1,250.50, $10k, USD 850, €400, £250
        for m in re.finditer(
            r"(?:(?P<sym>[$€£])\s*(?P<num1>\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)(?P<suf1>[kKmM])?\b"
            r"|(?P<code>USD|EUR|GBP)\s*(?P<num2>\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)(?P<suf2>[kKmM])?\b)",
            line,
        ):
            raw = m.group(0).strip()
            if m.group("sym"):
                cur = {"$": "USD", "€": "EUR", "£": "GBP"}[m.group("sym")]
                norm_num = _normalize_number(m.group("num1"), m.group("suf1") or "")
            else:
                cur = m.group("code").upper()
                norm_num = _normalize_number(m.group("num2"), m.group("suf2") or "")
            subj = _build_subject_key(heading_path, line, raw)
            add_fact("CURRENCY", subj, raw, f"{cur}:{norm_num}")

        # 2. DATE: Quarters (Q1 2027, 2027-Q2), ISO dates (2027-03-15), Month Year (March 2027)
        for m in re.finditer(r"\bQ([1-4])\s*(20\d{2})\b|\b(20\d{2})[- ]?Q([1-4])\b", line, re.IGNORECASE):
            raw = m.group(0).strip()
            q = m.group(1) or m.group(4)
            y = m.group(2) or m.group(3)
            subj = _build_subject_key(heading_path, line, raw)
            add_fact("DATE", subj, raw, f"QUARTER:{y}-Q{q}")

        for m in re.finditer(r"\b(20\d{2})-(\d{2})-(\d{2})\b", line):
            raw = m.group(0)
            subj = _build_subject_key(heading_path, line, raw)
            add_fact("DATE", subj, raw, f"ISO:{raw}")

        month_pattern = "|".join(MONTH_MAP.keys())
        for m in re.finditer(rf"\b({month_pattern})\.?\s+(20\d{{2}})\b", line, re.IGNORECASE):
            raw = m.group(0)
            mon = MONTH_MAP[m.group(1).lower()]
            yr = m.group(2)
            subj = _build_subject_key(heading_path, line, raw)
            add_fact("DATE", subj, raw, f"MONTH:{yr}-{mon:02d}")

        # 3. PERCENT: 99.9%, 15 percent
        for m in re.finditer(r"\b(\d+(?:\.\d+)?)\s*(%|percent)\b", line, re.IGNORECASE):
            raw = m.group(0).strip()
            norm_num = _normalize_number(m.group(1))
            subj = _build_subject_key(heading_path, line, raw)
            add_fact("PERCENT", subj, raw, f"PCT:{norm_num}")

        # 4. SLA_METRIC: 30 days, 14 days, 24 hours, 48 hrs, 500ms, 10,000 rows, 50MB
        for m in re.finditer(
            r"\b(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
            r"(days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|ms|weeks?|months?|rows|records|users|seats|mb|gb)\b",
            line,
            re.IGNORECASE,
        ):
            raw = m.group(0).strip()
            norm_num = _normalize_number(m.group(1))
            unit_raw = m.group(2).lower()
            unit_norm = _normalize_unit(unit_raw)
            subj = _build_subject_key(heading_path, line, raw)
            add_fact("SLA_METRIC", subj, raw, f"{unit_norm}:{norm_num}")

        # 5. SCOPE_CHANGE: tier/plan restrictions & explicit scope keywords
        for m in re.finditer(
            r"\b((?:free|starter|basic|standard|pro|business|enterprise)\s+(?:tier|plan|only|users?)"
            r"|all\s+(?:tiers|plans|users)|deprecated|discontinued|removed|postponed|delayed)\b",
            line,
            re.IGNORECASE,
        ):
            raw = m.group(0).strip()
            norm_scope = re.sub(r"\s+", "_", raw.lower())
            subj = _build_subject_key(heading_path, line, raw)
            add_fact("SCOPE_CHANGE", subj, raw, f"SCOPE:{norm_scope}")

    return facts


def _normalize_unit(unit_raw: str) -> str:
    if unit_raw.startswith("day"):
        return "DAYS"
    if unit_raw.startswith(("hour", "hr")):
        return "HOURS"
    if unit_raw.startswith("min"):
        return "MINUTES"
    if unit_raw.startswith("sec"):
        return "SECONDS"
    if unit_raw == "ms":
        return "MS"
    if unit_raw.startswith("week"):
        return "WEEKS"
    if unit_raw.startswith("month"):
        return "MONTHS"
    if unit_raw in ("rows", "records"):
        return "ROWS"
    if unit_raw in ("users", "seats"):
        return "SEATS"
    return unit_raw.upper()


# ---------------------------------------------------------------------------
# SQLite + FTS5 Local State
# ---------------------------------------------------------------------------


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS documents (
    doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT UNIQUE NOT NULL,
    file_hash TEXT NOT NULL,
    mtime REAL NOT NULL,
    authority_rank INTEGER NOT NULL,
    doc_date TEXT NOT NULL,
    frontmatter_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id INTEGER NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    heading_path TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    content TEXT NOT NULL,
    chunk_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS extracted_facts (
    fact_id INTEGER PRIMARY KEY AUTOINCREMENT,
    chunk_id INTEGER NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE,
    fact_type TEXT NOT NULL,
    subject_key TEXT NOT NULL,
    raw_value TEXT NOT NULL,
    normalized_value TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_id UNINDEXED,
    heading_path,
    content,
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS verified_pairs (
    source_chunk_hash TEXT NOT NULL,
    target_chunk_hash TEXT NOT NULL,
    verdict TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    verified_at TEXT NOT NULL,
    PRIMARY KEY (source_chunk_hash, target_chunk_hash)
);

CREATE INDEX IF NOT EXISTS idx_chunks_doc_id ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS idx_facts_chunk_id ON extracted_facts(chunk_id);
CREATE INDEX IF NOT EXISTS idx_facts_type ON extracted_facts(fact_type);
"""


class FreshSpecDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        self.conn.close()

    def get_indexed_hashes(self) -> Dict[str, Tuple[int, str]]:
        rows = self.conn.execute("SELECT doc_id, file_path, file_hash FROM documents").fetchall()
        return {r["file_path"]: (r["doc_id"], r["file_hash"]) for r in rows}

    def delete_document(self, doc_id: int) -> None:
        chunk_ids = [
            r["chunk_id"]
            for r in self.conn.execute("SELECT chunk_id FROM chunks WHERE doc_id = ?", (doc_id,)).fetchall()
        ]
        for cid in chunk_ids:
            self.conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))
        self.conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))

    def upsert_document(self, doc: ParsedDocument) -> None:
        existing = self.conn.execute(
            "SELECT doc_id FROM documents WHERE file_path = ?", (doc.file_path,)
        ).fetchone()
        if existing:
            self.delete_document(existing["doc_id"])

        cur = self.conn.execute(
            """
            INSERT INTO documents (file_path, file_hash, mtime, authority_rank, doc_date, frontmatter_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                doc.file_path,
                doc.file_hash,
                doc.mtime,
                doc.authority_rank,
                doc.doc_date,
                json.dumps(doc.frontmatter, ensure_ascii=False),
            ),
        )
        doc_id = cur.lastrowid

        for chunk in doc.chunks:
            c_cur = self.conn.execute(
                """
                INSERT INTO chunks (doc_id, heading_path, line_start, line_end, content, chunk_hash)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    chunk.heading_path,
                    chunk.line_start,
                    chunk.line_end,
                    chunk.content,
                    chunk.chunk_hash,
                ),
            )
            chunk_id = c_cur.lastrowid

            self.conn.execute(
                "INSERT INTO chunks_fts (chunk_id, heading_path, content) VALUES (?, ?, ?)",
                (chunk_id, chunk.heading_path, chunk.content),
            )

            facts = extract_facts_from_chunk(chunk.heading_path, chunk.content)
            for f in facts:
                self.conn.execute(
                    """
                    INSERT INTO extracted_facts (chunk_id, fact_type, subject_key, raw_value, normalized_value)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (chunk_id, f.fact_type, f.subject_key, f.raw_value, f.normalized_value),
                )

    def commit(self) -> None:
        self.conn.commit()

    def cache_verdict(self, source_hash: str, target_hash: str, verdict: str, reason: str = "") -> None:
        now = datetime.datetime.now(tz=datetime.timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT OR REPLACE INTO verified_pairs (source_chunk_hash, target_chunk_hash, verdict, reason, verified_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (source_hash, target_hash, verdict.upper(), reason, now),
        )
        self.conn.commit()

    def get_verified_set(self) -> Set[Tuple[str, str]]:
        rows = self.conn.execute(
            "SELECT source_chunk_hash, target_chunk_hash FROM verified_pairs"
        ).fetchall()
        verified: Set[Tuple[str, str]] = set()
        for r in rows:
            verified.add((r["source_chunk_hash"], r["target_chunk_hash"]))
            verified.add((r["target_chunk_hash"], r["source_chunk_hash"]))
        return verified

    def get_stats(self) -> Dict[str, Any]:
        docs = self.conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        chunks = self.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        facts = self.conn.execute("SELECT COUNT(*) FROM extracted_facts").fetchone()[0]
        verified = self.conn.execute("SELECT COUNT(*) FROM verified_pairs").fetchone()[0]
        db_size = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "db_path": str(self.db_path),
            "documents": docs,
            "chunks": chunks,
            "extracted_facts": facts,
            "verified_pairs": verified,
            "db_size_bytes": db_size,
        }


# ---------------------------------------------------------------------------
# Workspace Discovery & Incremental Indexing
# ---------------------------------------------------------------------------


def discover_files(root: Path) -> List[Path]:
    found: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS and not d.startswith("."))
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            p = Path(dirpath) / fname
            if p.suffix.lower() in SUPPORTED_EXTENSIONS:
                found.append(p)
    return found


def index_workspace(root: Path, db: FreshSpecDB) -> Dict[str, Any]:
    files = discover_files(root)
    indexed = db.get_indexed_hashes()
    seen_paths: Set[str] = set()

    added_or_updated = 0
    unchanged = 0
    removed = 0
    warnings: List[str] = []

    for path in files:
        rel_path = normalize_rel_path(path, root)
        seen_paths.add(rel_path)
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            warnings.append(f"{rel_path}: unreadable ({exc})")
            continue

        file_hash = sha256_bytes(raw_bytes)
        if rel_path in indexed and indexed[rel_path][1] == file_hash:
            unchanged += 1
            continue

        doc = parse_document(path, root)
        warnings.extend(doc.warnings)
        db.upsert_document(doc)
        added_or_updated += 1

    # Prune deleted files
    for rel_path, (doc_id, _) in indexed.items():
        if rel_path not in seen_paths:
            db.delete_document(doc_id)
            removed += 1

    db.commit()
    return {
        "total_files": len(files),
        "indexed_or_updated": added_or_updated,
        "unchanged_skipped": unchanged,
        "removed": removed,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Authority & Recency Resolution
# ---------------------------------------------------------------------------


def resolve_source_and_target(
    chunk_a: Dict[str, Any], chunk_b: Dict[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Determine which chunk is the 'Newer Source of Truth' vs 'Older Target'.
    Rules:
      1. If one chunk has explicit change/decision trigger language AND a strictly newer doc_date,
         it overrides the older doc as Source (e.g., a newer meeting note delaying a PRD).
      2. Otherwise, lower authority_rank wins (1=Approved/Final > 2=PRD/Spec > 3=Notes/Draft).
      3. Tie-breaker: newer doc_date, then newer mtime, then file_path.
    """
    a_has_trigger = bool(CHANGE_TRIGGER_RE.search(chunk_a["content"]))
    b_has_trigger = bool(CHANGE_TRIGGER_RE.search(chunk_b["content"]))

    if a_has_trigger and not b_has_trigger and chunk_a["doc_date"] > chunk_b["doc_date"]:
        return chunk_a, chunk_b
    if b_has_trigger and not a_has_trigger and chunk_b["doc_date"] > chunk_a["doc_date"]:
        return chunk_b, chunk_a

    if chunk_a["authority_rank"] != chunk_b["authority_rank"]:
        return (chunk_a, chunk_b) if chunk_a["authority_rank"] < chunk_b["authority_rank"] else (chunk_b, chunk_a)

    if chunk_a["doc_date"] != chunk_b["doc_date"]:
        return (chunk_a, chunk_b) if chunk_a["doc_date"] > chunk_b["doc_date"] else (chunk_b, chunk_a)

    if chunk_a["mtime"] != chunk_b["mtime"]:
        return (chunk_a, chunk_b) if chunk_a["mtime"] > chunk_b["mtime"] else (chunk_b, chunk_a)

    return (chunk_a, chunk_b) if chunk_a["file_path"] <= chunk_b["file_path"] else (chunk_b, chunk_a)


# ---------------------------------------------------------------------------
# Candidate Pair Retrieval Funnel (Zero-Token Filtering)
# ---------------------------------------------------------------------------


def _fact_unit_prefix(norm_value: str) -> str:
    return norm_value.split(":", 1)[0] if ":" in norm_value else ""


def _keyword_overlap(kws_a: Set[str], kws_b: Set[str]) -> Tuple[int, float, Set[str]]:
    shared = kws_a & kws_b
    if not shared:
        return 0, 0.0, shared
    denom = min(len(kws_a), len(kws_b)) or 1
    return len(shared), len(shared) / denom, shared


def retrieve_candidate_pairs(
    db: FreshSpecDB,
    target_file: Optional[str] = None,
    max_pairs: int = 10,
    include_cached: bool = False,
) -> List[Dict[str, Any]]:
    # Load all chunks with doc metadata
    chunk_rows = db.conn.execute(
        """
        SELECT c.chunk_id, c.doc_id, c.heading_path, c.line_start, c.line_end, c.content, c.chunk_hash,
               d.file_path, d.authority_rank, d.doc_date, d.mtime
        FROM chunks c
        JOIN documents d ON c.doc_id = d.doc_id
        """
    ).fetchall()

    chunks_by_id: Dict[int, Dict[str, Any]] = {}
    chunk_keywords: Dict[int, Set[str]] = {}
    for r in chunk_rows:
        d = dict(r)
        chunks_by_id[d["chunk_id"]] = d
        chunk_keywords[d["chunk_id"]] = set(
            tokenize_keywords(f"{d['heading_path']} {d['content']}")
        )

    if len(chunks_by_id) < 2:
        return []

    verified = set() if include_cached else db.get_verified_set()

    # Map canonical (source_chunk_id, target_chunk_id) -> candidate info
    candidates: Dict[Tuple[int, int], Dict[str, Any]] = {}

    def record_candidate(
        c1: Dict[str, Any], c2: Dict[str, Any], score: float, reason: str
    ) -> None:
        if c1["doc_id"] == c2["doc_id"]:
            return
        if target_file and c1["file_path"] != target_file and c2["file_path"] != target_file:
            return

        src, tgt = resolve_source_and_target(c1, c2)
        if (src["chunk_hash"], tgt["chunk_hash"]) in verified:
            return

        key = (src["chunk_id"], tgt["chunk_id"])
        if key not in candidates:
            candidates[key] = {
                "source": src,
                "target": tgt,
                "score": score,
                "reasons": [reason],
            }
        else:
            candidates[key]["score"] += score
            if reason not in candidates[key]["reasons"]:
                candidates[key]["reasons"].append(reason)

    # -----------------------------------------------------------------------
    # Pass 1: Hard-Fact Collision (CURRENCY, DATE, PERCENT, SLA_METRIC)
    # -----------------------------------------------------------------------
    fact_rows = db.conn.execute(
        """
        SELECT f.fact_id, f.chunk_id, f.fact_type, f.subject_key, f.raw_value, f.normalized_value
        FROM extracted_facts f
        WHERE f.fact_type IN ('CURRENCY', 'DATE', 'PERCENT', 'SLA_METRIC')
        """
    ).fetchall()

    facts_by_type: Dict[str, List[Dict[str, Any]]] = {}
    for r in fact_rows:
        facts_by_type.setdefault(r["fact_type"], []).append(dict(r))

    for fact_type, flist in facts_by_type.items():
        n = len(flist)
        for i in range(n):
            fa = flist[i]
            ca = chunks_by_id.get(fa["chunk_id"])
            if not ca:
                continue
            prefix_a = _fact_unit_prefix(fa["normalized_value"])
            subj_a = set(fa["subject_key"].split())
            for j in range(i + 1, n):
                fb = flist[j]
                if fa["normalized_value"] == fb["normalized_value"]:
                    continue
                cb = chunks_by_id.get(fb["chunk_id"])
                if not cb or ca["doc_id"] == cb["doc_id"]:
                    continue

                # Ensure compatible unit/currency/date-granularity prefix
                prefix_b = _fact_unit_prefix(fb["normalized_value"])
                if prefix_a != prefix_b:
                    continue

                # Require direct subject overlap on the fact's own line/heading
                subj_b = set(fb["subject_key"].split())
                subj_shared = subj_a & subj_b
                if len(subj_shared) < 1:
                    continue

                # For CURRENCY, require at least 2 shared subject words if available,
                # or a strong domain noun match, to avoid colliding different line-items
                if fact_type == "CURRENCY" and len(subj_shared) == 1 and len(subj_a) >= 2 and len(subj_b) >= 2:
                    continue

                kw_count, _, kw_shared = _keyword_overlap(
                    chunk_keywords[ca["chunk_id"]], chunk_keywords[cb["chunk_id"]]
                )
                base = 6.0 if fact_type in ("CURRENCY", "DATE", "PERCENT") else 4.5
                overlap_bonus = min(4.0, len(subj_shared) * 1.5 + kw_count * 0.4)
                reason = (
                    f"Fact collision ({fact_type}): '{fa['raw_value']}' vs '{fb['raw_value']}' "
                    f"on shared topic [{', '.join(sorted(subj_shared or kw_shared)[:4])}]"
                )
                record_candidate(ca, cb, base + overlap_bonus, reason)

    # -----------------------------------------------------------------------
    # Pass 2: Change-Trigger FTS5 Retrieval
    # -----------------------------------------------------------------------
    for cid, chunk in chunks_by_id.items():
        trigger_matches = CHANGE_TRIGGER_RE.findall(chunk["content"])
        if not trigger_matches:
            continue

        # Extract distinctive keywords from triggering lines + heading
        trigger_lines = [
            ln for ln in chunk["content"].splitlines() if CHANGE_TRIGGER_RE.search(ln)
        ]
        query_source = f"{chunk['heading_path']} {' '.join(trigger_lines)}"
        kws = tokenize_keywords(query_source)
        # Deduplicate preserving order, drop trigger words themselves from FTS query
        trigger_words_lower = {w.lower() for m in trigger_matches for w in m.split()}
        query_terms: List[str] = []
        seen_q: Set[str] = set()
        for kw in kws:
            if kw not in seen_q and kw not in trigger_words_lower and len(kw) >= 3:
                seen_q.add(kw)
                query_terms.append(kw)
            if len(query_terms) >= 8:
                break

        if not query_terms:
            continue

        # Sanitize FTS5 OR query
        fts_query = " OR ".join(f'"{t}"' for t in query_terms)
        try:
            fts_rows = db.conn.execute(
                """
                SELECT chunk_id, bm25(chunks_fts) AS rank
                FROM chunks_fts
                WHERE chunks_fts MATCH ?
                ORDER BY rank ASC
                LIMIT 10
                """,
                (fts_query,),
            ).fetchall()
        except sqlite3.OperationalError:
            continue

        matched_other_files = 0
        for fr in fts_rows:
            other_cid = fr["chunk_id"]
            other = chunks_by_id.get(other_cid)
            if not other or other["doc_id"] == chunk["doc_id"]:
                continue

            kw_count, _, kw_shared = _keyword_overlap(
                chunk_keywords[cid], chunk_keywords[other_cid]
            )
            if kw_count < 2:
                continue

            matched_other_files += 1
            triggers_label = ", ".join(sorted({t.strip().lower() for t in trigger_matches})[:3])
            score = 5.0 + min(3.0, kw_count * 0.5)
            reason = (
                f"Change trigger ({triggers_label}) matched via FTS5 "
                f"on [{', '.join(sorted(kw_shared)[:4])}]"
            )
            record_candidate(chunk, other, score, reason)
            if matched_other_files >= 3:
                break

    # Sort and cap top N
    ranked = sorted(candidates.values(), key=lambda x: (-x["score"], x["source"]["file_path"], x["target"]["file_path"]))
    ranked = ranked[:max_pairs]

    output: List[Dict[str, Any]] = []
    for idx, item in enumerate(ranked, start=1):
        src = item["source"]
        tgt = item["target"]
        fact_reasons = [r for r in item["reasons"] if r.startswith("Fact collision")]
        trigger_reasons = [r for r in item["reasons"] if not r.startswith("Fact collision")]
        combined_reasons = fact_reasons[:2] + trigger_reasons[:1]
        output.append(
            {
                "pair_id": f"PAIR-{idx:02d}",
                "score": round(item["score"], 2),
                "trigger_reason": " | ".join(combined_reasons),
                "source": {
                    "file": src["file_path"],
                    "line_start": src["line_start"],
                    "line_end": src["line_end"],
                    "heading": src["heading_path"],
                    "authority_rank": src["authority_rank"],
                    "doc_date": src["doc_date"],
                    "chunk_hash": src["chunk_hash"],
                    "text": truncate_excerpt(src["content"]),
                },
                "target": {
                    "file": tgt["file_path"],
                    "line_start": tgt["line_start"],
                    "line_end": tgt["line_end"],
                    "heading": tgt["heading_path"],
                    "authority_rank": tgt["authority_rank"],
                    "doc_date": tgt["doc_date"],
                    "chunk_hash": tgt["chunk_hash"],
                    "text": truncate_excerpt(tgt["content"]),
                },
            }
        )
    return output


# ---------------------------------------------------------------------------
# Surgical Patching (apply)
# ---------------------------------------------------------------------------


def apply_patch_to_text_file(
    file_path: Path, search_block: str, replace_block: str, dry_run: bool = False
) -> Dict[str, Any]:
    if not file_path.exists():
        return {"file_path": str(file_path), "status": "error", "message": "File not found"}

    raw = file_path.read_text(encoding="utf-8")
    # Normalize CRLF matching gracefully while preserving file's original newline style
    uses_crlf = "\r\n" in raw
    norm_raw = raw.replace("\r\n", "\n")
    norm_search = search_block.replace("\r\n", "\n")
    norm_replace = replace_block.replace("\r\n", "\n")

    count = norm_raw.count(norm_search)
    if count == 0:
        return {
            "file_path": str(file_path),
            "status": "error",
            "message": "Exact search_block not found in file",
        }
    if count > 1:
        return {
            "file_path": str(file_path),
            "status": "error",
            "message": f"Ambiguous search_block: matched {count} times. Provide more surrounding context.",
        }

    updated = norm_raw.replace(norm_search, norm_replace, 1)
    if uses_crlf:
        updated = updated.replace("\n", "\r\n")

    if not dry_run:
        file_path.write_text(updated, encoding="utf-8")

    return {
        "file_path": str(file_path),
        "status": "dry_run_ok" if dry_run else "applied",
        "message": "Exact match replaced",
    }


def apply_patch_to_docx_file(
    file_path: Path, search_block: str, replace_block: str, dry_run: bool = False
) -> Dict[str, Any]:
    if not file_path.exists():
        return {"file_path": str(file_path), "status": "error", "message": "File not found"}

    ns_uri = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    ET.register_namespace("w", ns_uri)

    try:
        with zipfile.ZipFile(file_path, "r") as zin:
            if "word/document.xml" not in zin.namelist():
                return {"file_path": str(file_path), "status": "error", "message": "Missing word/document.xml"}
            all_items = {info.filename: (info, zin.read(info.filename)) for info in zin.infolist()}
    except (zipfile.BadZipFile, OSError) as exc:
        return {"file_path": str(file_path), "status": "error", "message": f"Invalid DOCX: {exc}"}

    root = ET.fromstring(all_items["word/document.xml"][1])
    matches_found = 0

    for p in root.iter(f"{{{ns_uri}}}p"):
        t_nodes = list(p.iter(f"{{{ns_uri}}}t"))
        if not t_nodes:
            continue
        full_text = "".join(t.text or "" for t in t_nodes)
        if search_block in full_text:
            matches_found += full_text.count(search_block)
            if matches_found > 1:
                return {
                    "file_path": str(file_path),
                    "status": "error",
                    "message": "Ambiguous search_block matched multiple times in DOCX",
                }
            # Try direct single-run replacement first to preserve run-level styling
            replaced_single = False
            for t in t_nodes:
                if t.text and search_block in t.text:
                    t.text = t.text.replace(search_block, replace_block, 1)
                    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                    replaced_single = True
                    break
            if not replaced_single:
                # Cross-run replacement within the paragraph
                new_text = full_text.replace(search_block, replace_block, 1)
                t_nodes[0].text = new_text
                t_nodes[0].set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                for t in t_nodes[1:]:
                    t.text = ""

    if matches_found == 0:
        return {
            "file_path": str(file_path),
            "status": "error",
            "message": "Exact search_block not found in DOCX",
        }

    if not dry_run:
        new_xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        tmp_path = file_path.with_suffix(".docx.tmp")
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for fname, (info, data) in all_items.items():
                if fname == "word/document.xml":
                    zout.writestr(info, new_xml)
                else:
                    zout.writestr(info, data)
        os.replace(tmp_path, file_path)

    return {
        "file_path": str(file_path),
        "status": "dry_run_ok" if dry_run else "applied",
        "message": "Exact match replaced in DOCX",
    }


def apply_patches(root: Path, patches: List[Dict[str, Any]], dry_run: bool = False) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for patch in patches:
        fp_raw = patch.get("file_path") or patch.get("file")
        search_block = patch.get("search_block")
        replace_block = patch.get("replace_block")

        if not fp_raw or search_block is None or replace_block is None:
            results.append(
                {
                    "file_path": str(fp_raw),
                    "status": "error",
                    "message": "Patch must include file_path, search_block, and replace_block",
                }
            )
            continue

        fp = Path(fp_raw)
        if not fp.is_absolute():
            fp = root / fp

        if fp.suffix.lower() == ".docx":
            results.append(apply_patch_to_docx_file(fp, search_block, replace_block, dry_run=dry_run))
        else:
            results.append(apply_patch_to_text_file(fp, search_block, replace_block, dry_run=dry_run))
    return results


# ---------------------------------------------------------------------------
# Output Formatting & CLI
# ---------------------------------------------------------------------------


def format_pairs_text(pairs: List[Dict[str, Any]], index_summary: Dict[str, Any]) -> str:
    lines = [
        f"FreshSpec Scan — {index_summary['total_files']} files "
        f"({index_summary['indexed_or_updated']} updated, {index_summary['unchanged_skipped']} cached)",
        f"Candidate Drift Pairs: {len(pairs)}",
        "",
    ]
    if not pairs:
        lines.append("No unverified drift candidates found. Workspace is aligned.")
    for p in pairs:
        src = p["source"]
        tgt = p["target"]
        lines.append(f"[{p['pair_id']}] (score={p['score']}) {p['trigger_reason']}")
        lines.append(
            f"  SOURCE (rank {src['authority_rank']}, {src['doc_date']}): "
            f"{src['file']}:{src['line_start']}-{src['line_end']} ({src['heading']})"
        )
        lines.append(
            f"  TARGET (rank {tgt['authority_rank']}, {tgt['doc_date']}): "
            f"{tgt['file']}:{tgt['line_start']}-{tgt['line_end']} ({tgt['heading']})"
        )
        lines.append("")
    if index_summary.get("warnings"):
        lines.append("Warnings:")
        for w in index_summary["warnings"]:
            lines.append(f"  - {w}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freshspec_engine.py",
        description="FreshSpec — Zero-dependency Document-to-Document Drift & Stale-Doc Detector",
    )
    parser.add_argument("--root", default=".", help="Workspace root directory (default: current dir)")
    parser.add_argument("--db", default=None, help="Path to SQLite index (default: <root>/.freshspec/index.db)")

    sub = parser.add_subparsers(dest="command", required=True)

    # scan
    p_scan = sub.add_parser("scan", help="Scan workspace and retrieve candidate drift pairs")
    p_scan.add_argument("--format", choices=("json", "text"), default="json", help="Output format")
    p_scan.add_argument("--max-pairs", type=int, default=10, help="Maximum candidate pairs to return (default: 10)")
    p_scan.add_argument("--include-cached", action="store_true", help="Include pairs already in verified_pairs")

    # check
    p_check = sub.add_parser("check", help="Check drift impact for a single changed file")
    p_check.add_argument("file", help="Path to the file to check")
    p_check.add_argument("--format", choices=("json", "text"), default="json", help="Output format")
    p_check.add_argument("--max-pairs", type=int, default=10, help="Maximum candidate pairs to return")
    p_check.add_argument("--include-cached", action="store_true", help="Include pairs already in verified_pairs")

    # apply
    p_apply = sub.add_parser("apply", help="Apply surgical SEARCH -> REPLACE patches from JSON file or stdin")
    p_apply.add_argument("--patch", default=None, help="Path to JSON patch file (reads stdin if omitted)")
    p_apply.add_argument("--dry-run", action="store_true", help="Validate exact matches without writing to disk")

    # cache-verdict
    p_cache = sub.add_parser("cache-verdict", help="Cache adjudication verdict for a chunk pair")
    p_cache.add_argument("--source-hash", default=None, help="Source chunk SHA-256 hash")
    p_cache.add_argument("--target-hash", default=None, help="Target chunk SHA-256 hash")
    p_cache.add_argument(
        "--verdict",
        choices=("NO_CONFLICT", "CONTRADICTION", "OUTDATED_OMISSION"),
        default=None,
        help="Verdict to cache",
    )
    p_cache.add_argument("--reason", default="", help="Short reason for verdict")
    p_cache.add_argument("--json", dest="json_input", default=None, help="JSON string or file with batch verdicts")

    # stats
    p_stats = sub.add_parser("stats", help="Show local SQLite index statistics")
    p_stats.add_argument("--format", choices=("json", "text"), default="json", help="Output format")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    db_path = Path(args.db).resolve() if args.db else (root / ".freshspec" / "index.db")

    if args.command in ("scan", "check"):
        db = FreshSpecDB(db_path)
        try:
            index_summary = index_workspace(root, db)
            target_file = None
            if args.command == "check":
                raw_target = Path(args.file)
                if not raw_target.is_absolute():
                    raw_target = root / raw_target
                target_file = normalize_rel_path(raw_target, root)

            pairs = retrieve_candidate_pairs(
                db,
                target_file=target_file,
                max_pairs=args.max_pairs,
                include_cached=args.include_cached,
            )
        finally:
            db.close()

        if args.format == "json":
            payload = {
                "workspace": str(root),
                "target_file": target_file,
                "index_summary": index_summary,
                "candidate_pairs": pairs,
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(format_pairs_text(pairs, index_summary))
        return 0

    if args.command == "apply":
        if args.patch:
            raw_json = Path(args.patch).read_text(encoding="utf-8")
        else:
            raw_json = sys.stdin.read()

        try:
            data = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            print(json.dumps({"status": "error", "message": f"Invalid JSON input: {exc}"}))
            return 1

        if isinstance(data, dict) and "patches" in data:
            patches = data["patches"]
        elif isinstance(data, dict):
            patches = [data]
        elif isinstance(data, list):
            patches = data
        else:
            print(json.dumps({"status": "error", "message": "Expected JSON object or array of patch objects"}))
            return 1

        results = apply_patches(root, patches, dry_run=args.dry_run)
        has_err = any(r["status"] == "error" for r in results)
        print(json.dumps({"results": results}, indent=2, ensure_ascii=False))
        return 1 if has_err else 0

    if args.command == "cache-verdict":
        db = FreshSpecDB(db_path)
        try:
            entries: List[Dict[str, str]] = []
            if args.json_input:
                p = Path(args.json_input)
                raw = p.read_text(encoding="utf-8") if p.exists() else args.json_input
                parsed = json.loads(raw)
                entries = parsed if isinstance(parsed, list) else [parsed]
            elif args.source_hash and args.target_hash and args.verdict:
                entries = [
                    {
                        "source_chunk_hash": args.source_hash,
                        "target_chunk_hash": args.target_hash,
                        "verdict": args.verdict,
                        "reason": args.reason,
                    }
                ]
            else:
                print(
                    json.dumps(
                        {
                            "status": "error",
                            "message": "Provide --source-hash, --target-hash, and --verdict, or --json",
                        }
                    )
                )
                return 1

            for e in entries:
                db.cache_verdict(
                    e["source_chunk_hash"],
                    e["target_chunk_hash"],
                    e["verdict"],
                    e.get("reason", ""),
                )
            print(json.dumps({"status": "ok", "cached_count": len(entries)}, indent=2))
        finally:
            db.close()
        return 0

    if args.command == "stats":
        db = FreshSpecDB(db_path)
        try:
            stats = db.get_stats()
        finally:
            db.close()
        if args.format == "json":
            print(json.dumps(stats, indent=2))
        else:
            for k, v in stats.items():
                print(f"{k}: {v}")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
