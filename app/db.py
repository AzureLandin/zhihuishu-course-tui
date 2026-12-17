from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from app.config import DB_PATH
from app.knowledge import fts_expression, normalize_option_text, option_text, query_terms, tokenize_for_fts

_WS_RE = re.compile(r"\s+")


def utc_now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_text(text: str) -> str:
    return _WS_RE.sub(" ", (text or "").strip()).lower()


def compute_question_fingerprint(
    q_type: str,
    stem: str,
    options: Sequence[Any] | None = None,
) -> str:
    norm_type = normalize_text(q_type)
    norm_stem = normalize_text(stem)
    opt_texts: List[str] = []
    for opt in options or []:
        if isinstance(opt, dict):
            opt_texts.append(normalize_text(str(opt.get("text", ""))))
        else:
            opt_texts.append(normalize_text(str(opt)))
    # Sort option texts so shuffled A/B/C/D order produces the same fingerprint
    opt_texts.sort()
    payload = f"{norm_type}||{norm_stem}||{'|'.join(opt_texts)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def make_leaf_key(module: str, unit: str, title: str, index: int) -> str:
    return f"{module.strip()}||{unit.strip()}||{title.strip()}||{int(index)}"


class Database:
    """Thread-safe SQLite storage for question bank, course progress, quiz attempts, and logs."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS questions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT UNIQUE NOT NULL,
                    course_key TEXT NOT NULL DEFAULT '',
                    node_name TEXT NOT NULL DEFAULT '',
                    q_type TEXT NOT NULL,
                    stem TEXT NOT NULL,
                    options_json TEXT NOT NULL DEFAULT '[]',
                    answer_json TEXT NOT NULL,
                    answer_texts_json TEXT NOT NULL DEFAULT '[]',
                    explanation TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'manual',
                    verified INTEGER NOT NULL DEFAULT 0,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_questions_course ON questions(course_key);
                CREATE INDEX IF NOT EXISTS idx_questions_verified ON questions(verified);

                CREATE TABLE IF NOT EXISTS course_progress (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    course_key TEXT NOT NULL,
                    leaf_key TEXT NOT NULL,
                    module_name TEXT NOT NULL DEFAULT '',
                    unit_name TEXT NOT NULL DEFAULT '',
                    leaf_title TEXT NOT NULL,
                    leaf_index INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    mastery_pct REAL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(course_key, leaf_key)
                );
                CREATE INDEX IF NOT EXISTS idx_progress_course ON course_progress(course_key);

                CREATE TABLE IF NOT EXISTS quiz_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    course_key TEXT NOT NULL DEFAULT '',
                    node_name TEXT NOT NULL DEFAULT '',
                    quiz_url TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'single',
                    total_questions INTEGER NOT NULL DEFAULT 0,
                    bank_hits INTEGER NOT NULL DEFAULT 0,
                    ai_solved INTEGER NOT NULL DEFAULT 0,
                    score_pct REAL,
                    correct_count INTEGER,
                    harvested_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'running',
                    created_at TEXT NOT NULL,
                    finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS run_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    level TEXT NOT NULL,
                    module TEXT NOT NULL,
                    message TEXT NOT NULL
                );
                """
            )
            # Optional schema work cannot prevent the original question bank from opening.
            self.fts5_available = False
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS question_wrong_attempts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        fingerprint TEXT NOT NULL,
                        q_type TEXT NOT NULL DEFAULT '',
                        wrong_answer_texts_json TEXT NOT NULL DEFAULT '[]',
                        course_key TEXT NOT NULL DEFAULT '',
                        node_name TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_wrong_fp ON question_wrong_attempts(fingerprint);

                    CREATE TABLE IF NOT EXISTS knowledge_docs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        title TEXT NOT NULL,
                        subject TEXT NOT NULL DEFAULT 'general',
                        course_key TEXT NOT NULL DEFAULT '',
                        file_format TEXT NOT NULL DEFAULT 'txt',
                        content_hash TEXT NOT NULL DEFAULT '',
                        chunk_count INTEGER NOT NULL DEFAULT 0,
                        char_count INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_kdocs_subject ON knowledge_docs(subject);

                    CREATE TABLE IF NOT EXISTS knowledge_chunks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        doc_id INTEGER NOT NULL REFERENCES knowledge_docs(id) ON DELETE CASCADE,
                        chunk_index INTEGER NOT NULL DEFAULT 0,
                        subject TEXT NOT NULL DEFAULT 'general',
                        course_key TEXT NOT NULL DEFAULT '',
                        heading TEXT NOT NULL DEFAULT '',
                        content TEXT NOT NULL,
                        search_tokens TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_kchunks_doc ON knowledge_chunks(doc_id);
                    CREATE INDEX IF NOT EXISTS idx_kchunks_subject ON knowledge_chunks(subject);
                    """
                )
                self._init_fts(conn)
            except sqlite3.DatabaseError:
                self.fts5_available = False

    def _init_fts(self, conn: sqlite3.Connection) -> None:
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS questions_fts USING fts5(
                    question_id UNINDEXED, course_key UNINDEXED, search_tokens, tokenize='unicode61'
                )
            """)
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_chunks_fts USING fts5(
                    chunk_id UNINDEXED, doc_id UNINDEXED, subject UNINDEXED, search_tokens, tokenize='unicode61'
                )
            """)
            # Also repair partial indexes after writes made without FTS5.
            conn.execute("""
                DELETE FROM questions_fts WHERE rowid NOT IN (SELECT id FROM questions WHERE verified = 1)
            """)
            for row in conn.execute("""
                SELECT q.* FROM questions q LEFT JOIN questions_fts f ON f.rowid = q.id
                WHERE q.verified = 1 AND f.rowid IS NULL
            """).fetchall():
                self._add_question_index(conn, row)
            conn.execute("""
                DELETE FROM knowledge_chunks_fts WHERE rowid NOT IN (SELECT id FROM knowledge_chunks)
            """)
            conn.execute("""
                INSERT INTO knowledge_chunks_fts(rowid, chunk_id, doc_id, subject, search_tokens)
                SELECT c.id, c.id, c.doc_id, c.subject, c.search_tokens FROM knowledge_chunks c
                LEFT JOIN knowledge_chunks_fts f ON f.rowid = c.id WHERE f.rowid IS NULL
            """)
        except sqlite3.DatabaseError:
            conn.rollback()
        else:
            self.fts5_available = True

    @staticmethod
    def _question_tokens(row: sqlite3.Row) -> str:
        try:
            options = json.loads(row["options_json"] or "[]")
        except json.JSONDecodeError:
            options = []
        if not isinstance(options, list):
            options = []
        return tokenize_for_fts(" ".join([row["stem"], *(option_text(option) for option in options)]))

    @classmethod
    def _add_question_index(cls, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        conn.execute("""
            INSERT INTO questions_fts(rowid, question_id, course_key, search_tokens) VALUES (?, ?, ?, ?)
        """, (row["id"], row["id"], row["course_key"], cls._question_tokens(row)))

    @contextmanager
    def _optional_fts_write(self, conn: sqlite3.Connection):
        # Keep the authoritative table and the auxiliary index independently usable.
        conn.execute("SAVEPOINT knowledge_fts_write")
        try:
            yield
        except sqlite3.DatabaseError:
            conn.execute("ROLLBACK TO knowledge_fts_write")
            self.fts5_available = False
        finally:
            conn.execute("RELEASE knowledge_fts_write")

    def _sync_question_index(self, conn, question_id: int, *, verified: bool, fingerprint: str) -> None:
        if verified:
            try:
                conn.execute("DELETE FROM question_wrong_attempts WHERE fingerprint = ?", (fingerprint,))
            except sqlite3.DatabaseError:
                pass
        if self.fts5_available:
            with self._optional_fts_write(conn):
                conn.execute("DELETE FROM questions_fts WHERE rowid = ?", (question_id,))
                if verified:
                    row = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
                    self._add_question_index(conn, row)

    # ------------------------------ Questions ------------------------------
    def upsert_question(
        self,
        *,
        q_type: str,
        stem: str,
        options: Sequence[Any],
        answers: Sequence[str],
        answer_texts: Sequence[str] | None = None,
        explanation: str = "",
        source: str = "manual",
        verified: bool = False,
        course_key: str = "",
        node_name: str = "",
        fingerprint: str | None = None,
    ) -> int:
        fp = fingerprint or compute_question_fingerprint(q_type, stem, options)
        now = utc_now_str()
        opt_json = json.dumps(list(options), ensure_ascii=False)
        ans_json = json.dumps(list(answers), ensure_ascii=False)
        ans_texts_json = json.dumps(list(answer_texts or []), ensure_ascii=False)
        ver_int = 1 if verified else 0

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, verified FROM questions WHERE fingerprint = ?", (fp,)
            ).fetchone()
            if existing:
                # Never overwrite a verified official answer with an unverified AI guess
                if existing["verified"] == 1 and ver_int == 0:
                    return int(existing["id"])
                conn.execute(
                    """
                    UPDATE questions
                    SET course_key = COALESCE(NULLIF(?, ''), course_key),
                        node_name = COALESCE(NULLIF(?, ''), node_name),
                        options_json = ?,
                        answer_json = ?,
                        answer_texts_json = ?,
                        explanation = COALESCE(NULLIF(?, ''), explanation),
                        source = ?,
                        verified = MAX(verified, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        course_key,
                        node_name,
                        opt_json,
                        ans_json,
                        ans_texts_json,
                        explanation,
                        source,
                        ver_int,
                        now,
                        existing["id"],
                    ),
                )
                question_id = int(existing["id"])
                self._sync_question_index(conn, question_id, verified=verified, fingerprint=fp)
                return question_id

            cur = conn.execute(
                """
                INSERT INTO questions (
                    fingerprint, course_key, node_name, q_type, stem,
                    options_json, answer_json, answer_texts_json,
                    explanation, source, verified, hit_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    fp,
                    course_key,
                    node_name,
                    q_type,
                    stem,
                    opt_json,
                    ans_json,
                    ans_texts_json,
                    explanation,
                    source,
                    ver_int,
                    now,
                    now,
                ),
            )
            question_id = int(cur.lastrowid)
            self._sync_question_index(conn, question_id, verified=verified, fingerprint=fp)
            return question_id

    def find_question(
        self,
        *,
        q_type: str,
        stem: str,
        options: Sequence[Any] | None = None,
        verified_only: bool = True,
        increment_hit: bool = True,
    ) -> Optional[Dict[str, Any]]:
        fp = compute_question_fingerprint(q_type, stem, options)
        with self._lock, self._connect() as conn:
            sql = "SELECT * FROM questions WHERE fingerprint = ?"
            params: Tuple[Any, ...] = (fp,)
            if verified_only:
                sql += " AND verified = 1"
            row = conn.execute(sql, params).fetchone()
            if not row:
                return None
            if increment_hit:
                conn.execute(
                    "UPDATE questions SET hit_count = hit_count + 1, updated_at = ? WHERE id = ?",
                    (utc_now_str(), row["id"]),
                )
            return self._row_to_question(row)

    def list_questions(
        self,
        *,
        q: str = "",
        verified_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[Dict[str, Any]], int]:
        where: List[str] = []
        params: List[Any] = []
        if verified_only:
            where.append("verified = 1")
        if q.strip():
            like = f"%{q.strip()}%"
            where.append("(stem LIKE ? OR node_name LIKE ? OR explanation LIKE ?)")
            params.extend([like, like, like])
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._lock, self._connect() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM questions {clause}", params).fetchone()[0]
            )
            rows = conn.execute(
                f"SELECT * FROM questions {clause} ORDER BY verified DESC, updated_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return [self._row_to_question(r) for r in rows], total

    def delete_question(self, qid: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM questions WHERE id = ?", (qid,))
            if self.fts5_available:
                with self._optional_fts_write(conn):
                    conn.execute("DELETE FROM questions_fts WHERE rowid = ?", (qid,))
            return cur.rowcount > 0

    def bank_stats(self) -> Dict[str, int]:
        with self._lock, self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0])
            verified = int(
                conn.execute("SELECT COUNT(*) FROM questions WHERE verified = 1").fetchone()[0]
            )
        return {"total": total, "verified": verified, "unverified": total - verified}

    @staticmethod
    def _row_to_question(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": int(row["id"]),
            "fingerprint": row["fingerprint"],
            "course_key": row["course_key"],
            "node_name": row["node_name"],
            "q_type": row["q_type"],
            "stem": row["stem"],
            "options": json.loads(row["options_json"] or "[]"),
            "answers": json.loads(row["answer_json"] or "[]"),
            "answer_texts": json.loads(row["answer_texts_json"] or "[]"),
            "explanation": row["explanation"],
            "source": row["source"],
            "verified": bool(row["verified"]),
            "hit_count": int(row["hit_count"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ----------------------------- Knowledge -----------------------------
    def record_wrong_attempt(
        self, *, q_type: str, stem: str, options=None, wrong_answer_texts: Sequence[str],
        course_key: str = "", node_name: str = "",
    ) -> int:
        texts = {}
        for value in wrong_answer_texts:
            key = normalize_option_text(value)
            if key:
                texts.setdefault(key, value.strip())
        if not texts:
            return 0
        fp = compute_question_fingerprint(q_type, stem, options)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM questions WHERE fingerprint = ? AND verified = 1", (fp,)).fetchone():
                return 0
            rows = conn.execute("""
                SELECT id, wrong_answer_texts_json FROM question_wrong_attempts
                WHERE fingerprint = ? ORDER BY id DESC
            """, (fp,))
            for row in rows:
                if texts.keys() == {normalize_option_text(value) for value in json.loads(row[1])}:
                    return int(row[0])
            cur = conn.execute("""
                INSERT INTO question_wrong_attempts
                    (fingerprint, q_type, wrong_answer_texts_json, course_key, node_name, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (fp, q_type, json.dumps(list(texts.values()), ensure_ascii=False), course_key, node_name, utc_now_str()))
            conn.execute("""
                DELETE FROM question_wrong_attempts WHERE fingerprint = ? AND id NOT IN (
                    SELECT id FROM question_wrong_attempts WHERE fingerprint = ? ORDER BY id DESC LIMIT 10
                )
            """, (fp, fp))
            return int(cur.lastrowid)

    def get_wrong_attempts(self, *, q_type: str, stem: str, options=None, limit: int = 6) -> List[List[str]]:
        fp = compute_question_fingerprint(q_type, stem, options)
        with self._lock, self._connect() as conn:
            rows = conn.execute("""
                SELECT wrong_answer_texts_json FROM question_wrong_attempts
                WHERE fingerprint = ? ORDER BY id DESC LIMIT ?
            """, (fp, max(0, min(10, limit))))
            return [json.loads(row[0]) for row in rows]

    def clear_wrong_attempts(self, *, q_type: str, stem: str, options=None) -> int:
        fp = compute_question_fingerprint(q_type, stem, options)
        with self._lock, self._connect() as conn:
            return conn.execute("DELETE FROM question_wrong_attempts WHERE fingerprint = ?", (fp,)).rowcount

    def _remove_document_index(self, conn: sqlite3.Connection, doc_id: int) -> None:
        if self.fts5_available:
            with self._optional_fts_write(conn):
                conn.execute("""
                    DELETE FROM knowledge_chunks_fts WHERE rowid IN (
                        SELECT id FROM knowledge_chunks WHERE doc_id = ?
                    )
                """, (doc_id,))

    def upsert_knowledge_doc(
        self, *, title: str, subject: str, course_key: str, file_format: str,
        content_hash: str, chunks: Sequence[Dict[str, str]],
    ) -> Dict[str, Any]:
        now = utc_now_str()
        metadata = (course_key, file_format, content_hash, len(chunks),
                    sum(len(chunk["content"]) for chunk in chunks), now)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id FROM knowledge_docs WHERE title = ? AND subject = ?", (title, subject)
            ).fetchone()
            if existing:
                doc_id = int(existing["id"])
                self._remove_document_index(conn, doc_id)
                conn.execute("DELETE FROM knowledge_chunks WHERE doc_id = ?", (doc_id,))
                conn.execute("""
                    UPDATE knowledge_docs SET course_key = ?, file_format = ?, content_hash = ?,
                        chunk_count = ?, char_count = ?, updated_at = ? WHERE id = ?
                """, (*metadata, doc_id))
            else:
                cur = conn.execute("""
                    INSERT INTO knowledge_docs (title, subject, course_key, file_format, content_hash,
                        chunk_count, char_count, updated_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (title, subject, *metadata, now))
                doc_id = int(cur.lastrowid)
            for index, chunk in enumerate(chunks):
                heading, content = chunk.get("heading", ""), chunk["content"]
                tokens = chunk.get("search_tokens") or tokenize_for_fts(f"{heading}\n{content}")
                conn.execute("""
                    INSERT INTO knowledge_chunks
                        (doc_id, chunk_index, subject, course_key, heading, content, search_tokens)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (doc_id, index, subject, course_key, heading, content, tokens))
            if self.fts5_available:
                with self._optional_fts_write(conn):
                    conn.execute("""
                        INSERT INTO knowledge_chunks_fts(rowid, chunk_id, doc_id, subject, search_tokens)
                        SELECT id, id, doc_id, subject, search_tokens FROM knowledge_chunks WHERE doc_id = ?
                    """, (doc_id,))
            return dict(conn.execute("SELECT * FROM knowledge_docs WHERE id = ?", (doc_id,)).fetchone())

    def list_knowledge_docs(
        self, *, q: str = "", subject: str = "", limit: int = 50, offset: int = 0,
    ) -> Tuple[List[Dict[str, Any]], int]:
        filters, params = [], []
        if q.strip():
            filters.append("instr(lower(title), lower(?)) > 0")
            params.append(q.strip())
        if subject:
            filters.append("subject = ?")
            params.append(subject)
        where = f"WHERE {' AND '.join(filters)}" if filters else ""
        with self._lock, self._connect() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM knowledge_docs {where}", params).fetchone()[0]
            items = conn.execute(f"""
                SELECT * FROM knowledge_docs {where} ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?
            """, [*params, limit, offset])
            return [dict(row) for row in items], int(total)

    def delete_knowledge_doc(self, doc_id: int) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._remove_document_index(conn, doc_id)
            return conn.execute("DELETE FROM knowledge_docs WHERE id = ?", (doc_id,)).rowcount > 0

    def clear_knowledge_docs(self, subject: str = "") -> int:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            clause, params = ("WHERE subject = ?", (subject,)) if subject else ("", ())
            if self.fts5_available:
                with self._optional_fts_write(conn):
                    conn.execute(f"""
                        DELETE FROM knowledge_chunks_fts WHERE rowid IN (
                            SELECT id FROM knowledge_chunks {clause}
                        )
                    """, params)
            return conn.execute(f"DELETE FROM knowledge_docs {clause}", params).rowcount

    def knowledge_stats(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            counts = list(conn.execute("""
                SELECT subject, COUNT(*) AS doc_count, SUM(chunk_count) AS chunk_count
                FROM knowledge_docs GROUP BY subject ORDER BY subject
            """))
            wrong_count = conn.execute("SELECT COUNT(*) FROM question_wrong_attempts").fetchone()[0]
            return {
                "doc_count": sum(row["doc_count"] for row in counts),
                "chunk_count": sum(row["chunk_count"] for row in counts),
                "wrong_attempt_count": int(wrong_count),
                "fts5_available": self.fts5_available,
                "by_subject": {row["subject"]: {"doc_count": row["doc_count"], "chunk_count": row["chunk_count"]}
                               for row in counts},
            }

    @staticmethod
    def _rank_knowledge(rows, terms, limit, get_tokens, bonus, convert, *, document=False) -> list:
        def weight(term):
            if term.isdecimal():
                return 0.2
            return 2.0 if term.isascii() or len(term) > 2 else 1.0

        weights = {term: weight(term) for term in terms}
        total = sum(weights.values())
        scored = []
        for rank, row in enumerate(rows):
            matched = weights.keys() & set(get_tokens(row).split())
            informative = {term for term in matched if not term.isdecimal()}
            score = sum(weights[term] for term in matched) / total
            strong = any(weights[term] >= 2 for term in informative)
            if len(informative) < 2 and not (informative and (strong or (document and len(terms) == 1))):
                continue
            if score < (0.06 if document else 0.11):
                continue
            # Course and subject boost only candidates with matching content.
            scored.append((score + bonus(row), -rank, row))
        scored.sort(reverse=True)
        return [convert(row) for _, _, row in scored[:limit]]

    def search_similar_verified_questions(
        self, *, query_tokens: Sequence[str], exclude_fingerprint: str = "", course_key: str = "",
        limit: int = 3,
    ) -> List[Dict[str, Any]]:
        terms = query_terms(query_tokens)
        if not terms or limit <= 0:
            return []
        with self._lock, self._connect() as conn:
            rows = None
            if self.fts5_available:
                try:
                    rows = conn.execute("""
                        SELECT q.* FROM questions_fts JOIN questions q ON q.id = questions_fts.rowid
                        WHERE questions_fts MATCH ? AND q.verified = 1 AND q.fingerprint != ?
                        ORDER BY bm25(questions_fts), (q.course_key = ?) DESC, q.id DESC LIMIT ?
                    """, (fts_expression(terms), exclude_fingerprint, course_key, limit * 8)).fetchall()
                except sqlite3.DatabaseError:
                    pass
            if rows is None:
                rows = conn.execute("""
                    SELECT * FROM questions WHERE verified = 1 AND fingerprint != ? ORDER BY id DESC
                """, (exclude_fingerprint,))
            return self._rank_knowledge(
                rows, terms, limit, self._question_tokens,
                lambda row: 0.2 if course_key and row["course_key"] == course_key else 0,
                self._row_to_question,
            )

    def search_knowledge_chunks(
        self, *, query_tokens: Sequence[str], subject: str = "auto", course_key: str = "", limit: int = 3,
    ) -> List[Dict[str, Any]]:
        terms = query_terms(query_tokens)
        if not terms or limit <= 0:
            return []

        def bonus(row):
            subject_bonus = 0.4 if subject not in {"", "auto", "general"} and row["subject"] == subject else 0
            general_bonus = 0.12 if row["subject"] == "general" and subject not in {"", "auto"} else 0
            return subject_bonus + general_bonus + (0.18 if course_key and row["course_key"] == course_key else 0)

        with self._lock, self._connect() as conn:
            rows = None
            if self.fts5_available:
                try:
                    rows = conn.execute("""
                        SELECT c.*, d.title FROM knowledge_chunks_fts
                        JOIN knowledge_chunks c ON c.id = knowledge_chunks_fts.rowid
                        JOIN knowledge_docs d ON d.id = c.doc_id
                        WHERE knowledge_chunks_fts MATCH ?
                        ORDER BY bm25(knowledge_chunks_fts), (c.subject = ?) DESC,
                                 (c.course_key = ?) DESC, c.id DESC LIMIT ?
                    """, (fts_expression(terms), subject, course_key, limit * 8)).fetchall()
                except sqlite3.DatabaseError:
                    pass
            if rows is None:
                rows = conn.execute("""
                    SELECT c.*, d.title FROM knowledge_chunks c JOIN knowledge_docs d ON d.id = c.doc_id
                    ORDER BY c.id DESC
                """)
            items = self._rank_knowledge(
                rows, terms, limit, lambda row: row["search_tokens"], bonus, dict, document=True,
            )
            for item in items:
                item.pop("search_tokens", None)
            return items

    # --------------------------- Course Progress ---------------------------
    def upsert_leaf_progress(
        self,
        *,
        course_key: str,
        module_name: str,
        unit_name: str,
        leaf_title: str,
        leaf_index: int,
        status: str = "done",
        mastery_pct: Optional[float] = None,
    ) -> str:
        leaf_key = make_leaf_key(module_name, unit_name, leaf_title, leaf_index)
        now = utc_now_str()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO course_progress (
                    course_key, leaf_key, module_name, unit_name, leaf_title,
                    leaf_index, status, mastery_pct, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(course_key, leaf_key) DO UPDATE SET
                    status = excluded.status,
                    mastery_pct = COALESCE(excluded.mastery_pct, course_progress.mastery_pct),
                    updated_at = excluded.updated_at
                """,
                (
                    course_key,
                    leaf_key,
                    module_name,
                    unit_name,
                    leaf_title,
                    int(leaf_index),
                    status,
                    mastery_pct,
                    now,
                ),
            )
        return leaf_key

    def get_done_leaf_keys(self, course_key: str) -> set[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT leaf_key FROM course_progress WHERE course_key = ? AND status = 'done'",
                (course_key,),
            ).fetchall()
        return {str(r["leaf_key"]) for r in rows}

    # ---------------------------- Quiz Attempts ----------------------------
    def create_quiz_attempt(
        self,
        *,
        course_key: str = "",
        node_name: str = "",
        quiz_url: str = "",
        mode: str = "single",
        total_questions: int = 0,
    ) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO quiz_attempts (
                    course_key, node_name, quiz_url, mode, total_questions, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'running', ?)
                """,
                (course_key, node_name, quiz_url, mode, total_questions, utc_now_str()),
            )
            return int(cur.lastrowid)

    def update_quiz_attempt(
        self,
        attempt_id: int,
        *,
        total_questions: Optional[int] = None,
        bank_hits: Optional[int] = None,
        ai_solved: Optional[int] = None,
        score_pct: Optional[float] = None,
        correct_count: Optional[int] = None,
        harvested_count: Optional[int] = None,
        status: Optional[str] = None,
        finished: bool = False,
    ) -> None:
        updates: List[str] = []
        params: List[Any] = []
        mapping = {
            "total_questions": total_questions,
            "bank_hits": bank_hits,
            "ai_solved": ai_solved,
            "score_pct": score_pct,
            "correct_count": correct_count,
            "harvested_count": harvested_count,
            "status": status,
        }
        for col, val in mapping.items():
            if val is not None:
                updates.append(f"{col} = ?")
                params.append(val)
        if finished:
            updates.append("finished_at = ?")
            params.append(utc_now_str())
        if not updates:
            return
        params.append(attempt_id)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE quiz_attempts SET {', '.join(updates)} WHERE id = ?",
                params,
            )

    # ------------------------------ Run Logs -------------------------------
    def append_log(self, level: str, module: str, message: str, ts: Optional[str] = None) -> Dict[str, Any]:
        entry_ts = ts or utc_now_str()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO run_logs (ts, level, module, message) VALUES (?, ?, ?, ?)",
                (entry_ts, level, module, message),
            )
            # Keep table bounded to recent 2000 rows
            conn.execute(
                """
                DELETE FROM run_logs
                WHERE id NOT IN (SELECT id FROM run_logs ORDER BY id DESC LIMIT 2000)
                """
            )
        return {"ts": entry_ts, "level": level, "module": module, "message": message}

    def recent_logs(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, level, module, message FROM run_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]
