"""Decision inputs, operator previews, and the service-specific policy."""
import unicodedata
from .editions import identifier, identifiers, integer, switch


def text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    clean = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f'{label} must contain 1–{limit} characters')
    return clean


def integer_field(record, key, maximum, minimum=0):
    return integer(record[key], key, minimum, maximum)


def window(data):
    start = integer_field(data, 'from', 86400)
    end = integer_field(data, 'until', 86400)
    if start >= end:
        raise ValueError('until must follow from')
    return start, end


def settings(data):
    return {'holdout_bp': integer(data.get('holdout_bp', 0), 'holdout_bp', 0, 10000),
            'min_sample': integer(data.get('min_sample', 3), 'min_sample', 1, 500),
            'budget': integer(data.get('budget', 180), 'budget', 1, 3600),
            'scope_floor': integer(data.get('scope_floor', 2), 'scope_floor', 1, 30)}


def assignment_key(request):
    ctx = request['input']
    return request['scope'] + ':' + ctx.get('subject', request['receipt'])


def segment(request):
    return request['segment']


def lease(request, assignment, current):
    return None


def choice(key, score, reason, **details):
    return {'key': key, 'score': round(score, 5), 'reason': reason, **details}


def score_order(options):
    return sorted(options, key=lambda row: (-row['score'], row['key']))


def key_and_label(data):
    return {'key': identifier(data['key'], 'key'), 'label': text(data['label'], 'label')}


def preview(data):
    """Compare inputs without recording real exposures or traffic leases."""
    context_values = context(data['context'])
    options = data['entries']
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise ValueError('entries must contain 1–40 candidate objects')
    candidates, observation_states = {}, {}
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('Each entry must be an object')
        normalized = option(item)
        key = normalized['key']
        if key in candidates:
            raise ValueError('Candidate key is duplicated')
        candidates[key] = normalized
        proposed = item.get('frame')
        if proposed is None:
            observation_states[key] = {'state': 'missing', 'values': {}}
            continue
        if not isinstance(proposed, dict) or not isinstance(proposed.get('payload'), dict):
            raise ValueError('A frame needs a schema version and payload')
        schema = integer(proposed['schema'], 'schema', 1, 99)
        try:
            values = observation(schema, proposed['payload'])
        except (KeyError, TypeError, ValueError):
            observation_states[key] = {'state': 'invalid', 'values': {}}
        else:
            observation_states[key] = {'state': 'fresh', 'values': values, 'schema': schema}
    baseline = identifier(data['baseline'], 'baseline')
    if baseline not in candidates:
        raise ValueError('baseline must identify a candidate')
    config = {'settings': settings(data), 'baseline': baseline, 'entries': candidates}
    order = select(config, context_values, observation_states, {}, integer(data.get('bucket', 0), 'bucket', 0, 9999))
    return {'results': order, 'missing': sorted(set(candidates) - {item['key'] for item in order}),
            'states': {key: frame['state'] for key, frame in observation_states.items()}}


LABELS = ('item_opened', 'empty_facet')
WINDOW = 300
SHADOW = True
ACTIONS = dict(stage='stage-furniture-facet-edition', publish='publish-facet-edition', bind='bind-facet-counter',
               observe='ingest-facet-histogram', decide='search-furniture-facets', feedback='record-facet-visit')


def option(data):
    declared = identifiers(data['facets'], 'facets')
    return {**key_and_label(data), 'room': identifier(data['room'],'room'), 'facets': sorted(declared),
            'audience': identifier(data['audience'],'audience'), 'accessible': switch(data['accessible'],'accessible')}


def observation(schema, data):
    if schema not in (1,2):
        raise ValueError('Unsupported facet stream schema')
    source = data['histogram']
    if not isinstance(source, dict) or not 1 <= len(source) <= 30:
        raise ValueError('histogram requires 1–30 facet counters')
    histogram = {identifier(key,'facet'):integer(value,key,0,10000) for key,value in source.items()}
    return {'total': integer_field(data,'total',30000), 'histogram': histogram,
            'unspecified': integer_field(data,'unclassified',30000) if schema == 2 else 0}


def context(data):
    return {'segment': identifier(data['room'],'room'), 'facets': identifiers(data['wanted'],'wanted'),
            'audience': identifier(data['audience'],'audience'), 'accessible': switch(data['accessible'],'accessible')}


def invariant(config, state, query):
    if state['state'] != 'fresh':
        return ['counts_unavailable']
    read = state['values']
    issues = []
    if set(read['histogram']) - set(config['facets']):
        issues.append('undeclared_facet')
    if sum(read['histogram'].values()) + read['unspecified'] != read['total']:
        issues.append('facet_mass_disagreement')
    if read['total'] and 5 * read['unspecified'] > read['total']:
        issues.append('unclassified_rate')
    return issues


def select(active, query, sources, evidence, bucket):
    ranked = []
    for key, row in active['entries'].items():
        source = sources[key]
        if (row['room'] != query['segment'] or row['audience'] != query['audience'] or
                query['accessible'] and not row['accessible'] or invariant(row, source, query)):
            continue
        histogram = source['values']['histogram']
        matched = {term: histogram.get(term,0) for term in query['facets'] if histogram.get(term,0)}
        if not matched:
            continue
        density = sum(matched.values()) / max(1, source['values']['total'])
        ranked.append(choice(key, 10 * len(matched) + density, 'verified_facets',
                             coverage=matched, total=source['values']['total']))
    return score_order(ranked)


def compare(reference, candidate, request):
    union = lambda rows: {facet for row in rows for facet in row['coverage']}
    old = union(reference)
    lost = sorted(old - union(candidate))
    expected = sum(row['total'] for row in reference)
    current = sum(row['total'] for row in candidate)
    drift = abs(expected-current)
    return {'coverage_key': request['segment'] + ':' + request['audience'], 'lost': lost, 'delta': drift,
            'unsafe': not old or bool(lost) or 5*drift > max(1, expected)}
