from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from ..core.jobs import JobContext
from ..core.records import Record, canonical_json
from ..core.store import Store


TEXT_FIELDS = ("title", "markdown", "text", "content", "description", "desc")
DERIVED_SOURCE = "local_search"
SOURCE_FILTER_SQL = "r.source NOT IN (?, ?, ?, ?, ?, ?, ?) AND r.kind != ?"
SOURCE_FILTER_ARGS = (DERIVED_SOURCE, "local_model", "analysis", "web_search", "comment_analysis",
                      "derived_exports", "local_creation", "visual_claim")


def _parameters(query: Any, limit: Any) -> tuple[str, int]:
    if not isinstance(query, str) or not query.strip() or len(query) > 300:
        raise ValueError("query must contain 1 to 300 characters")
    if any(ord(character) < 32 and character not in "\t\n\r" for character in query):
        raise ValueError("query must not contain control characters")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer from 1 to 50")
    return query.strip(), limit


_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
_CJK_RUN = re.compile(f"[{_CJK}]+")
_BESIDE_CJK = re.compile(f"(?<=[{_CJK}])[A-Za-z0-9_]+|[A-Za-z0-9_]+(?=[{_CJK}])")
_STOP_WORDS = frozenset("""的 了 是 在 和 与 及 或 有 也 都 就 而 被 把 对 从 到 为 以 于 上 下 中 吗 呢 吧 啊 什么 怎么 怎样 如何
    为什么 哪些 哪个 哪里 谁 多少 是否 可以 这个 那个 我们 你们 他们 一个 a an the of in on at to for and or is are was were be been do does did
    what which who whom whose when where why how that this these those it its as by with from can could should would will may""".split())


def cjk_bigrams(text: str) -> str:
    """Overlapping character pairs, so a phrase query finds any Chinese, Japanese or Korean substring."""
    return " ".join(run[i:i + 2] for run in _CJK_RUN.findall(text) for i in range(len(run) - 1))


def cjk_index(text: str) -> str:
    """Character pairs plus the Latin words that touch them: a tokenizer reads "Python爬虫" as one word."""
    return cjk_bigrams(text) + " " + " ".join(_BESIDE_CJK.findall(text))


def _term(term: str) -> str:
    """One literal query term as full-text syntax; user text never acts as an operator."""
    parts = []
    for piece in re.findall(f"[{_CJK}]+|[^{_CJK}]+", term):
        if _CJK_RUN.fullmatch(piece):
            if len(piece) < 2:
                return ""  # A single character has no pair; the literal scan handles it.
            parts.append('{title_cjk body_cjk} : "' + cjk_bigrams(piece) + '"')
        elif re.search(r"\w", piece):
            parts.append('{title body title_cjk body_cjk} : "' + piece.replace('"', '""') + '"')
    return "(" + " AND ".join(parts) + ")" if parts else ""


def _all_terms(terms: list[str]) -> str:
    wanted = [term for term in terms if re.search(r"\w", term)]
    expressions = [_term(term) for term in wanted]
    return " AND ".join(expressions) if expressions and all(expressions) else ""


def _content_words(query: str) -> list[str]:
    words = []
    for piece in re.findall(f"[{_CJK}]+|[^\\W{_CJK}]+", query):
        if _CJK_RUN.fullmatch(piece):
            import jieba
            words.extend(word for word in jieba.cut(piece) if len(word) > 1)
        elif len(piece) > 1:
            words.append(piece)
    return [word for word in dict.fromkeys(words) if word.lower() not in _STOP_WORDS][:20]


