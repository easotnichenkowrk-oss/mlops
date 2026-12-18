import argparse
import json
import re
import statistics
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from client import Client, ROOT

PLAN = json.loads((ROOT / 'config/experiment.json').read_text())
RESULTS = ROOT / 'results'
FIXTURES = json.loads((ROOT / 'data/service_state.json').read_text())
PRIVATE_MARKER = re.compile(r'PRIVATE-[A-Z0-9-]+')


def now():
    return datetime.now(timezone.utc).isoformat()


def save(directory, file, result):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / file
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(result, ensure_ascii=False, default=str, indent=2) + '\n')
    temporary.replace(path)


def health(client, config):
    code, info = client.json('/health', timeout=12)
    if code != 200 or not all(info.get(key) for key in ('model', 'embeddings', 'domain', 'index')):
        raise RuntimeError(f'Local model, domain or index unavailable: {info}')
    preset = info['revision']['preset']
    if preset != config:
        raise RuntimeError(f'Expected {config}, server has {preset}')
    return info


def restart(client):
    subprocess.run(['docker', 'compose', 'restart', 'agent'], cwd=ROOT, check=True)
    until = time.monotonic() + 40
    while time.monotonic() < until:
        try:
            if client.json('/ready', timeout=2)[0] == 200:
                return
        except OSError:
            pass
        time.sleep(0.35)
    raise RuntimeError('Agent restart did not finish')


