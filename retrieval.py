"""Hybrid retrieval with scoped source evidence for the MCP server."""

import json
import os
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import httpx

from document_index import available as documents_available
from archive import export_author_key, export_owner, get_meta, identifier, utc


class EmbeddingUnavailable(RuntimeError):
    pass


class OpenAIEmbedder:
    model = "text-embedding-3-small"
    dimensions = 512
    identity = f"openai:{model}:{dimensions}"
    defer_indexing = True

    def __init__(self, api_key, *, transport=None):
        if not api_key:
            raise ValueError("Для OpenAI Embeddings задайте OPENAI_API_KEY в окружении сервера.")
        self.http = httpx.Client(
            base_url="https://api.openai.com/v1/",
            headers={"Authorization": f"Bearer {api_key}"}, timeout=12, transport=transport,
        )

    def encode(self, texts):
        import numpy as np

        vectors = []
        for start in range(0, len(texts), 64):
            batch = texts[start:start + 64]
            try:
                response = self.http.post("embeddings", json={
                    "model": self.model, "dimensions": self.dimensions, "input": batch,
                })
                response.raise_for_status()
                rows = sorted(response.json()["data"], key=lambda row: row["index"])
                if [row["index"] for row in rows] != list(range(len(batch))):
                    raise ValueError("Unexpected embedding indexes")
                encoded = np.asarray([row["embedding"] for row in rows], dtype=np.float32)
                if encoded.shape != (len(batch), self.dimensions) or not np.isfinite(encoded).all():
                    raise ValueError("Unexpected embedding shape")
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                raise EmbeddingUnavailable("Не удалось получить эмбеддинги OpenAI.") from exc
            vectors.extend(encoded)
        return vectors


class Embedder:
    def __init__(self, path):
        from sentence_transformers import SentenceTransformer

        path = Path(path).expanduser().resolve(strict=True)
        self.identity = str(path)
        self.model = SentenceTransformer(str(path), device="cpu", local_files_only=True,
                                         trust_remote_code=False)

    def encode(self, texts):
        return self.model.encode(texts, normalize_embeddings=True, show_progress_bar=False)


@lru_cache(maxsize=1)
def configured_embedder():
    if os.environ.get("WA_HISTORY_EMBED_PROVIDER") == "openai":
        return OpenAIEmbedder(os.environ.get("OPENAI_API_KEY", "").strip())
    model = os.environ.get("WA_HISTORY_EMBED_MODEL")
    return Embedder(model) if model else None


def message_location(record, *, outgoing=False):
    return {
        "chat": record["chat"] or "Чат без названия",
        "author": record["author"] or ("Владелец аккаунта" if outgoing or record["from_me"] else None),
        "timestamp": record["timestamp"],
    }


def cite(db, row, query="", *, full=False, phone_owner="", passage=None):
    record = json.loads(row["record"])
    text = record.get("text") or record.get("caption") or ""
    source = record.get("source", "wamvp")
    outgoing = bool(record["from_me"]) or (
        source == "phone_export" and bool(phone_owner) and export_author_key(record["author"]) == phone_owner
    )
    attachments = []
    items = record["attachments"]
    if not full and passage:
        items = sorted(items, key=lambda item: item.get("digest") != passage["digest"])
    for item in items if full else items[:3]:
        entry = {key: value for key, value in item.items() if key != "digest"}
        transcript = db.execute("SELECT text FROM transcripts WHERE digest=?",
                                (item.get("digest"),)).fetchone()
        if transcript:
            entry["transcript_excerpt"] = transcript["text"] if full else excerpt(transcript["text"], query, 500)
        if passage and item.get("digest") == passage["digest"]:
            entry.update(document_excerpt=passage["body"], document_offset=passage["start"],
                         index_status=passage["status"])
            if passage["mime"] == "application/pdf":
                entry["page"] = passage["page"]
        attachments.append(entry)
    return {
        "id": row["id"],
        **message_location(record, outgoing=outgoing),
        **({"from_me": outgoing} if full else {}),
        "source": source,
        "text": text if full else excerpt(text, query, 1200),
        "edited": bool(record["edited"]),
        "reply_to_id": identifier(row["chat_id"], record["reply_to"]) if record["reply_to"] else None,
        "attachments": attachments,
    }


def terms(query):
    return re.findall(r"[^\W_]+", query.casefold())[:30]


def excerpt(text, query, limit):
    if len(text) <= limit:
        return text
    folded = text.casefold()
    positions = [offset for word in terms(query) if (offset := folded.find(word)) >= 0]
    start = min(max(0, min(positions, default=0) - 100), len(text) - limit)
    return ("…" if start else "") + text[start:start + limit] + ("…" if start + limit < len(text) else "")


