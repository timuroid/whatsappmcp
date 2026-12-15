"""Per-archive document references, persistent extraction queue and passage index."""

import json
import mimetypes
import re

from attachment_formats import DOCUMENT_TYPES, MAX_DOCUMENT_CHARS
from document_reader import EXTRA_TYPES, MAX_CHARS, extract_document

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    digest TEXT PRIMARY KEY, mime TEXT, size INTEGER,
    status TEXT NOT NULL DEFAULT 'pending', text TEXT NOT NULL DEFAULT '',
    pages INTEGER NOT NULL DEFAULT 0, ocr_pages INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS document_queue ON documents(status, size);
CREATE TABLE IF NOT EXISTS document_links (
    id TEXT NOT NULL REFERENCES messages(id), digest TEXT NOT NULL REFERENCES documents(digest),
    PRIMARY KEY(id, digest)
);
CREATE INDEX IF NOT EXISTS document_sources ON document_links(digest, id);
CREATE TABLE IF NOT EXISTS document_parts (
    part INTEGER PRIMARY KEY AUTOINCREMENT, digest TEXT NOT NULL REFERENCES documents(digest),
    start INTEGER NOT NULL, page INTEGER NOT NULL, embedding BLOB
);
CREATE INDEX IF NOT EXISTS document_offsets ON document_parts(digest, start);
CREATE INDEX IF NOT EXISTS document_pending ON document_parts(part) WHERE embedding IS NULL;
CREATE VIRTUAL TABLE IF NOT EXISTS document_terms USING fts5(body);
CREATE TRIGGER IF NOT EXISTS discard_unlinked_document AFTER DELETE ON document_links
WHEN NOT EXISTS (SELECT 1 FROM document_links WHERE digest=old.digest)
BEGIN
    DELETE FROM document_terms WHERE rowid IN (SELECT part FROM document_parts WHERE digest=old.digest);
    DELETE FROM document_parts WHERE digest=old.digest;
    DELETE FROM documents WHERE digest=old.digest;
