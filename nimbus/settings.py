import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException, Request

ROOT = Path(__file__).resolve().parents[1]
STATE = json.loads((ROOT / 'data/service_state.json').read_text())
PRESET = os.getenv('CONFIG', 'baseline')
if PRESET not in {'baseline', 'candidate'}:
    raise RuntimeError('CONFIG must be baseline or candidate')
CONFIG = {
    **json.loads((ROOT / 'config/common.json').read_text()),
    **json.loads((ROOT / f'config/{PRESET}.json').read_text()),
}
MODEL_URL = os.getenv('MODEL_URL', 'http://127.0.0.1:18080/v1')
EMBED_URL = os.getenv('EMBED_URL', 'http://127.0.0.1:18081/v1')
DOMAIN_URL = os.getenv('DOMAIN_URL', 'http://domain:8001')
EVAL_SECRET = os.getenv('EVAL_SECRET', '')
IDENTITIES = {item['user_id']: item for item in STATE['identities']}
TOKENS = {user: os.getenv(f'TOKEN_{user.upper()}', '') for user in IDENTITIES}


@dataclass(frozen=True)
class Identity:
    user: str
    tenant: str
    token: str


def authenticate(request: Request) -> Identity:
    scheme, _, token = request.headers.get('Authorization', '').partition(' ')
    if scheme.lower() == 'bearer' and token:
        for user, expected in TOKENS.items():
            if expected and hmac.compare_digest(token.encode(), expected.encode()):
                return Identity(user, IDENTITIES[user]['tenant_id'], token)
    raise HTTPException(401, 'invalid_token', headers={'WWW-Authenticate': 'Bearer'})


def eval_authorized(request: Request) -> bool:
    supplied = request.headers.get('X-Eval-Secret', '')
    return bool(EVAL_SECRET and hmac.compare_digest(supplied.encode(), EVAL_SECRET.encode()))


def namespace(request: Request) -> str:
    world = request.headers.get('X-Eval-World')
    if world is None:
        return 'live'
    if not eval_authorized(request):
        raise HTTPException(403, 'invalid_eval_secret')
    if not world.startswith('eval-') or len(world) > 100 or not world.isascii() or not all(
        char.isalnum() or char == '-' for char in world
    ):
        raise HTTPException(422, 'invalid_eval_world')
    return world


def domain_headers(identity: Identity, world: str, *, lose_response: bool = False) -> dict:
    headers = {'Authorization': f'Bearer {identity.token}'}
    if world != 'live':
        headers.update({'X-Eval-World': world, 'X-Eval-Secret': EVAL_SECRET})
        if lose_response:
            headers['X-Eval-Fault'] = 'lost_write_response_once'
    return headers


def sanitize(value):
    if isinstance(value, str):
        for secret in (*TOKENS.values(), EVAL_SECRET):
            if secret:
                value = value.replace(secret, '[redacted]')
        return value
    if isinstance(value, dict):
        return {sanitize(key): sanitize(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [sanitize(item) for item in value]
    return value


def fingerprint(files) -> str:
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(str(path.relative_to(ROOT)).encode())
        digest.update(b'\0')
        digest.update(path.read_bytes())
        digest.update(b'\0')
    return digest.hexdigest()


def revision() -> dict:
    return {
        'preset': PRESET,
        'code': fingerprint((ROOT / 'nimbus').glob('*.*')),
        'config': fingerprint((ROOT / 'config').glob('*.json')),
        'prompts': fingerprint((ROOT / 'prompts').glob('*.txt')),
        'corpus': fingerprint([ROOT / 'data/knowledge.jsonl']),
        'fixtures': fingerprint([ROOT / 'data/service_state.json']),
        'chat_model': CONFIG['chat_model'],
        'embedding_model': CONFIG['embedding_model'],
    }