def scope(chat, after, before):
    where = ["m.active=1", "m.deleted=0"]
    args = []
    if chat:
        # SQLite lower() only handles ASCII, so apply Unicode casefold in Python.
        where.append("instr(casefold(COALESCE(json_extract(m.record, '$.chat'), '')), ?) > 0")
        args.append(chat.casefold())
    if after:
        where.append("m.timestamp >= ?")
        args.append(utc(after))
    if before:
        where.append("m.timestamp < ?")
        args.append(utc(before))
    return " AND ".join(where), args


def passage_at(db, part):
    if part is not None:
        return db.execute("""SELECT p.digest,p.start,p.page,t.body,d.mime,d.status FROM document_parts p
                             JOIN document_terms t ON t.rowid=p.part JOIN documents d USING(digest)
                             WHERE p.part=?""", (part,)).fetchone()


def document_hits(db, match, where, args, size):
    rows = db.execute("""SELECT m.id,p.part FROM document_terms
                         JOIN document_parts p ON p.part=document_terms.rowid
                         JOIN document_links l ON l.digest=p.digest JOIN messages m ON m.id=l.id
                         WHERE document_terms MATCH ? AND """ + where + " ORDER BY rank",
                      [match, *args])
    hits = {}
    for row in rows:
        hits.setdefault(row["id"], row["part"])
        if len(hits) >= size:
            break
    return hits


def vector_hits(db, query, embedder, where, args, size, *, documents_only=False):
    import numpy as np

    sources = []
    if not documents_only:
        sources.append("SELECT m.id,v.embedding,NULL AS part FROM vectors v JOIN messages m USING(id) WHERE " + where)
    if documents_available(db):
        sources.append("""SELECT m.id,p.embedding,p.part FROM document_parts p
                          JOIN document_links l ON l.digest=p.digest JOIN messages m ON m.id=l.id
                          WHERE p.embedding IS NOT NULL AND """ + where)
    if not sources:
        return None
    rows = db.execute(" UNION ALL ".join(sources), args * len(sources))
    batch = rows.fetchmany(512)
    if not batch:
        return None
    vector = embedder.encode([query])[0]
    best = {}
    while batch:
        matrix = np.stack([np.frombuffer(row["embedding"], dtype="<f4") for row in batch])
        for row, similarity in zip(batch, matrix @ vector, strict=True):
            mid = row["id"]
            if similarity >= 0.38 and (mid not in best or similarity > best[mid][0]):
                best[mid] = (float(similarity), row["part"])
        batch = rows.fetchmany(512)
    return {mid: best[mid][1] for mid in sorted(best, key=lambda mid: (-best[mid][0], mid))[:size]}


def lookup(db, query, *, chat=None, after=None, before=None, limit=8, embedder=None, documents_only=False):
    query = query.strip()
    if not query or len(query) > 900 or not 1 <= limit <= 15:
        raise ValueError("Expected a query of 1–900 characters and a limit of 1–15")
    if after and before and utc(after) >= utc(before):
        raise ValueError("The end of the date interval must be after its start")
    model = get_meta(db, "model")
    if embedder and model not in (None, embedder.identity):
        raise ValueError("Use the same embedding model as in the existing index")
    where, args = scope(chat, after, before)
    words = list(dict.fromkeys(terms(query)))
    candidates = []
    passages = {}
    pool = limit * 4
    if words:
        match = " OR ".join(f'"{word}"' for word in words)
        if not documents_only:
            rows = db.execute(
                "SELECT m.id FROM terms JOIN messages m ON terms.rowid=m.rowid "
                "WHERE terms MATCH ? AND " + where + " ORDER BY bm25(terms), m.id LIMIT ?",
                [match, *args, pool],
            )
            candidates.append([row["id"] for row in rows])
        if documents_available(db):
            passages = document_hits(db, match, where, args, pool)
            candidates.append(list(passages))
    semantic = None
    if model and embedder:
        try:
            semantic = vector_hits(db, query, embedder, where, args, pool, documents_only=documents_only)
        except EmbeddingUnavailable:
            pass
        if semantic is not None:
            candidates.append(list(semantic))
            for mid, part in semantic.items():
                if part is not None:
                    passages.setdefault(mid, part)
    scores = defaultdict(float)
    for matches in candidates:
        for rank, mid in enumerate(matches, 1):
            scores[mid] += 1 / (60 + rank)
    ordered = sorted(scores, key=lambda mid: (-scores[mid], mid))[:limit]
    return {
        "mode": "hybrid" if semantic is not None else "keyword",
        "snapshot_at": get_meta(db, "sync_at"),
        "matches": [
            cite(db, db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone(), query,
                 passage=passage_at(db, passages.get(mid)))
            for mid in ordered
        ],
    }


class AmbiguousMessage(ValueError):
    pass


