"""Allowlisted evidence export, independent of the full-fidelity record export."""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from urllib.parse import unquote

from ..intelligence.question_gaps import public_question_gaps
from .evidence_package import MAX_SUPPORTS
from .public_quote_segments import public_quote_segments
from ..workbench_evidence import EvidenceUnavailable, load_reviewed_answer, locate_support


# Fail closed on recognizable material in copied text, in addition to never
# projecting arbitrary metadata. Not a general PII detector or sharing approval.
_PRIVATE = re.compile(r"""
    (?:[a-z][a-z0-9+.-]{1,20}://|www\.|mailto:|file:|data:(?:text|application)/)
    |(?<![a-z0-9-])[a-z0-9-]{1,63}\.(?:com|org|net|cn|gov|edu|io|dev|app|invalid|local)(?![a-z0-9])
    |(?:[a-z]:[\\/]|\\\\|//|(?:^|[\s"'(=:])(?:~|\.\.?)?[\\/][\w.-])
    |(?:authorization|proxy-authorization|(?:set-)?cookie|x-research-token)\s*["']?\s*[:=]
    |(?:bearer\s+[a-z0-9+/_=.-]{3,}|basic\s+[a-z0-9+/]{8,}=+)
    |(?:api[ _-]?key|token|password|passwd|secret|credentials?|session(?:id)?|signature|access[ _-]?key)
        [\s"']*[:=]
    |(?:api[ _-]?key|token|password|passwd|credentials?|secret)\s+["']?[a-z0-9+/_=.-]{12,}
    |(?:sk-(?:proj-)?|gh[pousr]_|github_pat_|AKIA)[a-z0-9_-]{12,}
    |(?:-----BEGIN\ [A-Z\ ]*PRIVATE\ KEY|eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.)
    |(?:confidential|internal[ _-]+(?:use|only|note|document)|private[ _-]+(?:note|key|data)
        |do\ not\ (?:share|distribute|publish))
    |(?:内部(?:资料|使用|文件|备注|专用)|仅供内部|禁止外传|请勿(?:公开|外传|对外)|机密|私密|隐私信息
        |(?:口令|密码|密钥|令牌)\s*[:=])
""", re.IGNORECASE | re.VERBOSE)
_CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')


def _public_text(text, maximum):
    if not isinstance(text, str) or not 0 < len(text) <= maximum or not text.strip():
        raise EvidenceUnavailable
    # Inspect normalized and percent-decoded forms only for denial. Never
    # rewrite the text that reviewers will compare to exact source offsets.
    probe = unicodedata.normalize('NFKC', text)
    probe = ''.join(c for c in probe if unicodedata.category(c) != 'Cf')
    if _CONTROL.search(text) or _PRIVATE.search(probe) or _PRIVATE.search(unquote(probe)):
        raise EvidenceUnavailable
    return text


def _public_fragments(proof, source_url):
    """Split only an already located, reviewed Markdown proof. Never rewrite it."""
    quote, span = proof['quote'], proof['range']
    start, end = span['start'], span['end']
    if proof['field'] not in {'markdown', 'fit_markdown'} or '](' not in quote:
        return [(start, end, _public_text(quote, 2048))]
    parts = public_quote_segments(quote, start, source_url)
    if not parts:
        raise EvidenceUnavailable
    previous = start
    for left, right, text in parts:
        if not previous <= left < right <= end or text != quote[left-start:right-start]:
            raise EvidenceUnavailable
        _public_text(text, 2048)
        previous = right
    # A delimiter or removed destination must not hide a recognizable private
    # value across a boundary, including if a reader copies only visible labels.
    for separator in ('', ' '):
        joined = separator.join(part[2] for part in parts)
        _public_text(joined, 2048)
        _public_text(joined.replace('[', separator).replace(']', separator), 2048)
    return parts


