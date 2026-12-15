import asyncio
import io
import json
import shutil
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from mcp.server.fastmcp import FastMCP
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from archive import database, index_pending_vectors, rebuild_embedding_index, write_message, reindex
from archive_hub import ArchiveHub
from document_index import index_document, index_document_vectors, indexed_text
from document_reader import extract_document
from manual_import import import_file
from mcp_server import add_archive_tools
from retrieval import history_page, lookup, EmbeddingUnavailable


def report():
    pdf = PdfWriter()
    font = pdf._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica")}))
    for number in range(1, 33):
        page = pdf.add_blank_page(width=612, height=920)
        page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font})
        stream = DecodedStreamObject()
        lines = [f"Minutes of meeting {number}. Project decisions and actions."] * 15
        if number == 32:
            lines.append("Zircongate confirmed for Friday.")
        stream.set_data(("BT /F1 12 Tf 12 TL 35 840 Td " +
                         " ".join(f"({line}) Tj T*" for line in lines) + " ET").encode())
        page[NameObject("/Contents")] = pdf._add_object(stream)
    out = io.BytesIO()
    pdf.write(out)
    return out.getvalue()


class FakeEmbedder:
    defer_indexing = True
    identity = "openai:fixture"

    def encode(self, texts):
        import numpy as np
        return [np.array([1., 0.] if "Zircongate" in txt or txt == "закрываем" else [0., 1.])
                for txt in texts]


class DocumentSearchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state"

    def upload(self, filename, data, name="Созвоны", embedder=None):
        out = io.BytesIO()
        with ZipFile(out, "w") as archive:
            archive.writestr("_chat.txt", f"[15.12.2026, 12:00] Аня: <прикреплено: {filename}>\nОтчёт")
            archive.writestr(filename, data)
        return import_file(self.state, out, "WhatsApp.zip", name=name, embedder=embedder)["chat_id"]

    def test_long_report_backfill_paging_and_mcp(self):
        chat = self.upload("report.pdf", report())
        with database(self.state, writable=True) as db:
            db.execute("DELETE FROM document_links")
            db.execute("DELETE FROM meta WHERE key='document_links_v1'")
        self.assertEqual(index_document(self.state), 1)
        self.assertEqual(index_document(self.state), 0)
        with database(self.state) as db:
            hits = history_page(db, chat, query="Zircongate")["messages"]
            self.assertEqual(hits[0]["attachments"][0]["page"], 32)
            self.assertFalse(lookup(db, "Zircongate", chat="Другой")["matches"])
            self.assertFalse(lookup(db, "Zircongate", before="2026-12-15T00:00:00Z")["matches"])
            self.assertTrue(lookup(db, "Отчёт")["matches"])
            self.assertTrue(lookup(db, "report")["matches"])
            self.assertFalse(lookup(db, "report", documents_only=True)["matches"])
            self.assertFalse(lookup(db, "Отчёт", documents_only=True)["matches"])
            checksum = db.execute("SELECT digest FROM documents").fetchone()[0]
            text = indexed_text(db, checksum, 0)
            self.assertEqual(text["next_offset"], 12000)
            self.assertNotIn("Zircongate", text["text"])
            while text["next_offset"] is not None:
                text = indexed_text(db, checksum, text["next_offset"])
            self.assertIn("Zircongate", text["text"])
        asyncio.run(self.read_mcp(checksum))

    async def read_mcp(self, checksum):
        server = FastMCP("fixture")
        add_archive_tools(server, lambda: self.state)
        with patch("mcp_server.configured_embedder", return_value=None):
            _, result = await server.call_tool("search_messages", {"query": "Zircongate", "documents_only": True})
        self.assertNotIn(checksum, json.dumps(result))
        hit, = result["matches"]
        entry, = hit["attachments"]
        self.assertIn("Zircongate", entry["document_excerpt"])
        self.assertEqual(entry["page"], 32)
        self.assertGreater(entry["document_offset"], 12000)
        _, section = await server.call_tool("get_document", {
            "chat": hit["chat"], "timestamp": hit["timestamp"], "author": hit["author"],
            "filename": entry["filename"], "offset": entry["document_offset"]})
        self.assertIn("Zircongate", section["text"])
        self.assertIsNone(section["next_offset"])

    @unittest.skipUnless(find_spec("numpy"), "OpenAI Embeddings requires NumPy")
    def test_semantic_result_queue_outage_and_model_switch(self):
        model = FakeEmbedder()
        self.upload("report.pdf", report(), embedder=model)
        index_document(self.state)
        index_pending_vectors(self.state, model)
        with patch.object(model, "encode", side_effect=EmbeddingUnavailable):
            with self.assertRaises(EmbeddingUnavailable):
                index_document_vectors(self.state, model)
            with database(self.state) as db:
                hit, = lookup(db, "Zircongate", embedder=model)["matches"]
                self.assertEqual(hit["attachments"][0]["page"], 32)
        self.assertEqual(index_document_vectors(self.state, model), 32)
        self.assertFalse(index_document_vectors(self.state, model))
        with database(self.state) as db:
            hit, = lookup(db, "закрываем", embedder=model, documents_only=True)["matches"]
            self.assertIn("Zircongate", hit["attachments"][0]["document_excerpt"])
        model.identity = "openai:other"
        rebuild_embedding_index(self.state, model)
        self.assertEqual(index_document_vectors(self.state, model), 32)

    def test_shared_blob_edit_delete_and_isolation(self):
        data = "Версия 1, согласовали инвентаризацию".encode()
        first = self.upload("notes.txt", data)
        second = self.upload("copy.txt", data, name="Другой")
        self.assertEqual(index_document(self.state), 1)
        self.assertFalse(index_document(self.state))
        self.upload("notes.txt", data)
        self.assertFalse(index_document(self.state))
        with database(self.state, writable=True) as db:
            self.assertEqual(len(lookup(db, "инвентаризацию")["matches"]), 2)
            msg = db.execute("SELECT * FROM messages WHERE chat_id=?", (first,)).fetchone()
            changed = {**json.loads(msg["record"]), "attachments": [], "text": "Исправлено"}
            write_message(db, msg["id"], changed)
            reindex(db, [(msg["id"], changed)], None)
            self.assertEqual([x["chat"] for x in lookup(db, "инвентаризацию")["matches"]], ["Другой"])
            db.execute("UPDATE messages SET active=0 WHERE chat_id=?", (second,))
            self.assertFalse(lookup(db, "инвентаризацию")["matches"])
        ArchiveHub().delete_chat(self.state, second)
        with database(self.state) as db:
            for table in ("document_terms", "documents", "document_parts", "document_links"):
                self.assertFalse(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        with database(self.state.parent / "other", writable=True) as db:
            self.assertFalse(lookup(db, "инвентаризацию")["matches"])

    def test_delete_while_parsing_cannot_recreate_document(self):
        chat = self.upload("sample.md", b"confidential")

        def remove(*_, **kwargs):
            ArchiveHub().delete_chat(self.state, chat)
            return {"status": "indexed", "pages": ["confidential"]}

        with patch("document_index.extract_document", side_effect=remove):
            self.assertEqual(index_document(self.state), 0)
        with database(self.state) as db:
            self.assertFalse(lookup(db, "confidential")["matches"])

    def test_ocr_checkpoint_keeps_page_numbers_and_offsets_across_restarts(self):
        self.upload("scan.pdf", b"fixture")
        batches = [{"status": "pending_ocr"},
                   {"pages": ["Первый лист", "", "Чертёж"], "more": True, "ocr_pages": 2, "status": "indexed"},
                   {"pages": ["Финальная резолюция"], "status": "indexed", "ocr_pages": 1}]
        with patch("document_index.extract_document", side_effect=batches) as read:
            self.assertTrue(index_document(self.state))
            self.assertTrue(index_document(self.state))
            with database(self.state) as db:
                hit, = lookup(db, "Чертёж")["matches"]
                self.assertEqual(hit["attachments"][0]["page"], 3)
                self.assertEqual(hit["attachments"][0]["index_status"], "pending_ocr")
            self.assertTrue(index_document(self.state))
            self.assertEqual(read.call_args.kwargs["page_start"], 3)
            self.assertFalse(index_document(self.state))
        with database(self.state) as db:
            hit, = lookup(db, "резолюция")["matches"]
            item, = hit["attachments"]
            self.assertEqual(item["page"], 4)
            digest = db.execute("SELECT digest FROM documents").fetchone()[0]
            text = indexed_text(db, digest, item["document_offset"])
            self.assertEqual(text["text"], "Финальная резолюция")
            self.assertEqual(text["ocr_pages"], 3)
            self.assertFalse(text["truncated"])

    def test_pdf_inside_zip_attachment(self):
        out = io.BytesIO()
        with ZipFile(out, "w") as archive:
            archive.writestr("../notes.pdf", report())
            archive.writestr("ignore.bin", b"nothing")
        self.upload("docs.zip", out.getvalue())
        self.assertTrue(index_document(self.state))
        with database(self.state) as db:
            hit, = lookup(db,"Zircongate")["matches"]
            self.assertIn("notes.pdf · стр. 32", hit["attachments"][0]["document_excerpt"])
            self.assertEqual(hit["attachments"][0]["index_status"], "partial")
        self.assertFalse((self.state.parent / "notes.pdf").exists())

    def test_bad_file_does_not_block_others_and_office(self):
        self.upload("broken.pdf", b"bad")
        out = io.BytesIO()
        with ZipFile(out, "w") as archive:
            archive.writestr("word/document.xml", """
            <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
              <w:p><w:r><w:t>Регламент</w:t></w:r></w:p></w:document>""")
        self.upload("notes.docx", out.getvalue(), "Группа")
        self.assertEqual([index_document(self.state) for _ in range(3)], [1, 1, 0])
        with database(self.state) as db:
            self.assertTrue(lookup(db, "Регламент")["matches"])
            self.assertTrue(lookup(db, "broken")["matches"])
            self.assertEqual(db.execute("SELECT count(*) FROM documents WHERE status='failed'").fetchone()[0], 1)

    @unittest.skipUnless(shutil.which("tesseract") and shutil.which("pdftoppm"), "requires OCR utilities")
    def test_image_pdf_ocr(self):
        # Render the text as a bitmap first so the final PDF has no text layer.
        import subprocess
        from pypdf.generic import NumberObject
        data = subprocess.run(["pdftoppm", "-gray", "-singlefile", "-scale-to", "1800", "-"],
                              input=report(), capture_output=True, check=True).stdout
        _, dimensions, _, pixels = data.split(b"\n", 3)
        w, h = map(int, dimensions.split())
        pdf = PdfWriter()
        page = pdf.add_blank_page(width=w, height=h)
        img = DecodedStreamObject()
        img.set_data(pixels)
        img.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                    NameObject("/Width"): NumberObject(w), NameObject("/Height"): NumberObject(h),
                    NameObject("/ColorSpace"): NameObject("/DeviceGray"), NameObject("/BitsPerComponent"): NumberObject(8)})
        page["/Resources"][NameObject("/XObject")] = DictionaryObject({NameObject("/Im"):pdf._add_object(img.flate_encode())})
        stream = DecodedStreamObject()
        stream.set_data(f"q {w} 0 0 {h} 0 0 cm /Im Do Q".encode())
        page[NameObject("/Contents")] = pdf._add_object(stream)
        path = self.state.parent / "scan.pdf"
        pdf.write(path)
        if shutil.which("prlimit") and shutil.which("pdftotext"):
            self.assertEqual(extract_document(path, "application/pdf", defer_ocr=True)["status"], "pending_ocr")
        result = extract_document(path, "application/pdf")
        self.assertEqual(result["ocr_pages"], 1)
        self.assertIn("meeting", result["pages"][0].lower())
