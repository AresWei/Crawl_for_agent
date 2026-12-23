"""Project audited answer evidence without judging unasked or missing facts."""
from .answer_review import assertion_units

SCHEMA = 'research-evidence-coverage-v1'


def _object(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _checked_claims(review):
    review = _object(review)
    accepted = _list(review.get('accepted'))
    checks = [
        check for check in _list(review.get('checks'))
        if _object(check).get('verdict') == 'supported'
    ]
    if len(accepted) != len(checks):
        return []
    return list(zip(accepted, checks, strict=True))


def _span(value):
    value = _object(value)
    start, end = value.get('start'), value.get('end')
    if (type(start) is int and type(end) is int and 0 <= start < end
            and value.get('unit') == 'unicode_code_points' and value.get('end_exclusive') is True):
        return start, end
    return None


def _locator(support, sources):
    support = _object(support)
    citation = support.get('citation')
    if type(citation) is not int or citation not in sources:
        return None
    source = sources[citation]
    source_range = _span(source.get('excerpt_range'))
    quote_range = _span(support.get('quote_range_in_source'))
    reference, field = source.get('reference'), source.get('excerpt_field')
    excerpt, quote = source.get('excerpt'), support.get('quote')
    key, version = source.get('record_key'), source.get('content_hash')
    if (not all(isinstance(x, str) and x for x in (field, quote, key, version))
            or reference != f'record:{key}@{version}' or not isinstance(excerpt, str)
            or source_range is None or quote_range is None):
        return None
    start, end = quote_range
    origin, limit = source_range
    if (limit-origin != len(excerpt) or not origin <= start < end <= limit
            or excerpt[start-origin:end-origin] != quote):
        return None
    return {'citation': citation, 'reference': reference, 'field': field,
            'range': {'start': start, 'end': end, 'unit': 'unicode_code_points', 'end_exclusive': True}}


def build_evidence_coverage(summary):
    """Distinguish retrieval matches, reviewed assertions and unknown completeness."""
    sources = {}
    duplicate_citations = set()
    for item in _list(summary.get('evidence')):
        item = _object(item)
        index = item.get('citation')
        if type(index) is int and index > 0:
            if index in sources:
                duplicate_citations.add(index)
            sources[index] = item
    for index in duplicate_citations:
        del sources[index]

    selection = _object(summary.get('evidence_selection'))
    groups = []
    for group in _list(selection.get('groups')) if selection.get('mode') == 'planned' else ():
        group = _object(group)
        index, citation = group.get('group_index'), group.get('selected_citation')
        if type(index) is int and index >= 0:
            groups.append({'group_index': index, 'selected_citation':
                           citation if type(citation) is int and citation in sources else None})

    review = _object(summary.get('support_review'))
    repair = _object(_object(summary.get('claim_repair')).get('review'))
    reviewed = _checked_claims(review) + _checked_claims(repair)
    claims = _list(summary.get('claims'))
    aligned = len(claims) == len(reviewed) and all(
        claim == result[0] for claim, result in zip(claims, reviewed))
    rows = []
    for claim_index, claim in enumerate(claims):
        claim = _object(claim)
        if not isinstance(claim.get('text'), str) or not claim['text'].strip():
            continue
        check = reviewed[claim_index][1] if aligned else {}
        units = assertion_units(claim['text'])
        atoms = _list(check.get('assertion_checks'))
        shape_ok = len(atoms) == len(units) and sorted(
            atom['assertion'] for atom in map(_object, atoms)
            if type(atom.get('assertion')) is int) == list(range(len(units)))
        checks = {atom['assertion']: atom for atom in atoms} if shape_ok else {}
        supports = _list(claim.get('supports'))
        for unit in units:
            atom = checks.get(unit['assertion'], {})
            ids = _list(atom.get('support_ids'))
            locators = []
            if (summary.get('exact_support_quotes_validated') is True
                    and check.get('context_conflict') is False and atom.get('verdict') == 'supported'
                    and ids and all(type(i) is int and 0 <= i < len(supports) for i in ids)
                    and len(set(ids)) == len(ids)):
                resolved = [_locator(supports[i], sources) for i in ids]
                if all(resolved):
                    locators = resolved
            rows.append({'claim_index': claim_index, 'assertion': unit['assertion'],
                         'claim_range': unit['claim_range'], 'locators': locators,
                         'status': 'reviewed_and_located' if locators else 'unmapped'})

    conflicts = sum(_object(_object(item).get('review')).get('context_conflict') is True
                    for result in (review, repair) for item in _list(result.get('rejected')))
    located = sum(row['status'] == 'reviewed_and_located' for row in rows)
    return {'schema': SCHEMA,
            'retrieval': {'mode': selection.get('mode', selection.get('method')),
                          'groups': groups, 'groups_matched': sum(g['selected_citation'] is not None for g in groups),
                          'group_count': len(groups), 'is_semantic_proof': False},
            'published_assertions': {'count': len(rows), 'located': located,
                                    'locator_coverage': located/len(rows) if rows else None, 'items': rows},
            'review_conflict_rejections': conflicts,
            'answer_completeness': {'key_point_coverage': None, 'status':
                'insufficient_evidence_reported' if summary.get('insufficient') is True else 'not_independently_scored'}}