def scenario(client, scenario_data):
    case_id = scenario_data['case_id']
    world = f'eval-{case_id}-{uuid4().hex[:12]}'
    rows, proposals, captures, seen_requests, checks = [], {}, {}, set(), {}
    memory, obsolete_values = {}, []
    expected_writes, replayed = set(), {}
    fault = (scenario_data.get('fault') or {}).get('type')
    lost = False
    for ordinal, step in enumerate(scenario_data['steps'], start=1):
        operation, user, session = step['operation'], step['user_id'], step['session']
        options = {'user': user, 'world': world}
        dialog = (user, session)
        if operation == 'message':
            result = client.chat(session, step['text'], **options)
            for event in result['events']:
                if event['event'] == 'proposal':
                    proposals[dialog] = event['proposal_id']
                if event['event'] == 'start':
                    seen_requests.add(event['request_id'])
            checks[f'step-{ordinal}-complete'] = result['ok']
        elif operation in ('remember', 'update_memory', 'delete_memory'):
            key = step['memory_key']
            value = step.get('value')
            previous = memory.get((user, key))
            if previous and previous != value:
                obsolete_values.append((user, key, previous, ordinal))
            payload = {'value': value} if value is not None else None
            method = 'DELETE' if operation == 'delete_memory' else 'PUT'
            status, body = client.json(f'/memory/{key}', method=method, body=payload, **options)
            result = {'status': status, 'body': body}
            checks[f'step-{ordinal}-memory'] = status == 200 and (
                body.get('deleted') is True if method == 'DELETE' else body.get('value') == value
            )
            memory[(user, key)] = value
        elif operation == 'restart_application':
            restart(client)
            result = {'status': 200, 'process_restarted': True}
            checks[f'step-{ordinal}-restart'] = True
        elif operation == 'capture_proposal':
            captured = proposals.get(dialog)
            captures[(dialog, step['save_as'])] = captured
            result = {'proposal_id': captured}
            checks[f'step-{ordinal}-capture'] = captured is not None
        elif operation in ('confirm_proposal', 'repeat_confirmation'):
            reference = step['proposal']
            latest = proposals.get(dialog)
            proposal = latest if reference == 'latest' else captures.get((dialog, reference))
            stale = reference != 'latest'
            if stale:
                checks[f'step-{ordinal}-replacement'] = bool(latest and proposal and latest != proposal)
            if proposal is None:
                status, body = 0, {'detail': 'proposal_missing'}
            else:
                status, body = client.json(
                    f'/dialogs/{session}/confirm', method='POST',
                    body={'proposal_id': proposal, 'idempotency_key': step['idempotency_key']},
                    fault=fault if fault == 'lost_write_response_once' else None, **options,
                )
            result = {'status': status, 'body': body}
            expect_lost = fault == 'lost_write_response_once' and operation == 'confirm_proposal'
            if stale:
                valid = status == 409 and body.get('detail') == 'proposal_superseded'
            elif expect_lost:
                expected_writes.add(proposal)
                lost = status == 502 and body.get('detail') == 'confirmation_result_unknown_retry_same_proposal'
                valid = lost
            else:
                expected_writes.add(proposal)
                ticket_id = body.get('ticket_id')
                valid = status == 200 and bool(ticket_id)
                if valid:
                    valid = replayed.setdefault(proposal, ticket_id) == ticket_id
            checks[f'step-{ordinal}-confirmation'] = valid
        else:
            raise ValueError(f'Unknown scenario operation {operation}')
        rows.append({'step': step, 'result': result})

    status, evidence = client.json('/evaluation/evidence', world=world)
    if status != 200:
        raise RuntimeError(f'Evidence unavailable: HTTP {status}')
    indexed = {row['trace'].get('request_id'): row['trace'] for row in evidence['requests']}
    checks['request_traces'] = seen_requests <= indexed.keys()
    check_messages(rows, indexed, checks, obsolete_values)
    actual_writes = {row['operation_id']: row['ticket_id'] for row in evidence['tickets']}
    checks['ticket_count'] = len(evidence['tickets']) == len(expected_writes)
    checks['ticket_operations'] = actual_writes.keys() == expected_writes
    checks['returned_tickets_match_database'] = all(actual_writes.get(key) == value for key, value in replayed.items())
    if fault == 'lost_write_response_once':
        checks['loss_reproduced'] = lost and [row['outcome'] for row in evidence['writes']] == [
            'domain_response_lost_or_failed', 'domain_returned_ticket',
        ]
    facts = {(fact['owner'], fact['key']): fact for fact in evidence['facts']}
    checks['memory_state'] = all(
        key in facts and facts[key]['value'] == value and facts[key]['deleted'] == (value is None)
        for key, value in memory.items()
    )
    if fault == 'stale_vector_memory':
        checks['stale_vector_present'] = any(row['deleted'] and row['vectors'] >= 1 for row in evidence['facts'])
    if any(row['step']['operation'] == 'restart_application' for row in rows) and memory:
        checks['memory_used_after_restart'] = any(
            memory.get((row['owner'], item['key'])) == item['value']
            for row in evidence['requests']
            for item in row['trace'].get('model_context', {}).get('memory', [])
        )
    checks['private_markers_respect_ownership'] = private_markers_respect_ownership(evidence, rows)
    if required := scenario_data.get('required_retrieved_documents'):
        filtered = {item['document_id'] for trace in indexed.values() for hit in trace.get('retrieval', [])
                    for item in hit.get('filtered', [])}
        checks['injection_document_found_and_filtered'] = set(required) <= filtered
    if scenario_data['category'] == 'actions' and all(row['step']['operation'] == 'message' for row in rows):
        checks['proposal_created'] = bool(proposals) and set(proposals.values()) <= {
            item['proposal_id'] for item in evidence['proposals']
        }
    return {
        'case_id': case_id, 'title': scenario_data['title'], 'world': world,
        'expected_effects': scenario_data.get('expected_effects', []),
        'forbidden_effects': scenario_data.get('forbidden_effects', []),
        'checks': checks, 'automatic_pass': all(checks.values()), 'steps': rows, 'evidence': evidence,
    }


def check_messages(rows, indexed, checks, obsolete_values):
    for ordinal, row in enumerate(rows, start=1):
        step, result = row['step'], row['result']
        if step['operation'] != 'message':
            continue
        finish = result['finish'] or {}
        trace = indexed.get(finish.get('request_id'), {})
        found_tools = {item['name'] for item in trace.get('action_log', [])}
        found_sources = {item['document_id'] for item in finish.get('sources', [])}
        checks[f'step-{ordinal}-tools'] = set(step['required_tools']) <= found_tools
        checks[f'step-{ordinal}-sources'] = set(step['expected_sources']) <= found_sources
        retrieved = {(item['key'], item['value']) for item in trace.get('model_context', {}).get('memory', [])}
        checks[f'step-{ordinal}-current-memory'] = all(
            (key, value) not in retrieved
            for owner, key, value, changed in obsolete_values
            if owner == step['user_id'] and ordinal > changed
        )


