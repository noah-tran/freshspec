#!/usr/bin/env python3
"""
Comprehensive unittest suite for FreshSpec (zero-dependency stdlib only).
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import zipfile
import zlib
from contextlib import redirect_stdout
from pathlib import Path

# Make freshspec_engine importable
REPO_ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = REPO_ROOT / "skills" / "freshspec" / "scripts"
sys.path.insert(0, str(ENGINE_DIR))

import freshspec_engine as fe  # noqa: E402


def create_minimal_docx(path: Path, paragraphs: list[tuple[str, str | None]]) -> None:
    """Create a valid minimal .docx archive with (text, style_or_None) paragraphs."""
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body_xml_parts = []
    for text, style in paragraphs:
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        escaped = (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        body_xml_parts.append(f"<w:p>{ppr}<w:r><w:t>{escaped}</w:t></w:r></w:p>")

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{w_ns}"><w:body>'
        + "".join(body_xml_parts)
        + "</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("word/document.xml", doc_xml)


def create_minimal_pdf(path: Path, lines: list[str], encrypted: bool = False) -> None:
    """Create a minimal PDF with a FlateDecode text stream (or encrypted marker)."""
    if encrypted:
        path.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Encrypt 2 0 R >>\nendobj\n%%EOF\n")
        return

    ops = ["BT", "/F1 12 Tf"]
    for ln in lines:
        safe = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"({safe}) Tj")
    ops.append("ET")
    compressed = zlib.compress("\n".join(ops).encode("latin-1"))
    raw = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Filter /FlateDecode /Length "
        + str(len(compressed)).encode("ascii")
        + b" >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    path.write_bytes(raw)


class TestFreshSpecEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / ".freshspec" / "index.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *args: str) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = fe.main(["--root", str(self.root), "--db", str(self.db_path), *args])
        return code, buf.getvalue()

    def test_markdown_frontmatter_and_hierarchical_chunking(self) -> None:
        md_file = self.root / "specs" / "prd.md"
        md_file.parent.mkdir(parents=True, exist_ok=True)
        md_file.write_text(
            "---\n"
            "title: Auth PRD\n"
            "status: approved\n"
            "date: 2026-11-01\n"
            "---\n\n"
            "# Auth System\n"
            "Overview text.\n\n"
            "## Session Timeout\n"
            "Sessions expire after 30 days.\n\n"
            "### Enterprise Override\n"
            "Enterprise admins can set 14 days.\n",
            encoding="utf-8",
        )
        doc = fe.parse_document(md_file, self.root)
        self.assertEqual(doc.authority_rank, 1)  # status: approved
        self.assertEqual(doc.doc_date, "2026-11-01")
        self.assertEqual(len(doc.chunks), 3)
        self.assertEqual(doc.chunks[0].heading_path, "Auth System")
        self.assertEqual(doc.chunks[1].heading_path, "Auth System > Session Timeout")
        self.assertEqual(doc.chunks[2].heading_path, "Auth System > Session Timeout > Enterprise Override")
        self.assertLess(doc.chunks[0].line_start, doc.chunks[1].line_start)
        self.assertLess(doc.chunks[1].line_start, doc.chunks[2].line_start)

    def test_incremental_hashing_and_pruning(self) -> None:
        f1 = self.root / "doc1.md"
        f2 = self.root / "doc2.md"
        f1.write_text("# Plan\nStandard fee is $500.\n", encoding="utf-8")
        f2.write_text("# Pricing FINAL\nStandard fee is $850.\n", encoding="utf-8")

        db = fe.FreshSpecDB(self.db_path)
        try:
            s1 = fe.index_workspace(self.root, db)
            self.assertEqual(s1["indexed_or_updated"], 2)
            self.assertEqual(s1["unchanged_skipped"], 0)

            # Second run with no changes skips both
            s2 = fe.index_workspace(self.root, db)
            self.assertEqual(s2["indexed_or_updated"], 0)
            self.assertEqual(s2["unchanged_skipped"], 2)

            # Modify f1 only
            f1.write_text("# Plan\nStandard fee is $600.\n", encoding="utf-8")
            s3 = fe.index_workspace(self.root, db)
            self.assertEqual(s3["indexed_or_updated"], 1)
            self.assertEqual(s3["unchanged_skipped"], 1)

            # Delete f2
            f2.unlink()
            s4 = fe.index_workspace(self.root, db)
            self.assertEqual(s4["removed"], 1)
            self.assertEqual(db.get_stats()["documents"], 1)
        finally:
            db.close()

    def test_docx_parsing_and_surgical_patching(self) -> None:
        docx_path = self.root / "proposal.docx"
        create_minimal_docx(
            docx_path,
            [
                ("Client Proposal", "Heading1"),
                ("Onboarding Fee", "Heading2"),
                ("Standard onboarding fee is $500 one-time.", None),
            ],
        )
        doc = fe.parse_document(docx_path, self.root)
        self.assertEqual(doc.warnings, [])
        self.assertTrue(any("$500" in c.content for c in doc.chunks))
        self.assertTrue(any("Onboarding Fee" in c.heading_path for c in doc.chunks))

        # Surgical patch on DOCX
        res = fe.apply_patch_to_docx_file(
            docx_path,
            search_block="Standard onboarding fee is $500 one-time.",
            replace_block="Standard onboarding fee is $850 one-time.",
        )
        self.assertEqual(res["status"], "applied")

        reparsed = fe.parse_document(docx_path, self.root)
        self.assertTrue(any("$850" in c.content for c in reparsed.chunks))
        self.assertFalse(any("$500" in c.content for c in reparsed.chunks))

    def test_pdf_parsing_and_encrypted_fallback(self) -> None:
        pdf_ok = self.root / "pricing-FINAL.pdf"
        create_minimal_pdf(
            pdf_ok,
            ["2027 Pricing Sheet", "Standard Onboarding Fee: $850 one-time"],
        )
        doc = fe.parse_document(pdf_ok, self.root)
        self.assertEqual(doc.warnings, [])
        self.assertTrue(any("$850" in c.content for c in doc.chunks))

        pdf_enc = self.root / "secret.pdf"
        create_minimal_pdf(pdf_enc, [], encrypted=True)
        enc_doc = fe.parse_document(pdf_enc, self.root)
        self.assertEqual(enc_doc.chunks, [])
        self.assertTrue(any("encrypted" in w.lower() for w in enc_doc.warnings))

    def test_fact_collision_and_authority_resolution(self) -> None:
        pricing = self.root / "pricing" / "pricing-2027-FINAL.md"
        proposal = self.root / "templates" / "client-proposal.md"
        pricing.parent.mkdir(parents=True, exist_ok=True)
        proposal.parent.mkdir(parents=True, exist_ok=True)

        pricing.write_text(
            "---\nstatus: approved\ndate: 2026-12-10\n---\n"
            "# Onboarding Fee\nStandard onboarding fee is $850.\n",
            encoding="utf-8",
        )
        proposal.write_text(
            "---\ndate: 2026-09-01\n---\n"
            "# Onboarding Fee\nStandard onboarding fee is $500.\n",
            encoding="utf-8",
        )

        code, out = self._run_cli("scan", "--format", "json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        pairs = payload["candidate_pairs"]
        self.assertGreaterEqual(len(pairs), 1)
        top = pairs[0]
        self.assertEqual(top["source"]["file"], "pricing/pricing-2027-FINAL.md")
        self.assertEqual(top["target"]["file"], "templates/client-proposal.md")
        self.assertIn("CURRENCY", top["trigger_reason"])

    def test_fts5_change_trigger_and_newer_note_override(self) -> None:
        prd = self.root / "specs" / "prd-export.md"
        notes = self.root / "notes" / "2026-12-16-sync.md"
        prd.parent.mkdir(parents=True, exist_ok=True)
        notes.parent.mkdir(parents=True, exist_ok=True)

        prd.write_text(
            "---\ndate: 2026-10-01\n---\n"
            "# Bulk Export\nTarget launch: Q1 2027. Available for all tiers.\n",
            encoding="utf-8",
        )
        notes.write_text(
            "---\ndate: 2026-12-16\n---\n"
            "# Weekly Sync\nBulk Export launch is delayed to Q2 2027 and restricted to Pro only.\n",
            encoding="utf-8",
        )

        code, out = self._run_cli("check", "notes/2026-12-16-sync.md", "--format", "json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        pairs = payload["candidate_pairs"]
        self.assertGreaterEqual(len(pairs), 1)
        top = pairs[0]
        # Newer meeting note with explicit change trigger overrides older PRD
        self.assertEqual(top["source"]["file"], "notes/2026-12-16-sync.md")
        self.assertEqual(top["target"]["file"], "specs/prd-export.md")
        self.assertIn("Change trigger", top["trigger_reason"])

    def test_verdict_caching_silences_pair(self) -> None:
        f1 = self.root / "pricing-FINAL.md"
        f2 = self.root / "proposal.md"
        f1.write_text("# Onboarding\nOnboarding fee is $850.\n", encoding="utf-8")
        f2.write_text("# Onboarding\nOnboarding fee is $500.\n", encoding="utf-8")

        _, out1 = self._run_cli("scan", "--format", "json")
        pairs1 = json.loads(out1)["candidate_pairs"]
        self.assertEqual(len(pairs1), 1)

        src_hash = pairs1[0]["source"]["chunk_hash"]
        tgt_hash = pairs1[0]["target"]["chunk_hash"]

        code_c, _ = self._run_cli(
            "cache-verdict",
            "--source-hash", src_hash,
            "--target-hash", tgt_hash,
            "--verdict", "NO_CONFLICT",
            "--reason", "Legacy grandfathered proposal",
        )
        self.assertEqual(code_c, 0)

        _, out2 = self._run_cli("scan", "--format", "json")
        pairs2 = json.loads(out2)["candidate_pairs"]
        self.assertEqual(len(pairs2), 0)

    def test_markdown_surgical_patch_and_safety(self) -> None:
        target = self.root / "proposal.md"
        target.write_text("# Fees\n- Onboarding: $500\n- Monthly: $149\n", encoding="utf-8")

        patch_file = self.root / "patch.json"
        patch_file.write_text(
            json.dumps(
                [
                    {
                        "file_path": "proposal.md",
                        "search_block": "- Onboarding: $500",
                        "replace_block": "- Onboarding: $850",
                    }
                ]
            ),
            encoding="utf-8",
        )

        # Dry run leaves file untouched
        code_dry, out_dry = self._run_cli("apply", "--patch", str(patch_file), "--dry-run")
        self.assertEqual(code_dry, 0)
        self.assertEqual(json.loads(out_dry)["results"][0]["status"], "dry_run_ok")
        self.assertIn("$500", target.read_text(encoding="utf-8"))

        # Real apply updates only the matched line
        code_apply, out_apply = self._run_cli("apply", "--patch", str(patch_file))
        self.assertEqual(code_apply, 0)
        self.assertEqual(json.loads(out_apply)["results"][0]["status"], "applied")
        content = target.read_text(encoding="utf-8")
        self.assertIn("- Onboarding: $850", content)
        self.assertIn("- Monthly: $149", content)

        # Re-applying same patch fails safely because search_block no longer exists
        code_fail, out_fail = self._run_cli("apply", "--patch", str(patch_file))
        self.assertEqual(code_fail, 1)
        self.assertEqual(json.loads(out_fail)["results"][0]["status"], "error")

    def test_sample_workspace_end_to_end(self) -> None:
        sample_root = REPO_ROOT / "examples" / "sample-workspace"
        self.assertTrue(sample_root.exists(), "examples/sample-workspace must exist")

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = fe.main(
                [
                    "--root", str(sample_root),
                    "--db", str(self.db_path),
                    "scan",
                    "--format", "json",
                ]
            )
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        pairs = payload["candidate_pairs"]

        file_pairs = {(p["source"]["file"], p["target"]["file"]) for p in pairs}
        self.assertIn(
            ("notes/2026-12-16-weekly-sync.md", "specs/prd-bulk-export.md"),
            file_pairs,
            f"Expected Bulk Export PRD drift pair, got: {file_pairs}",
        )
        self.assertIn(
            ("pricing/pricing-2027-FINAL.md", "templates/client-proposal-v3.md"),
            file_pairs,
            f"Expected Pricing vs Proposal drift pair, got: {file_pairs}",
        )


if __name__ == "__main__":
    unittest.main()