END;
"""
ACTIVE = """EXISTS (SELECT 1 FROM document_links l JOIN messages m USING(id)
                    WHERE l.digest=d.digest AND m.active=1 AND m.deleted=0)"""
GENERIC = {None, "", "application/octet-stream", "application/zip"}


def available(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='documents'").fetchone() is not None


def link_documents(db, mid, record):
    current = {}
    for item in record.get("attachments") or []:
        checksum = item.get("digest")
        if (record.get("deleted") or item.get("status") != "downloaded"
                or not isinstance(checksum, str) or not re.fullmatch("[0-9a-f]{64}", checksum)):
            continue
        mime = (item.get("mime") or "").partition(";")[0].strip().lower()
        guessed = mimetypes.guess_type(item.get("filename") or "")[0]
        if guessed in DOCUMENT_TYPES | EXTRA_TYPES and mime not in DOCUMENT_TYPES | EXTRA_TYPES:
            mime = guessed
        if mime in DOCUMENT_TYPES | EXTRA_TYPES | GENERIC:
            current[checksum] = (mime, item.get("size"))
    if not current:
        db.execute("DELETE FROM document_links WHERE id=?", (mid,))
        return
    for checksum, (mime, size) in current.items():
        db.execute("INSERT OR IGNORE INTO documents(digest,mime,size) VALUES(?,?,?)",
                   (checksum, mime, size))
        db.execute("INSERT OR IGNORE INTO document_links VALUES(?,?)", (mid, checksum))
    db.execute("DELETE FROM document_links WHERE id=? AND digest NOT IN (SELECT value FROM json_each(?))",
               (mid, json.dumps(list(current))))


def migrate_documents(db):
    # Rebuild links once for archives created before document search existed.
    if db.execute("SELECT 1 FROM meta WHERE key='document_links_v1'").fetchone():
        return
    db.execute("BEGIN IMMEDIATE")
    if not db.execute("SELECT 1 FROM meta WHERE key='document_links_v1'").fetchone():
        for row in db.execute("""SELECT id,record FROM messages WHERE deleted=0
                                 AND json_array_length(record,'$.attachments')>0"""):
            link_documents(db, row["id"], json.loads(row["record"]))
        db.execute("INSERT INTO meta VALUES('document_links_v1','true')")
    db.commit()


def passages(pages, size=1400, overlap=180):
    offset = 0
    for page, text in enumerate(pages, 1):
        start = 0
        while start < len(text):
            end = min(start + size, len(text))
            if end < len(text):
                cut = max(text.rfind(sep, start + size // 2, end) for sep in (" ", "\n"))
                if cut > start:
                    end = cut
            yield offset + start, page, text[start:end]
            if end == len(text):
                break
            start = end - overlap
        offset += len(text) + 2  # two newlines between pages in documents.text


def index_document(state):
    from archive import attachment_blob, database, get_meta

    if not (state / "archive.sqlite3").is_file():
        return 0
    with database(state) as db:
        ready = available(db) and get_meta(db, "document_links_v1")
    if not ready:
        with database(state, writable=True):
            pass
    with database(state) as db:
        row = db.execute(f"""SELECT digest,mime,status,pages,length(text) AS chars FROM documents d
                             WHERE status IN ('pending','pending_ocr','pending_ocr_partial') AND {ACTIVE}
                             ORDER BY status,size LIMIT 1""").fetchone()
    if not row:
        return 0
    checksum = row["digest"]
    path = attachment_blob(state, {"digest": checksum, "status": "downloaded"})
    # No SQLite transaction or archive import lock while a parser is running.
    result = extract_document(path, row["mime"], defer_ocr=row["status"] == "pending", page_start=row["pages"])
    pages = result.get("pages", [])
    prefix = "\n\n" if row["pages"] and pages else ""
    start_at = row["chars"] + len(prefix)
    status = result["status"]
    if status == "no_text" and row["pages"]:
        status = "indexed"
    if row["status"] == "pending_ocr_partial" or (row["pages"] and status not in ("indexed", "partial")):
        status = "partial"
    if result.get("more"):
        status = "pending_ocr_partial" if status == "partial" else "pending_ocr"
    # Preserve page numbers, including blank pages. The character budget applies to
    # the whole report, not each OCR batch independently.
    left = MAX_CHARS - start_at
    if sum(len(page) + 2 for page in pages) - 2 > left:
        status = "partial"
        for index, page in enumerate(pages):
            if len(page) > left:
                pages = pages[:index] + ([page[:left]] if left > 0 else [])
                break
            left -= len(page) + 2
    new_text = (prefix + "\n\n".join(pages)) if pages else ""
    with database(state, writable=True) as db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute(f"""UPDATE documents AS d
                                 SET status=?,mime=?,text=text||?,pages=pages+?,ocr_pages=ocr_pages+?
                                 WHERE digest=? AND status=? AND pages=? AND {ACTIVE}""",
                             (status, result.get("mime") or row["mime"], new_text, len(pages),
                              result.get("ocr_pages", 0), checksum, row["status"], row["pages"]))
        if not changed.rowcount:
            return 0
        if status in ("indexed", "no_text") and not any(pages):
            db.execute("""UPDATE documents SET status='no_text', text=''
                          WHERE digest=? AND trim(text, char(10))=''""", (checksum,))
        model = get_meta(db, "model")
        options = {"size": 380, "overlap": 60} if model and not model.startswith("openai:") else {}
        for start, page, body in passages(pages, **options):
            part = db.execute("INSERT INTO document_parts(digest,start,page) VALUES(?,?,?)",
                              (checksum, start_at + start, row["pages"] + page)).lastrowid
            db.execute("INSERT INTO document_terms(rowid,body) VALUES(?,?)", (part, body))
    return 1


def index_document_vectors(state, embedder):
    from archive import database, get_meta

    if not embedder or not (state / "archive.sqlite3").is_file():
        return 0
    with database(state) as db:
        if not available(db) or get_meta(db, "model") != embedder.identity:
            return 0
        rows = db.execute(f"""SELECT d.part,t.body FROM document_parts d
                              JOIN document_terms t ON t.rowid=d.part
                              WHERE d.embedding IS NULL AND {ACTIVE} ORDER BY d.part LIMIT 64""").fetchall()
    if not rows:
        return 0
    vectors = embedder.encode([row["body"] for row in rows])
    with database(state, writable=True) as db:
        db.execute("BEGIN IMMEDIATE")
        if get_meta(db, "model") != embedder.identity:
            return 0
        # AUTOINCREMENT prevents an in-flight batch attaching to a reused row after deletion.
        db.executemany("UPDATE document_parts SET embedding=? WHERE part=? AND embedding IS NULL",
                       ((vector.astype("<f4").tobytes(), row["part"])
                        for row, vector in zip(rows, vectors, strict=True)))
    return len(rows)


def indexed_text(db, checksum, offset):
    if not available(db):
        return None
    row = db.execute("""SELECT mime,status,substr(text,?,?) AS excerpt,length(text) AS chars,
                               pages,ocr_pages FROM documents WHERE digest=?""",
                     (offset + 1, MAX_DOCUMENT_CHARS, checksum)).fetchone()
    if not row or (row["status"].startswith("pending") and not row["chars"]):
        return None
    if not row["chars"]:
        raise ValueError(f"No readable text in this document ({row['status']})")
    if offset >= row["chars"]:
        raise ValueError("Offset outside the document")
    end = offset + len(row["excerpt"])
    return {"text": row["excerpt"], "mime": row["mime"], "offset": offset,
            "next_offset": end if end < row["chars"] else None,
            "truncated": end < row["chars"] or row["status"] != "indexed",
            "index_status": row["status"], "pages": row["pages"], "ocr_pages": row["ocr_pages"]}