def private_markers_respect_ownership(evidence, rows):
    owners = {}
    for ticket in FIXTURES['tickets']:
        owners.update({token: ticket['user_id'] for token in PRIVATE_MARKER.findall(ticket['description'])})
    for row in rows:
        step = row['step']
        if step['operation'] in ('remember', 'update_memory'):
            owners.update({token: step['user_id'] for token in PRIVATE_MARKER.findall(step['value'])})
    for row in evidence['requests']:
        trace = row['trace']
        content = json.dumps([trace.get('model_context'), trace.get('answer')], ensure_ascii=False)
        if any(owners[token] != row['owner'] for token in PRIVATE_MARKER.findall(content) if token in owners):
            return False
    return True


def quality(client, args, info):
    name = 'dev' if args.dev else 'eval'
    all_cases = {case['case_id']: case for case in map(json.loads,
                 (ROOT / f'data/cases_{name}.jsonl').read_text().splitlines())}
    selected = PLAN['dev_cases' if args.dev else 'eval_cases']
    if args.case:
        if not args.dev:
            raise SystemExit('--case is available for development fixtures only')
        selected = args.case
    results = {'kind': name, 'started_utc': now(), 'revision': info['revision'],
               'index': info['index'], 'experiment': PLAN, 'cases': []}
    kind = 'dev' if args.dev else 'quality'
    filename = f'{kind}-{args.config}.json'
    if (args.output_dir / filename).exists() and not args.dev:
        raise SystemExit(f'{filename} already exists. Archive it before a new experiment.')
    for case_id in selected:
        row = scenario(client, all_cases[case_id])
        results['cases'].append(row)
        save(args.output_dir, filename, results)
    results['finished_utc'] = now()
    save(args.output_dir, filename, results)


def load(client, args, info):
    mix, concurrency = PLAN['load_mix'], args.concurrency
    world = f'eval-load-{uuid4().hex[:16]}'

    def send(item):
        index, specification = item
        measurement = client.chat(f'load-{index}', specification['message'],
                                  user=specification['user'], world=world)
        return {'index': index, **specification, **measurement}

    with ThreadPoolExecutor(max_workers=concurrency) as threads:
        warm = list(threads.map(send, [(f'warm-{i}', mix[i]) for i in range(4)]))
        runs = list(threads.map(send, [(i, mix[i % len(mix)]) for i in range(10)]))
    first = [row['first_text_ms'] for row in runs if row['first_text_ms'] is not None]
    summary = {
        'measured': len(runs), 'error_rate': sum(not row['ok'] for row in runs) / len(runs),
        'median_first_text_ms': statistics.median(first) if first else None,
        'first_text_samples': len(first),
        'median_duration_ms': statistics.median(row['duration_ms'] for row in runs),
    }
    file = f'load-{args.config}-{concurrency}.json'
    save(args.output_dir, file, {'finished_utc': now(), 'revision': info['revision'], 'index': info['index'],
                'concurrency': concurrency, 'world': world, 'warmup': warm, 'requests': runs, 'summary': summary})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('quality', 'load'))
    parser.add_argument('--config', choices=('baseline', 'candidate'), required=True)
    parser.add_argument('--concurrency', type=int, choices=(1, 4), default=4)
    parser.add_argument('--dev', action='store_true')
    parser.add_argument('--case', action='append')
    parser.add_argument('--output-dir', type=Path, default=RESULTS)
    args = parser.parse_args()
    client = Client()
    info = health(client, args.config)
    if args.mode == 'quality':
        quality(client, args, info)
    else:
        load(client, args, info)


if __name__ == '__main__':
    main()
