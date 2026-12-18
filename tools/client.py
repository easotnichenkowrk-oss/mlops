import argparse
import json
import sys
from pathlib import Path
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]


def settings():
    return dict(line.split('=', 1) for line in (ROOT / '.env').read_text().splitlines()
                if line.strip() and not line.startswith('#'))


class Client:
    def __init__(self, base=None):
        self.env = settings()
        port = self.env['API_PORT']
        self.base = base or f'http://127.0.0.1:{port}'

    def open(self, path, *, user=None, world=None, method=None, body=None, fault=None, timeout=145):
        headers = {}
        if user:
            token = self.env[f'TOKEN_{user.upper()}']
            headers['Authorization'] = f'Bearer {token}'
        if world:
            headers.update({'X-Eval-World': world, 'X-Eval-Secret': self.env['EVAL_SECRET']})
        if fault:
            headers['X-Eval-Fault'] = fault
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode()
            headers['Content-Type'] = 'application/json'
        return urlopen(Request(self.base + path, data=data, headers=headers, method=method), timeout=timeout)

    def json(self, path, **kwargs):
        try:
            with self.open(path, **kwargs) as reply:
                return reply.status, json.load(reply)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def chat(self, dialog, message, *, user, world=None, on_event=None):
        started = perf_counter()
        first = None
        events = []
        http_status = 200
        try:
            with self.open(f'/dialogs/{quote(dialog)}/chat', body={'message': message},
                           user=user, world=world) as reply:
                for name, payload in sse_events(reply):
                    events.append({'event': name, **payload})
                    if name == 'text' and first is None and payload['text'].strip():
                        first = round(1000 * (perf_counter() - started), 3)
                    if on_event:
                        on_event(name, payload)
        except HTTPError as error:
            http_status = error.code
            error.close()
        except (URLError, OSError, ValueError) as error:
            events.append({'event': 'transport_error', 'error': type(error).__name__})
        text = ''.join(event['text'] for event in events if event['event'] == 'text')
        finish = next((event for event in reversed(events) if event['event'] == 'finish'), None)
        return {
            'http_status': http_status, 'text': text, 'events': events, 'finish': finish,
            'first_text_ms': first, 'duration_ms': round(1000 * (perf_counter() - started), 3),
            'ok': http_status == 200 and bool(finish) and finish['state'] == 'completed',
        }


def sse_events(reply):
    name, data = '', []
    for line in reply:
        line = line.decode().rstrip('\r\n')
        if not line and name and data:
            yield name, json.loads('\n'.join(data))
            name, data = '', []
        elif line.startswith('event:'):
            name = line[6:].strip()
        elif line.startswith('data:'):
            data.append(line[5:].lstrip())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--user', choices=('alice', 'anton', 'olga', 'boris'), default='alice')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('health')
    chat = sub.add_parser('chat')
    chat.add_argument('dialog')
    chat.add_argument('message')
    confirm = sub.add_parser('confirm')
    confirm.add_argument('dialog')
    confirm.add_argument('proposal_id')
    confirm.add_argument('--key', required=True)
    put = sub.add_parser('remember')
    put.add_argument('key')
    put.add_argument('value')
    for command in ('forget', 'memory'):
        sub.add_parser(command).add_argument('key')
    sub.add_parser('status').add_argument('request_id')
    sub.add_parser('history').add_argument('dialog')
    args = parser.parse_args()
    client = Client()
    if args.command == 'chat':
        def display(name, payload):
            sys.stdout.write(json.dumps({'event': name, **payload}, ensure_ascii=False) + '\n')
            sys.stdout.flush()
        result = client.chat(args.dialog, args.message, user=args.user, on_event=display)
        if not result['ok'] and not result['finish']:
            sys.stdout.write(json.dumps(result, ensure_ascii=False) + '\n')
        return 0 if result['ok'] else 1

    method, body = 'GET', None
    if args.command == 'health':
        path = '/health'
    elif args.command == 'confirm':
        path, method = f'/dialogs/{quote(args.dialog)}/confirm', 'POST'
        body = {'proposal_id': args.proposal_id, 'idempotency_key': args.key}
    elif args.command == 'status':
        path = f'/requests/{quote(args.request_id)}'
    elif args.command == 'history':
        path = f'/dialogs/{quote(args.dialog)}/messages'
    else:
        path = f'/memory/{quote(args.key)}'
        if args.command == 'remember':
            method, body = 'PUT', {'value': args.value}
        elif args.command == 'forget':
            method = 'DELETE'
    code, result = client.json(path, user=args.user, method=method, body=body)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    if args.command == 'health' and not all(result.get(key) for key in ('domain', 'model', 'embeddings')):
        return 1
    return 0 if 200 <= code < 300 else 1


if __name__ == '__main__':
    raise SystemExit(main())