def message_at(db, *, chat, timestamp, author=None, filename=None):
    if not chat or not timestamp:
        raise ValueError("Provide the exact chat and timestamp from a search result")
    candidates = db.execute("""
        SELECT * FROM messages
        WHERE timestamp=? AND active=1 AND deleted=0
            AND COALESCE(NULLIF(json_extract(record, '$.chat'), ''), 'Чат без названия')=?
    """, (utc(timestamp), chat))
    match = None
    for candidate in candidates:
        record = json.loads(candidate["record"])
        if author is not None and message_location(record)["author"] != author:
            continue
        if filename is not None and not any(item.get("filename") == filename for item in record["attachments"]):
            continue
        if match is not None:
            raise AmbiguousMessage("More than one message matches the source details")
        match = candidate
    return match


def context(db, message_id, neighbors, *, chat=None, timestamp=None, author=None):
    if not 0 <= neighbors <= 5:
        raise ValueError("Expected 0–5 neighbors")
    empty = {"message": None, "before": [], "after": []}
    if message_id is None:
        try:
            center = message_at(db, chat=chat, timestamp=timestamp, author=author)
        except AmbiguousMessage:
            return {**empty, "ambiguous": True}
    else:
        if not re.fullmatch(r"[0-9a-f]{64}", message_id):
            raise ValueError("Invalid message ID")
        center = db.execute("SELECT * FROM messages WHERE id=? AND active=1 AND deleted=0",
                            (message_id,)).fetchone()
    if not center:
        return empty
    args = (center["chat_id"], center["timestamp"], center["id"], neighbors)
    base = "SELECT * FROM messages WHERE active=1 AND deleted=0 AND chat_id=?"
    before = db.execute(base + " AND (timestamp,id)<(?,?) ORDER BY timestamp DESC,id DESC LIMIT ?", args)
    after = db.execute(base + " AND (timestamp,id)>(?,?) ORDER BY timestamp,id LIMIT ?", args)
    return {
        "message": cite(db, center),
        "before": [cite(db, row) for row in reversed(before.fetchall())],
        "after": [cite(db, row) for row in after],
    }


def history_page(db, chat_id, *, before="", query="", size=40):
    filters, args = scope(None, None, None)
    filters += " AND m.chat_id=?"
    args.append(chat_id)
    source = "messages m"
    hits = {}
    if before:
        cursor = db.execute("SELECT timestamp FROM messages WHERE id=? AND chat_id=?", (before, chat_id)).fetchone()
        if not cursor:
            raise ValueError("Этот участок истории изменился. Откройте чат заново.")
        filters += " AND (m.timestamp,m.id)<(?,?)"
        args.extend((cursor["timestamp"], before))
    if query:
        words = list(dict.fromkeys(terms(query)))
        if not words:
            return {"messages": [], "next": None}
        match = " OR ".join(f'"{word}"' for word in words)
        filters += " AND (m.rowid IN (SELECT rowid FROM terms WHERE terms MATCH ?)"
        args.append(match)
        if documents_available(db):
            filters += """ OR m.id IN (SELECT l.id FROM document_terms
                          JOIN document_parts p ON p.part=document_terms.rowid
                          JOIN document_links l USING(digest) WHERE document_terms MATCH ?)"""
            args.append(match)
        filters += ")"
    rows = db.execute(
        f"SELECT m.* FROM {source} WHERE {filters} ORDER BY m.timestamp DESC,m.id DESC LIMIT ?",
        [*args, size + 1],
    ).fetchall()
    phone_owner = export_owner(db, chat_id)
    if query and rows and documents_available(db):
        hits = document_hits(db, match, "m.id IN (SELECT value FROM json_each(?))",
                             [json.dumps([row["id"] for row in rows[:size]])], size)
    return {"messages": [cite(db, row, full=True, phone_owner=phone_owner,
                              passage=passage_at(db, hits.get(row["id"]))) for row in rows[:size]],
            "next": rows[size - 1]["id"] if len(rows) > size else None}


def coverage(db):
    counts = defaultdict(dict)
    if documents_available(db):
        for row in db.execute("""SELECT m.chat_id,d.status,count(DISTINCT d.digest) AS n
                                 FROM document_links l JOIN messages m USING(id)
                                 JOIN documents d USING(digest)
                                 WHERE m.active=1 AND m.deleted=0 GROUP BY m.chat_id,d.status"""):
            counts[row["chat_id"]][row["status"]] = row["n"]
    return {
        "snapshot_at": get_meta(db, "sync_at"),
        "source_sync_ok": get_meta(db, "source_sync_ok"),
        "requested_from": get_meta(db, "requested_from"),
        "history_limit": "Only messages present in the WhatsApp export. Missing records do not prove absence.",
        "chats": [{key: value for key, value in dict(row).items() if key != "chat_id"}
                  | {"documents": counts[row["chat_id"]]} for row in db.execute("""
            SELECT chat_id, json_extract(record, '$.chat') AS chat, MIN(timestamp) AS first_message_at,
                   MAX(timestamp) AS last_message_at, COUNT(*) AS messages
            FROM messages WHERE active=1 AND deleted=0 GROUP BY chat_id
            ORDER BY chat LIMIT 100
        """)],
    }
