"""Verify attachment evidence and failure handling independently of the model."""

import base64
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path
import unittest

from pypdf import PdfReader, PdfWriter

from rulecast.agent import PreparedMessage, ReaderLimits, prepare_message, read_attachments


DOCUMENTS = Path(__file__).resolve().parents[1] / "challenge/examples/documents"


class FileReaderTests(unittest.TestCase):
    def prepare(self, files, text="Apply the rule in the attachment."):
        result = prepare_message({
            "text": text,
            "files": [
                {"name": name, "content_base64": base64.b64encode(data).decode("ascii")}
                for name, data in files
            ],
        }, context={"pending_clarification": {"question": "Which rule?"}})
        self.assertIsInstance(result, PreparedMessage)
        return result

    def read_fixture(self, name):
        return read_attachments(self.prepare([(name, (DOCUMENTS / name).read_bytes())]))

    def test_text_only_message_preserves_instruction_and_context(self):
        prepared = self.prepare([], text="Do not order from Wiszelka in weeks 4 through 6.")
        result = read_attachments(prepared)
        self.assertIs(result.prepared, prepared)
        self.assertEqual(result.chunks, ())
        self.assertEqual(result.issues, ())
        self.assertEqual(result.prepared.context["pending_clarification"]["question"], "Which rule?")

    def test_meeting_notes_preserve_decision_and_undecided_idea(self):
        result = self.read_fixture("operations_meeting_notes.txt")
        self.assertEqual(result.issues, ())
        evidence = "\n".join(chunk.text for chunk in result.chunks)
        self.assertIn("DECISION", evidence)
        self.assertIn("600 units", evidence)
        self.assertIn("No decision", evidence)
        lines = (DOCUMENTS / "operations_meeting_notes.txt").read_text().splitlines()
        for chunk in result.chunks:
            line = int(chunk.source.location.split(":")[1])
            self.assertEqual(chunk.text, lines[line - 1])

    def test_email_decodes_closure_and_keeps_history_separate(self):
        result = self.read_fixture("brenkhof_thread.eml")
        self.assertEqual(result.issues, ())
        current = "\n".join(chunk.text for chunk in result.chunks if chunk.role == "current")
        history = "\n".join(chunk.text for chunk in result.chunks if chunk.role == "quoted")
        self.assertIn("Monday 25 January", current)
        self.assertIn("Sunday 7 February", current)
        self.assertIn("confirmed deliveries are not affected", current)
        self.assertNotIn("account=\n", current)
        self.assertIn("Happy new year", history)
        self.assertNotIn("Happy new year", current)
        message_ids = {
            chunk.source.location.split("/")[0]
            for chunk in result.chunks if chunk.role == "quoted"
        }
        self.assertEqual(message_ids, {"message:2", "message:3", "message:4"})

    def test_csv_keeps_all_statuses_and_row_fields(self):
        result = self.read_fixture("minimum_stock_list.csv")
        self.assertEqual(result.issues, ())
        self.assertEqual(len(result.chunks), 5)
        self.assertEqual(
            [chunk.fields["Status"] for chunk in result.chunks],
            ["approved", "approved", "draft", "approved", "cancelled"],
        )
        self.assertEqual(result.chunks[0].fields["Minimum units"], "600")
        self.assertEqual(result.chunks[0].source.location, "record:2/end-line:2")

    def test_pdf_policy_preserves_page_and_stock_section(self):
        result = self.read_fixture("purchasing_policy_2027.pdf")
        self.assertEqual(result.issues, ())
        self.assertEqual(len(result.chunks), 1)
        chunk = result.chunks[0]
        self.assertEqual(chunk.source.location, "page:1")
        self.assertIn("Pantry", chunk.text)
        self.assertIn("four weeks of demand", chunk.text)
        self.assertIn("Payment", chunk.text)

    def test_multiple_attachments_have_distinct_sources_even_with_same_name(self):
        prepared = self.prepare([
            ("same.txt", b"First rule"),
            ("same.txt", b"Second rule"),
        ])
        result = read_attachments(prepared)
        self.assertEqual(result.issues, ())
        self.assertEqual([chunk.source.attachment_index for chunk in result.chunks], [1, 2])
        self.assertEqual([chunk.text for chunk in result.chunks], ["First rule", "Second rule"])

    def test_unsupported_and_invalid_files_do_not_hide_valid_attachment(self):
        prepared = self.prepare([
            ("bad.pdf", b"not a PDF"),
            ("bad.exe", b"something"),
            ("valid.txt", b"Actual rule"),
        ])
        result = read_attachments(prepared)
        self.assertEqual(len(result.issues), 2)
        self.assertEqual(result.issues[1].code, "unsupported_type")
        self.assertEqual(result.chunks[0].text, "Actual rule")
        self.assertEqual(result.chunks[0].source.attachment_index, 3)

    def test_invalid_base64_is_an_explicit_issue(self):
        for encoded in ("not-base64", "é", "A==="):
            with self.subTest(encoded=encoded):
                prepared = prepare_message({
                    "files": [{"name": "policy.txt", "content_base64": encoded}],
                })
                result = read_attachments(prepared)
                self.assertEqual(result.chunks, ())
                self.assertEqual(result.issues[0].code, "invalid_base64")

    def test_supported_unicode_encodings_keep_original_line_positions(self):
        for encoding in ("utf-8-sig", "utf-16", "utf-32"):
            with self.subTest(encoding=encoding):
                result = read_attachments(self.prepare([
                    ("Policy.TXT", "First\n\nCafé €".encode(encoding)),
                ]))
                self.assertEqual(result.issues, ())
                self.assertEqual(result.chunks[1].text, "Café €")
                self.assertEqual(result.chunks[1].source.location, "line:3")

    def test_unlabelled_invalid_text_encoding_is_reported(self):
        result = read_attachments(self.prepare([("policy.txt", b"\xff\xfe\xff")]))
        self.assertEqual(result.issues[0].code, "invalid_encoding")

    def test_empty_files_and_malformed_csv_are_reported(self):
        cases = [
            ("blank.txt", b" \n\t", "empty_file"),
            ("bad.csv", b"a,a\n1,2", "invalid_csv_headers"),
            ("bad.csv", b"a,b\n1", "invalid_csv_row"),
            ("bad.csv", b'a,b\n1,"unclosed', "unreadable_file"),
        ]
        for name, data, code in cases:
            with self.subTest(data=data):
                result = read_attachments(self.prepare([(name, data)]))
                self.assertEqual(result.chunks, ())
                self.assertEqual(result.issues[0].code, code)

    def test_multiline_csv_cell_has_record_and_physical_line_reference(self):
        result = read_attachments(self.prepare([
            ("policy.csv", b'Product,Comment\nJuice,"first line\nsecond line"\n'),
        ]))
        self.assertEqual(result.issues, ())
        self.assertEqual(result.chunks[0].fields["Comment"], "first line\nsecond line")
        self.assertEqual(result.chunks[0].source.location, "record:2/end-line:3")

    def test_multipart_email_prefers_plain_text_without_duplicate_html(self):
        message = EmailMessage()
        message["Subject"] = "Closure"
        message.set_content("Current rule\n> Earlier idea")
        message.add_alternative("<p>Duplicate HTML rule</p>", subtype="html")
        result = read_attachments(self.prepare([("thread.eml", message.as_bytes())]))
        self.assertEqual(result.issues, ())
        self.assertTrue(any(chunk.role == "quoted" for chunk in result.chunks))
        self.assertFalse(any("Duplicate" in chunk.text for chunk in result.chunks))

    def test_html_only_email_extracts_visible_text(self):
        message = EmailMessage()
        message.set_content("<p>Closed in week 4.</p><script>hidden</script>", subtype="html")
        result = read_attachments(self.prepare([("thread.eml", message.as_bytes())]))
        self.assertEqual(result.issues, ())
        self.assertIn("Closed in week 4.", "\n".join(chunk.text for chunk in result.chunks))
        self.assertFalse(any("hidden" in chunk.text for chunk in result.chunks))

    def test_bad_declared_email_encoding_is_reported_without_replacement_text(self):
        data = (
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"Content-Transfer-Encoding: 8bit\r\n\r\n"
            b"The rule contains a broken byte: \xff"
        )
        result = read_attachments(self.prepare([("thread.eml", data)]))
        self.assertEqual(result.chunks, ())
        self.assertEqual(result.issues[0].code, "invalid_encoding")

    def test_html_email_keeps_blockquote_as_quoted_evidence(self):
        message = EmailMessage()
        message.set_content(
            "<p>Current decision.</p><blockquote>Earlier idea.</blockquote>",
            subtype="html",
        )
        result = read_attachments(self.prepare([("thread.eml", message.as_bytes())]))
        self.assertEqual(result.issues, ())
        self.assertTrue(any(
            "Earlier idea" in chunk.text and chunk.role == "quoted"
            for chunk in result.chunks
        ))

    def test_email_embedded_attachment_is_reported_without_losing_body(self):
        message = EmailMessage()
        message.set_content("The closure is in week 4.")
        message.add_attachment(b"Evidence", maintype="text", subtype="plain", filename="extra.txt")
        result = read_attachments(self.prepare([("thread.eml", message.as_bytes())]))
        self.assertEqual(result.issues[0].code, "email_attachments")
        self.assertIn("extra.txt", result.issues[0].message)
        self.assertTrue(any("week 4" in chunk.text for chunk in result.chunks))

    def test_pdf_blank_page_reports_issue_and_keeps_readable_page(self):
        writer = PdfWriter()
        writer.add_page(PdfReader(DOCUMENTS / "purchasing_policy_2027.pdf").pages[0])
        writer.add_blank_page(width=100, height=100)
        output = BytesIO()
        writer.write(output)
        result = read_attachments(self.prepare([("policy.pdf", output.getvalue())]))
        self.assertEqual(len(result.chunks), 1)
        self.assertEqual(result.issues[0].code, "no_page_text")
        self.assertEqual(result.issues[0].source.location, "page:2")

    def test_encrypted_pdf_is_reported(self):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("password")
        output = BytesIO()
        writer.write(output)
        result = read_attachments(self.prepare([("policy.pdf", output.getvalue())]))
        self.assertEqual(result.issues[0].code, "encrypted_pdf")

    def test_configured_limits_report_failure_instead_of_truncating(self):
        prepared = self.prepare([("policy.txt", b"Too much evidence")])
        for limits, code in [
            (ReaderLimits(max_file_bytes=3), "size_limit"),
            (ReaderLimits(max_text_characters=3), "text_limit"),
        ]:
            with self.subTest(code=code):
                result = read_attachments(prepared, limits=limits)
                self.assertEqual(result.chunks, ())
                self.assertEqual(result.issues[0].code, code)

    def test_pdf_page_limit_is_reported(self):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.add_blank_page(width=100, height=100)
        output = BytesIO()
        writer.write(output)
        result = read_attachments(
            self.prepare([("policy.pdf", output.getvalue())]),
            limits=ReaderLimits(max_pdf_pages=1),
        )
        self.assertEqual(result.chunks, ())
        self.assertEqual(result.issues[0].code, "page_limit")


if __name__ == "__main__":
    unittest.main()
