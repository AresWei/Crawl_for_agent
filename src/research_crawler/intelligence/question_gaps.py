"""Bounded references to the user's question; never a model-written fact."""
import hashlib
import json
import re

VERSION = 'unresolved-question-spans-v1'
_BOUNDARY = re.compile(
    r'[?？;；。！!\n]+|(?:，|,)\s*(?=(?:and\s+)?(?:what|which|when|where|why|how|whether)\b)'
    r'|\s+\band\s+(?=(?:what|which|when|where|why|how|whether)\b)'
    r'|[，,]\s*(?=(?:以及|并且|另请问|另外|还有|同时|是否|何时|哪里|为何|多少|哪些|怎么|能否))',
    re.IGNORECASE,
)


def question_units(question):
    if not isinstance(question, str) or not 1 <= len(question) <= 1500:
        return []
    units = []
    start = 0
    for boundary in [*_BOUNDARY.finditer(question), None]:
        end = boundary.start() if boundary else len(question)
        raw = question[start:end]
        text = raw.strip()
        left = start + len(raw) - len(raw.lstrip())
        if 2 <= len(text) <= 220 and any(c.isalnum() for c in text):
            units.append({'id':len(units)+1, 'text':text, 'start':left, 'end':left+len(text)})
            if len(units) == 6:
                break
        if boundary:
            start = boundary.end()
    return units


def question_binding(units):
    encoded = json.dumps({'version':VERSION,'units':units}, ensure_ascii=False,
                         sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def recorded_gaps(units, requested):
    if not isinstance(requested, list) or not 1 <= len(requested) <= 6:
        return None
    valid = {u['id'] for u in units}
    if any(type(i) is not int or i not in valid for i in requested) or len(requested) != len(set(requested)):
        return None
    return {'binding':question_binding(units),'ids':sorted(requested)}


def public_question_gaps(summary, question):
    if summary.get('insufficient') is not True:
        return []
    record = summary.get('unresolved_question_refs')
    if not isinstance(record, dict):
        return []
    units = question_units(question)
    safe = recorded_gaps(units, record.get('ids'))
    if safe is None or record.get('binding') != safe['binding']:
        return []
    return [{'text':u['text'],'question_range':{'start':u['start'],'end':u['end'],
              'unit':'unicode_code_points','end_exclusive':True}} for u in units if u['id'] in safe['ids']]