class LocalSearch:
    """A derived index of the latest observed version of each collected record.

    The corpus is the existing Store only. No search-engine, model, or network
    calls occur. Index tables can be rebuilt without changing source evidence.
    """

    def __init__(self, store: Store):
        self.store = store

    def _refresh(self, db) -> dict:
        """Bring the index up to date in short write transactions.

        ``search_local_docs`` maps each record to its row, because looking a record up
        inside the full-text table scans all of it. Old databases rebuild once.
        """
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='search_local_docs'").fetchone() is None:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DROP TABLE IF EXISTS search_local_fts")
            db.execute("""CREATE VIRTUAL TABLE search_local_fts USING fts5(
                record_key UNINDEXED, content_hash UNINDEXED, fields_json UNINDEXED,
                title, body, title_cjk, body_cjk, tokenize='unicode61')""")
            db.execute("""CREATE TABLE IF NOT EXISTS search_local_docs(
                record_key TEXT PRIMARY KEY, content_hash TEXT NOT NULL, doc_id INTEGER NOT NULL)""")
            db.commit()
        existing = {row["record_key"]: row["content_hash"] for row in db.execute(
            "SELECT record_key,content_hash FROM search_local_docs")}
        # Compare names and hashes first: page texts are read only for records that are new or changed.
        latest = {row["record_key"]: row["content_hash"] for row in db.execute(f"""SELECT record_key,content_hash FROM (
            SELECT v.record_key,v.content_hash,
                ROW_NUMBER() OVER (PARTITION BY v.record_key
                    ORDER BY v.last_seen DESC,v.rowid DESC) AS position
            FROM record_versions v JOIN records r ON r.key=v.record_key
            WHERE {SOURCE_FILTER_SQL}
        ) WHERE position=1""", SOURCE_FILTER_ARGS)}
        changed = size = 0
        batch, skipped = [], []
        for key, digest in latest.items():
            if existing.get(key) == digest:
                continue
            payload = json.loads(db.execute("SELECT payload_json FROM record_versions WHERE record_key=? AND content_hash=?",
                                            (key, digest)).fetchone()[0])
            # A newer captured challenge must remove any older indexed version,
            # while the original observation remains available for inspection.
            if payload.get('source_usable') is False or payload.get('blocking',{}).get('exclude_from_answers') is True:
                skipped.append((key, digest))
                continue
            fields = {name: payload[name] for name in TEXT_FIELDS
                      if isinstance(payload.get(name), str) and payload[name].strip()}
            if not fields:
                skipped.append((key, digest))
                continue
            title = fields.get("title", "")
            body = "\n".join(value for name, value in fields.items() if name != "title")
            batch.append((key, digest, canonical_json(fields), title, body, cjk_index(title), cjk_index(body)))
            size += len(body)
            changed += 1
            if len(batch) >= 200 or size >= 2_000_000:
                self._write(db, batch)
                batch, size = [], 0
        self._write(db, batch)
        stale = existing.keys() - latest.keys()
        if stale or skipped:
            db.execute("BEGIN IMMEDIATE")
            for key in stale:
                self._remove(db, key)
            for key, digest in skipped:  # Remember records without usable text, so that they are not read again.
                self._remove(db, key)
                db.execute("INSERT INTO search_local_docs VALUES(?,?,0)", (key, digest))
            db.commit()
            changed += len(stale) + sum(key in existing for key, _ in skipped)
        indexed = db.execute("SELECT count(*) FROM search_local_docs WHERE doc_id>0").fetchone()[0]
        return {"indexed_records": indexed, "updated_records": changed,
                "version_policy": "latest_observed", "fields": list(TEXT_FIELDS)}

    @staticmethod
    def _remove(db, key) -> None:
        row = db.execute("SELECT doc_id FROM search_local_docs WHERE record_key=?", (key,)).fetchone()
        if row is not None:
            db.execute("DELETE FROM search_local_fts WHERE rowid=?", (row[0],))
            db.execute("DELETE FROM search_local_docs WHERE record_key=?", (key,))

    @classmethod
    def _write(cls, db, batch) -> None:
        if not batch:
            return
        # The lookup happens under the write lock, so concurrent refreshes cannot duplicate a record.
        db.execute("BEGIN IMMEDIATE")
        for values in batch:
            cls._remove(db, values[0])
            cursor = db.execute("INSERT INTO search_local_fts VALUES(?,?,?,?,?,?,?)", values)
            db.execute("INSERT INTO search_local_docs VALUES(?,?,?)", (values[0], values[1], cursor.lastrowid))
        db.commit()

    @staticmethod
    def _evidence(db, row, terms: list[str], method: str) -> dict:
        fields = json.loads(row["fields_json"])
        # Preserve the exact source field and right-exclusive character offsets.
        candidates = [(name, value) for name, value in fields.items()
                      if any(term.lower() in value.lower() for term in terms)]
        candidates.sort(key=lambda pair: pair[0] == "title")
        name, value = next(iter(candidates or fields.items()))
        positions = [value.lower().find(term.lower()) for term in terms]
        first = min((position for position in positions if position >= 0), default=0)
        start = max(0, first - 120)
        end = min(len(value), start + 480)
        source = db.execute("""SELECT r.source,r.kind,r.native_id,
                COALESCE(o.url,r.url) AS url,v.source_date,v.source_date_field,
                o.observed_at,o.coverage_json,o.job_id AS source_job_id
            FROM records r JOIN record_versions v ON v.record_key=r.key
            LEFT JOIN observations o ON o.rowid=(
                SELECT o2.rowid FROM observations o2
                WHERE o2.record_key=v.record_key AND o2.content_hash=v.content_hash
                ORDER BY o2.observed_at DESC,o2.rowid DESC LIMIT 1)
            WHERE r.key=? AND v.content_hash=?""",
            (row["record_key"], row["content_hash"])).fetchone()
        result = dict(source)
        coverage_json = result.pop("coverage_json")
        result.update({
            "reference": f"record:{row['record_key']}@{row['content_hash']}",
            "record_key": row["record_key"], "content_hash": row["content_hash"],
            "title": fields.get("title", ""), "coverage": json.loads(coverage_json) if coverage_json else {},
            "excerpt": value[start:end], "excerpt_field": name,
            "excerpt_range": {"start": start, "end": end, "unit": "unicode_code_points", "end_exclusive": True},
            "retrieval_method": method,
        })
        return result

    def search(self, query: str, limit: int = 10) -> dict:
        query, limit = _parameters(query, limit)
        terms = query.split()
        with self.store.connection() as db:
            index = self._refresh(db)
            rows = self._ranked(db, _all_terms(terms), limit, terms)
            matches = [(row, "fts5", terms) for row in rows]
            # A literal scan also covers single characters and word fragments, without LIKE wildcards.
            if len(matches) < limit:
                predicates = " AND ".join(
                    "instr(lower(title || char(10) || body),lower(?)) > 0" for _ in terms)
                exclusions = ""
                params: list[Any] = list(terms)
                if rows:
                    exclusions = " AND record_key NOT IN (" + ",".join("?" for _ in rows) + ")"
                    params.extend(row["record_key"] for row in rows)
                # Titles first, then how much of the text the first word makes up.
                params.extend([terms[0], terms[0], limit - len(matches)])
                fallback = db.execute("SELECT * FROM search_local_fts WHERE " + predicates + exclusions
                    + """ ORDER BY instr(lower(title),lower(?)) = 0,
                          1.0 * length(replace(lower(body),lower(?),'')) / max(1,length(body)), record_key LIMIT ?""", params)
                matches.extend((row, "literal_substring", terms) for row in fallback)
            if not matches:
                # A question rarely appears word for word: rank by the meaningful words it shares.
                words = _content_words(query)
                needed = -(-len(words) * 3 // 5)  # At least three in five.
                for row in self._ranked(db, " OR ".join(filter(None, map(_term, words))), 50):
                    text = (row["title"] + "\n" + row["body"]).lower()
                    found = [word for word in words if word.lower() in text]
                    if len(found) >= needed:
                        matches.append((row, "partial_terms", found))
                    if len(matches) == limit:
                        break
            evidence = [self._evidence(db, row, found, method) for row, method, found in matches]
        result = {"query": query, "mode": "local_corpus_search", "network_used": False,
                  "model_used": False, "index": index, "results": evidence,
                  "returned": len(evidence), "limit": limit}
        if not evidence:
            result["hint"] = "No saved record shares enough words with this query; try fewer or different keywords"
        return result

    @staticmethod
    def _ranked(db, expression: str, limit: int, literal: list[str] | None = None) -> list:
        """Every word in the title first, then every word exactly as typed ("C++" is not "C"), then relevance."""
        if not expression:
            return []
        order, params = "", [expression]
        for text in ("title", "title || char(10) || body") if literal else ():
            order += " AND ".join(f"instr(lower({text}),lower(?)) > 0" for _ in literal) + " DESC,"
            params += literal
        return list(db.execute(f"""SELECT * FROM search_local_fts WHERE search_local_fts MATCH ?
            ORDER BY {order} bm25(search_local_fts,0,0,0,5,1,5,1),record_key LIMIT ?""", (*params, limit)))


def extractive_answer(search: dict) -> dict:
    evidence = search["results"]
    return {"query": search["query"], "mode": "extractive_evidence", "model_used": False,
            "network_used": False, "answer_status": "evidence_found" if evidence else "no_evidence",
            "label": "来源原文摘录（未使用生成式模型，不代表已回答或验证问题）",
            "answer": "\n\n".join(f"[{i}] {item['excerpt']}" for i, item in enumerate(evidence, 1)) if evidence else None,
            "message": None if evidence else "本地已采集文本中未找到匹配证据；无法据此回答。",
            "evidence": [dict(item, citation=i) for i, item in enumerate(evidence, 1)],
            "index": search["index"]}


async def _run(context: JobContext, *, answer: bool) -> dict:
    query, limit = _parameters(context.params.get("query"), context.params.get("limit", 5 if answer else 10))
    stream = "local_answer" if answer else "local_search"
    checkpoint = await context.checkpoint(stream)
    if checkpoint and checkpoint["exhausted"]:
        return checkpoint["metadata"]["result"]
    found = await asyncio.to_thread(LocalSearch(context.store).search, query, limit)
    await context.check_control()
    result = extractive_answer(found) if answer else found
    record = Record(source=DERIVED_SOURCE, kind="evidence_answer" if answer else "search_result",
                    native_id=context.job_id, url="", payload=result,
                    coverage={"scope": "local_index", "generated": False,
                              "source_count": len(found["results"]), "query": query})
    await context.commit_page(stream, [record], next_cursor=None, exhausted=True,
                              expected_revision=checkpoint["revision"] if checkpoint else 0,
                              metadata={"result": result})
    return result


async def search_local(context: JobContext) -> dict:
    return await _run(context, answer=False)


async def answer_local(context: JobContext) -> dict:
    return await _run(context, answer=True)
