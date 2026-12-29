from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from lxml import etree
from docx import Document


ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / "examples" / "contract-review" / "build_fixture.py"
FINDINGS = ROOT / "examples" / "contract-review" / "fictional-findings.json"
ADD_COMMENTS = (
    ROOT / "skills" / "contract-comment-review" / "scripts" / "add_comments.py"
)
VERIFY_COMMENTS = (
    ROOT / "skills" / "contract-comment-review" / "scripts" / "verify_comments.py"
)
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": W_NS}


def run_cli(*arguments: object) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, *(str(argument) for argument in arguments)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def document_body_text(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as package:
        root = etree.fromstring(package.read("word/document.xml"))
    paragraphs = root.xpath("/w:document/w:body//w:p", namespaces=NS)
    return "\n".join(
        "".join(paragraph.xpath(".//w:t/text()", namespaces=NS))
        for paragraph in paragraphs
    )


class ContractCommentReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.work = Path(self._temporary.name)
        self.input_docx = self.work / "input.docx"
        built = run_cli(BUILDER, self.input_docx)
        self.assertEqual(built.returncode, 0, built.stderr)

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def test_native_comments_preserve_body_text_and_exact_anchors(self) -> None:
        reviewed = self.work / "reviewed.docx"
        added = run_cli(
            ADD_COMMENTS,
            self.input_docx,
            FINDINGS,
            "-o",
            reviewed,
            "--timestamp",
            "2026-01-01T00:00:00Z",
        )
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertTrue(reviewed.is_file())

        report_path = self.work / "verification.json"
        verified = run_cli(
            VERIFY_COMMENTS,
            self.input_docx,
            reviewed,
            FINDINGS,
            "--report",
            report_path,
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["new_comment_count"], 5)
        self.assertTrue(all(report["checks"].values()))

        before = document_body_text(self.input_docx)
        after = document_body_text(reviewed)
        self.assertEqual(before, after)
        self.assertEqual(
            hashlib.sha256(before.encode("utf-8")).hexdigest(),
            report["body_text_sha256"],
        )

        with zipfile.ZipFile(reviewed, "r") as package:
            self.assertIn("word/comments.xml", package.namelist())
            comments_root = etree.fromstring(package.read("word/comments.xml"))
        comments = comments_root.xpath("./w:comment", namespaces=NS)
        self.assertEqual(len(comments), 5)
        authors = [comment.get(f"{{{W_NS}}}author") for comment in comments]
        self.assertEqual(authors.count("OpenLawKit-High"), 4)
        self.assertEqual(authors.count("OpenLawKit-Medium"), 1)
        for comment in comments:
            text = "\n".join(
                "".join(paragraph.xpath(".//w:t/text()", namespaces=NS))
                for paragraph in comment.xpath("./w:p", namespaces=NS)
            )
            self.assertIn("【问题类型】", text)
            self.assertIn("【风险原因】", text)
            self.assertIn("【修订建议】", text)

    def test_ambiguous_anchor_is_rejected_without_output(self) -> None:
        data = json.loads(FINDINGS.read_text(encoding="utf-8"))
        finding = data["findings"][1]
        finding["anchor_text"] = "甲方"
        finding.pop("anchor_occurrence", None)
        data["findings"] = [finding]
        ambiguous_findings = self.work / "ambiguous.json"
        ambiguous_findings.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        output = self.work / "must-not-exist.docx"

        result = run_cli(
            ADD_COMMENTS,
            self.input_docx,
            ambiguous_findings,
            "-o",
            output,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("ambiguous", result.stderr)
        self.assertFalse(output.exists())

    def test_verifier_detects_body_text_tampering(self) -> None:
        reviewed = self.work / "reviewed.docx"
        added = run_cli(ADD_COMMENTS, self.input_docx, FINDINGS, "-o", reviewed)
        self.assertEqual(added.returncode, 0, added.stderr)

        tampered = self.work / "tampered.docx"
        with zipfile.ZipFile(reviewed, "r") as source:
            infos = source.infolist()
            payloads = {info.filename: source.read(info.filename) for info in infos}
        original = "服务期限自2026年3月1日".encode("utf-8")
        replacement = "服务期限自2026年3月2日".encode("utf-8")
        self.assertIn(original, payloads["word/document.xml"])
        payloads["word/document.xml"] = payloads["word/document.xml"].replace(
            original, replacement, 1
        )
        with zipfile.ZipFile(tampered, "w") as target:
            for info in infos:
                target.writestr(info, payloads[info.filename])

        result = run_cli(VERIFY_COMMENTS, self.input_docx, tampered, FINDINGS)
        self.assertEqual(result.returncode, 2)
        self.assertIn("paragraph text changed", result.stderr)

    def test_simple_table_cell_anchor_is_written_and_verified(self) -> None:
        source = self.work / "simple-table.docx"
        document = Document()
        document.add_paragraph("Fictional preamble")
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Item"
        table.cell(0, 1).text = "FICTIONAL UNIT PRICE"
        document.save(source)
        findings = self.work / "simple-table-findings.json"
        findings.write_text(
            json.dumps(
                {
                    "language": "en",
                    "findings": [
                        {
                            "finding_id": "TABLE-CELL-1",
                            "paragraph_text": "FICTIONAL UNIT PRICE",
                            "anchor_text": "FICTIONAL UNIT PRICE",
                            "risk": "High",
                            "issue_type": "Price term",
                            "risk_reason": "The fictional unit price is undefined.",
                            "revision_suggestion": "Define the fictional unit price.",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        reviewed = self.work / "simple-table-reviewed.docx"
        added = run_cli(ADD_COMMENTS, source, findings, "-o", reviewed)
        self.assertEqual(added.returncode, 0, added.stderr)
        verified = run_cli(VERIFY_COMMENTS, source, reviewed, findings)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        report = json.loads(verified.stdout)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["new_comment_count"], 1)
        self.assertEqual(document_body_text(source), document_body_text(reviewed))
        with zipfile.ZipFile(reviewed, "r") as package:
            comments_root = etree.fromstring(package.read("word/comments.xml"))
            document_root = etree.fromstring(package.read("word/document.xml"))
        comments = comments_root.xpath("./w:comment", namespaces=NS)
        self.assertEqual(len(comments), 1)
        cell_paragraphs = document_root.xpath(
            "/w:document/w:body/w:tbl/w:tr/w:tc/w:p", namespaces=NS
        )
        cell_texts = [
            "".join(paragraph.xpath(".//w:t/text()", namespaces=NS))
            for paragraph in cell_paragraphs
        ]
        self.assertIn("FICTIONAL UNIT PRICE", cell_texts)
        anchored = [
            paragraph
            for paragraph in cell_paragraphs
            if paragraph.xpath("./w:commentRangeStart", namespaces=NS)
        ]
        self.assertEqual(len(anchored), 1)
        self.assertEqual(
            "".join(anchored[0].xpath(".//w:t/text()", namespaces=NS)),
            "FICTIONAL UNIT PRICE",
        )

    def _merged_table_findings(self) -> Path:
        findings = self.work / "merged-table-findings.json"
        findings.write_text(
            json.dumps(
                {
                    "language": "en",
                    "findings": [
                        {
                            "finding_id": "TABLE-MERGED-1",
                            "paragraph_text": "MERGED FICTIONAL TERM",
                            "anchor_text": "FICTIONAL TERM",
                            "risk": "Medium",
                            "issue_type": "Merged cell",
                            "risk_reason": "The fictional term is undefined.",
                            "revision_suggestion": "Define the fictional term.",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return findings

    def test_horizontal_span_preserves_body_and_anchors_exact_text(self) -> None:
        source = self.work / "horizontal.docx"
        document = Document()
        document.add_paragraph("Fictional preamble")
        table = document.add_table(rows=2, cols=3)
        table.cell(0, 0).text = "Item"
        header = table.cell(0, 1).merge(table.cell(0, 2))
        header.text = "MERGED FICTIONAL "
        header.paragraphs[0].add_run("TERM").bold = True
        table.cell(1, 0).text = "Fictional sample"
        document.add_paragraph("Fictional ending")
        document.save(source)
        findings = self._merged_table_findings()
        reviewed = self.work / "horizontal-reviewed.docx"
        added = run_cli(ADD_COMMENTS, source, findings, "-o", reviewed)
        self.assertEqual(added.returncode, 0, added.stderr)
        verified = run_cli(VERIFY_COMMENTS, source, reviewed, findings)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        report = json.loads(verified.stdout)
        self.assertEqual(report["new_comment_count"], 1)
        self.assertEqual(report["comments"][0]["anchor_text"], "FICTIONAL TERM")
        self.assertEqual(report["comments"][0]["anchor_start"], len("MERGED "))
        self.assertEqual(document_body_text(source), document_body_text(reviewed))
        with zipfile.ZipFile(reviewed) as package:
            root = etree.fromstring(package.read("word/document.xml"))
        starts = root.xpath(
            "//w:tc[w:tcPr/w:gridSpan[@w:val='2']]/w:p/w:commentRangeStart",
            namespaces=NS,
        )
        self.assertEqual(len(starts), 1)

    def test_duplicate_horizontal_cell_text_needs_an_occurrence(self) -> None:
        source = self.work / "duplicate.docx"
        document = Document()
        table = document.add_table(rows=2, cols=2)
        for row in range(2):
            cell = table.cell(row, 0).merge(table.cell(row, 1))
            cell.text = "MERGED FICTIONAL TERM"
        document.save(source)
        output = self.work / "duplicate-reviewed.docx"
        result = run_cli(ADD_COMMENTS, source, self._merged_table_findings(), "-o", output)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("paragraph_text is ambiguous", result.stderr)
        self.assertFalse(output.exists())

    def test_unsupported_table_merges_are_rejected_without_output(self) -> None:
        findings = self._merged_table_findings()
        source = self.work / "unsupported.docx"
        output = self.work / "must-not-exist-merged.docx"
        for case in ("vertical", "legacy", "missing", "duplicate", "skipped", "0", "bad", "3"):
            with self.subTest(case=case):
                document = Document()
                table = document.add_table(rows=2, cols=2)
                if case == "vertical":
                    cell = table.cell(0, 0).merge(table.cell(1, 0))
                else:
                    cell = table.cell(0, 0).merge(table.cell(0, 1))
                    span = cell._tc.find("w:tcPr/w:gridSpan", namespaces=NS)
                    if case == "legacy":
                        span.tag = f"{{{W_NS}}}hMerge"
                        span.set(f"{{{W_NS}}}val", "restart")
                    elif case == "missing":
                        span.attrib.clear()
                    elif case == "duplicate":
                        etree.SubElement(span.getparent(), span.tag, span.attrib)
                    elif case == "skipped":
                        props = table.rows[0]._tr.get_or_add_trPr()
                        before = etree.SubElement(props, f"{{{W_NS}}}gridBefore")
                        before.set(f"{{{W_NS}}}val", "1")
                    else:
                        span.set(f"{{{W_NS}}}val", case)
                cell.text = "MERGED FICTIONAL TERM"
                document.save(source)
                result = run_cli(ADD_COMMENTS, source, findings, "-o", output)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("unsupported", result.stderr)
                self.assertFalse(output.exists())

    def test_horizontal_span_requires_one_table_grid(self) -> None:
        source = self.work / "ambiguous-grid.docx"
        document = Document()
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "MERGED FICTIONAL TERM"
        grid = table._tbl.tblGrid
        extra = etree.Element(grid.tag)
        extra.append(grid[-1])
        grid.addnext(extra)
        document.save(source)
        output = self.work / "ambiguous-grid-reviewed.docx"
        result = run_cli(ADD_COMMENTS, source, self._merged_table_findings(), "-o", output)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("ambiguous table cell", result.stderr)
        self.assertFalse(output.exists())

    def test_nested_table_cell_anchor_is_rejected(self) -> None:
        source = self.work / "nested-table.docx"
        document = Document()
        outer = document.add_table(rows=1, cols=1)
        inner = outer.cell(0, 0).add_table(rows=1, cols=1)
        inner.cell(0, 0).text = "NESTED FICTIONAL TERM"
        document.save(source)
        findings = self.work / "nested-table-findings.json"
        findings.write_text(
            json.dumps(
                {
                    "language": "en",
                    "findings": [
                        {
                            "finding_id": "TABLE-NESTED-1",
                            "paragraph_text": "NESTED FICTIONAL TERM",
                            "anchor_text": "NESTED FICTIONAL TERM",
                            "risk": "Low",
                            "issue_type": "Nested table",
                            "risk_reason": "Nested tables are ambiguous.",
                            "revision_suggestion": "Flatten the table before commenting.",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        output = self.work / "must-not-exist-nested.docx"
        result = run_cli(ADD_COMMENTS, source, findings, "-o", output)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("nested tables are unsupported", result.stderr)
        self.assertFalse(output.exists())

    def test_header_anchor_is_refused_by_name(self) -> None:
        source = self.work / "header-only.docx"
        document = Document()
        document.add_paragraph("Fictional body preamble")
        document.sections[0].header.paragraphs[0].text = "HEADER ONLY FICTIONAL TERM"
        document.save(source)
        findings = self.work / "header-findings.json"
        findings.write_text(
            json.dumps(
                {
                    "language": "en",
                    "findings": [
                        {
                            "finding_id": "HEADER-1",
                            "paragraph_text": "HEADER ONLY FICTIONAL TERM",
                            "anchor_text": "HEADER ONLY FICTIONAL TERM",
                            "risk": "Medium",
                            "issue_type": "Header term",
                            "risk_reason": "Header text is not an allowed comment location.",
                            "revision_suggestion": "Move the term into the body before commenting.",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        output = self.work / "must-not-exist-header.docx"
        result = run_cli(ADD_COMMENTS, source, findings, "-o", output)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("header/footer comment anchors are unsupported", result.stderr)
        self.assertFalse(output.exists())

    def test_verifier_detects_table_text_tampering(self) -> None:
        source = self.work / "table-input.docx"
        document = Document()
        document.add_paragraph("Anchor paragraph")
        document.add_table(rows=1, cols=1).cell(0, 0).text = "ORIGINAL TABLE TERM"
        document.save(source)
        findings = self.work / "table-findings.json"
        findings.write_text(
            json.dumps(
                {
                    "language": "en",
                    "findings": [
                        {
                            "finding_id": "TABLE-1",
                            "paragraph_text": "Anchor paragraph",
                            "anchor_text": "Anchor",
                            "risk": "High",
                            "issue_type": "Scope",
                            "risk_reason": "The term is unclear.",
                            "revision_suggestion": "Clarify the term.",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        reviewed = self.work / "table-reviewed.docx"
        added = run_cli(ADD_COMMENTS, source, findings, "-o", reviewed)
        self.assertEqual(added.returncode, 0, added.stderr)

        tampered = self.work / "table-tampered.docx"
        with zipfile.ZipFile(reviewed, "r") as package:
            infos = package.infolist()
            payloads = {info.filename: package.read(info.filename) for info in infos}
        payloads["word/document.xml"] = payloads["word/document.xml"].replace(
            b"ORIGINAL TABLE TERM", b"ALTERED  TABLE TERM", 1
        )
        with zipfile.ZipFile(tampered, "w") as package:
            for info in infos:
                package.writestr(info, payloads[info.filename])

        result = run_cli(VERIFY_COMMENTS, source, tampered, findings)
        self.assertEqual(result.returncode, 2)
        self.assertIn("canonical main-body text hash changed", result.stderr)

    def test_identical_comment_texts_are_matched_by_anchor(self) -> None:
        data = json.loads(FINDINGS.read_text(encoding="utf-8"))
        first, second = data["findings"][:2]
        for field in ("risk", "issue_type", "risk_reason", "revision_suggestion"):
            second[field] = first[field]
        data["findings"] = [first, second]
        findings = self.work / "identical-comments.json"
        findings.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        reviewed = self.work / "identical-comments.docx"

        added = run_cli(ADD_COMMENTS, self.input_docx, findings, "-o", reviewed)
        self.assertEqual(added.returncode, 0, added.stderr)
        verified = run_cli(VERIFY_COMMENTS, self.input_docx, reviewed, findings)
        self.assertEqual(verified.returncode, 0, verified.stderr)

    def test_identical_comments_on_repeated_anchors_in_one_paragraph(self) -> None:
        source = self.work / "repeated-anchor-input.docx"
        document = Document()
        document.add_paragraph("repeat term and repeat term")
        document.save(source)
        common = {
            "paragraph_text": "repeat term and repeat term",
            "anchor_text": "repeat",
            "risk": "Medium",
            "issue_type": "Repeated term",
            "risk_reason": "The repeated term requires review.",
            "revision_suggestion": "Clarify this occurrence.",
        }
        findings_data = {
            "language": "en",
            "findings": [
                {"finding_id": "REPEAT-1", "anchor_occurrence": 1, **common},
                {"finding_id": "REPEAT-2", "anchor_occurrence": 2, **common},
            ],
        }
        findings = self.work / "repeated-anchor-findings.json"
        findings.write_text(json.dumps(findings_data), encoding="utf-8")
        reviewed = self.work / "repeated-anchor-reviewed.docx"

        added = run_cli(ADD_COMMENTS, source, findings, "-o", reviewed)
        self.assertEqual(added.returncode, 0, added.stderr)
        verified = run_cli(VERIFY_COMMENTS, source, reviewed, findings)
        self.assertEqual(verified.returncode, 0, verified.stderr)

    def test_noncanonical_comments_relationship_is_rejected(self) -> None:
        reviewed = self.work / "reviewed.docx"
        added = run_cli(ADD_COMMENTS, self.input_docx, FINDINGS, "-o", reviewed)
        self.assertEqual(added.returncode, 0, added.stderr)
        malformed = self.work / "wrong-relationship.docx"
        with zipfile.ZipFile(reviewed, "r") as package:
            infos = package.infolist()
            payloads = {info.filename: package.read(info.filename) for info in infos}
        relationship = "word/_rels/document.xml.rels"
        payloads[relationship] = payloads[relationship].replace(
            b'Target="comments.xml"', b'Target="evil/comments.xml"', 1
        )
        with zipfile.ZipFile(malformed, "w") as package:
            for info in infos:
                package.writestr(info, payloads[info.filename])

        result = run_cli(VERIFY_COMMENTS, self.input_docx, malformed, FINDINGS)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unsupported target", result.stderr)


if __name__ == "__main__":
    unittest.main()