def _gap_message(db, job_id, answer):
    """Optional, bounded question spans. Never copy the answer's free-form limits."""
    if not answer.get('insufficient') or not isinstance(answer.get('unresolved_question_refs'), dict):
        return ''
    # Re-bind to this job, not just to text supplied by the generated record.
    original = db.execute("""
        SELECT CASE WHEN json_type(params_json, '$.question') IS NULL
                    THEN json_extract(params_json, '$.query')
                    ELSE json_extract(params_json, '$.question') END
        FROM jobs WHERE id=?
    """, (job_id,)).fetchone()[0]
    if not isinstance(original, str) or original != answer.get('question'):
        return ''
    gaps = public_question_gaps(answer, original)
    if not gaps:
        return ''
    try:
        # Screen the entire question first: a boundary could split a credential
        # or URL. Withhold optional details on any privacy concern.
        _public_text(original, 1500)
        normalized = unicodedata.normalize('NFKC', unquote(original))
        if re.search(r'[@「」]|(?:\d[ \t()+.-]*){7}', normalized):
            return ''
        phrases = '、'.join('「' + _public_text(gap['text'], 220) + '」' for gap in gaps)
        return _public_text('待核实的原问题片段（不是事实结论）：' + phrases + '。', 1500)
    except EvidenceUnavailable:
        return ''


def _project(db, job_id, answer, records_revision):
    claims, supports, ids = [], [], {}
    published = answer['evidence_coverage']['published_assertions']
    insufficient = answer.get('insufficient')
    if (type(insufficient) is not bool or not 1 <= len(answer['claims']) <= 64
            or not published['count'] or published['located'] != published['count']):
        raise EvidenceUnavailable
    checked = 0
    omitted_links = False
    for index, claim in enumerate(answer['claims']):
        text = _public_text(claim['text'], 8192)
        selected, citations = claim['supports'], claim['citations']
        if (not isinstance(selected, list) or not selected or checked + len(selected) > MAX_SUPPORTS
                or not isinstance(citations, list) or not 1 <= len(citations) <= len(selected)
                or any(type(i) is not int for i in citations) or len(set(citations)) != len(citations)):
            raise EvidenceUnavailable
        claim_ids = []
        for position in range(len(selected)):
            # Check every occurrence before sharing an ID across claims. Never
            # let another claim's approval stand in for this one's review.
            proof = locate_support(db, job_id, answer, index, position)
            source = answer['evidence'][proof['citation']-1]
            parts = _public_fragments(proof, source['url'])
            checked += len(parts)
            if checked > MAX_SUPPORTS:
                raise EvidenceUnavailable
            if len(parts) != 1 or parts[0][2] != proof['quote']:
                omitted_links = True
            for start, end, text_part in parts:
                key = (proof['citation'], proof['reference'], proof['field'], start, end)
                if key not in ids:
                    ids[key] = len(supports)
                    supports.append({'id': ids[key], 'citation': proof['citation'],
                                     'reference': proof['reference'], 'field': proof['field'],
                                     'start': start, 'end': end, 'quote': text_part,
                                     'captured_at': proof['observed_at']})
                if ids[key] not in claim_ids:
                    claim_ids.append(ids[key])
        if {supports[i]['citation'] for i in claim_ids} != set(citations):
            raise EvidenceUnavailable
        claims.append({'index': index, 'text': text, 'support_ids': claim_ids})
    limitations = '证据不足以完整回答问题，仅列出有原文支持的结论。' if insufficient else ''
    limitations += _gap_message(db, job_id, answer)
    if omitted_links:
        limitations += '部分引文已分段列示，省略链接目标；各段均按原文位置标注，不是连续引文。'
    limitations += '引文仅对应采集时的版本，不代表已独立核实全部事实。分享前请复核隐私信息。'
    return {'schema': 'research-evidence-package-v1', 'records_revision': records_revision,
            'answer_status': 'grounded_output', 'insufficient': insufficient,
            'limitations': limitations, 'claims': claims, 'supports': supports}


def evidence_projection(store, job_id, answer_key, content_hash, records_revision):
    """Resolve one settled job and exact answer; no fallback to a summary or newer source."""
    if not isinstance(records_revision, str) or not re.fullmatch('[0-9]{1,20}', records_revision):
        raise EvidenceUnavailable
    try:
        with store.source_connection(job_id, records_revision) as db:
            if db.execute("""SELECT 1 FROM jobs WHERE id=? AND kind='research.answer'
                              AND status IN ('complete','partial')""", (job_id,)).fetchone() is None:
                raise EvidenceUnavailable
            answer = load_reviewed_answer(db, job_id, answer_key, content_hash)
            return _project(db, job_id, answer, records_revision)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, RecursionError, sqlite3.DatabaseError):
        raise EvidenceUnavailable from None
