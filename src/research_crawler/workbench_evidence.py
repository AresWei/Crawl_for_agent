"""One narrow proof from immutable observations. Never follow a URL or expose the payload."""
from __future__ import annotations

from datetime import datetime
import json
import re
import sqlite3

from .core.records import Record, canonical_json
from .intelligence.evidence_coverage import _checked_claims, build_evidence_coverage
from .search.full_evidence import load_exact_documents

CONTEXT = 200
MAX_QUOTE = 2048
TEXT_FIELDS = {'markdown', 'fit_markdown', 'text', 'content'}


class EvidenceUnavailable(ValueError):
    """The selected answer or source cannot be verified in this job."""


def load_reviewed_answer(db, job_id, answer_key, content_hash):
    """Caller holds a revision-checked source_connection throughout the projection."""
    row = db.execute("""
        SELECT v.payload_json, v.source_date, v.source_date_field
        FROM observations o
        JOIN jobs j ON j.id=o.job_id
        JOIN records r ON r.key=o.record_key
        JOIN record_versions v ON v.record_key=o.record_key AND v.content_hash=o.content_hash
        WHERE o.job_id=? AND o.record_key=? AND o.content_hash=?
          AND j.kind='research.answer' AND r.source='local_model'
          AND r.kind='research_answer' AND r.native_id=j.id
    """, (job_id, answer_key, content_hash)).fetchone()
    if row is None:
        raise EvidenceUnavailable
    try:
        answer = json.loads(row['payload_json'])
        record = Record('local_model', 'research_answer', job_id, '', answer,
                        source_date=row['source_date'], source_date_field=row['source_date_field'])
        if (record.key != answer_key or record.content_hash != content_hash
                or answer.get('answer_backend') != 'codex'
                or answer.get('answer_status') != 'grounded_output'
                or answer.get('exact_support_quotes_validated') is not True
                or answer.get('citation_ids_validated') is not True
                or not isinstance(answer.get('claims'), list) or not answer['claims']
                or not isinstance(answer.get('evidence'), list) or not answer['evidence']
                or any(not isinstance(item, dict) or type(item.get('citation')) is not int
                       or item['citation'] != i for i, item in enumerate(answer['evidence'], 1))):
            raise EvidenceUnavailable
        # Do not trust a stale locator copied into the payload; re-establish
        # claim/review alignment, including accepted repairs, before any lookup.
        coverage = build_evidence_coverage(answer)
        if canonical_json(answer.get('evidence_coverage')) != canonical_json(coverage):
            raise EvidenceUnavailable
        return answer
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
        raise EvidenceUnavailable from None


def locate_support(db, job_id, answer, claim_index, support_index):
    """Use only a reviewed locator for this published claim, never a text search."""
    try:
        if any(type(index) is not int or index < 0 for index in (claim_index, support_index)):
            raise EvidenceUnavailable
        claim = answer['claims'][claim_index]
        support = claim['supports'][support_index]
        citation = support['citation']
        if (type(citation) is not int or citation < 1 or citation not in claim['citations']
                or not isinstance(support['quote'], str) or len(support['quote'].strip()) < 12
                or len(support['quote']) > MAX_QUOTE):
            raise EvidenceUnavailable
        source = answer['evidence'][citation-1]
        field = source['excerpt_field']
        if field not in TEXT_FIELDS:
            raise EvidenceUnavailable
        span = support['quote_range_in_source']
        locator = {'citation': citation, 'reference': source['reference'], 'field': field, 'range': span}
        # A duplicate quote at the same position is not proof that its index
        # was used. Require the reviewed support ID on this same assertion.
        reviewed = (_checked_claims(answer.get('support_review'))
                    + _checked_claims((answer.get('claim_repair') or {}).get('review')))
        checked_claim, verdict = reviewed[claim_index]
        if canonical_json(checked_claim) != canonical_json(claim):
            raise EvidenceUnavailable
        selected = {atom['assertion'] for atom in verdict['assertion_checks']
                    if support_index in atom['support_ids']}
        units = answer['evidence_coverage']['published_assertions']['items']
        if not any(unit['claim_index'] == claim_index and unit['assertion'] in selected
                   and unit['status'] == 'reviewed_and_located' and locator in unit['locators']
                   for unit in units):
            raise EvidenceUnavailable

        document, = load_exact_documents(db, job_id, [source])
        observed = document['observed_at']
        if (not isinstance(observed, str) or len(observed) > 48
                or datetime.fromisoformat(observed).tzinfo is None
                or source.get('observed_at') != observed
                or source.get('source_date') != document['source_date']
                or source.get('source_date_field') != document['source_date_field']
                or not re.fullmatch('[0-9a-f]{64}', source['record_key'])):
            raise EvidenceUnavailable
        start, end = span['start'], span['end']
        text = document['text']
        relative = {'start': start - document['start'], 'end': end - document['start'],
                    'unit': 'unicode_code_points', 'end_exclusive': True}
        if (type(start) is not int or type(end) is not int
                or not document['start'] <= start < end <= document['end']
                or text[start:end] != support['quote']
                or canonical_json(support.get('quote_range_in_excerpt')) != canonical_json(relative)):
            raise EvidenceUnavailable
        left, right = max(0, start - CONTEXT), min(len(text), end + CONTEXT)
        return {**locator, 'record_key': source['record_key'], 'content_hash': source['content_hash'],
                'observed_at': observed, 'before': text[left:start], 'quote': text[start:end],
                'after': text[end:right], 'truncated_before': left > 0, 'truncated_after': right < len(text)}
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
        raise EvidenceUnavailable from None


def workbench_evidence(store, job_id, answer_key, claim_index, support_index, *, content_hash, records_revision):
    try:
        with store.source_connection(job_id, records_revision) as db:
            answer = load_reviewed_answer(db, job_id, answer_key, content_hash)
            return {**locate_support(db, job_id, answer, claim_index, support_index),
                    'records_revision': records_revision}
    except (KeyError, sqlite3.DatabaseError):
        raise EvidenceUnavailable from None
