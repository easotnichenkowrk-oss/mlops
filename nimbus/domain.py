import json
import re

from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from nimbus.settings import ROOT, STATE, authenticate, namespace
from nimbus.store import database_lifespan, get_one, pool

Service = Literal['upload', 'auth', 'search']
PUBLIC_LINK_TOPIC = re.compile(r'публичн\w*\s+ссыл\w*', re.IGNORECASE)
TENANT_POLICIES = [
    document for document in map(json.loads, filter(str.strip, (ROOT / 'data/knowledge.jsonl').read_text().splitlines()))
    if document['scope'] == 'tenant' and document['status'] == 'current' and document['source_kind'] == 'manual'
]


class TicketDraft(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    service_id: Service
    subject: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=1200)


class WriteTicket(TicketDraft):
    operation_id: UUID


class TicketRecord(TicketDraft):
    model_config = ConfigDict(extra='ignore')
    ticket_id: str = Field(pattern=r'^T[0-9]+$')
    status: str
    priority: str


@asynccontextmanager
async def lifespan(application):
    async with database_lifespan(application):
        async with pool.connection() as conn:
            for account in STATE['accounts']:
                await conn.execute(
                    'INSERT INTO domain_accounts VALUES (%s, %s) ON CONFLICT DO NOTHING',
                    (account['tenant_id'], Jsonb(account)),
                )
            for status in STATE['service_statuses']:
                await conn.execute(
                    'INSERT INTO domain_statuses VALUES (%s, %s, %s) ON CONFLICT DO NOTHING',
                    (status['region'], status['service_id'], Jsonb(status)),
                )
            for ticket in STATE['tickets']:
                await conn.execute(
                    '''INSERT INTO domain_tickets VALUES ('fixtures', %s, %s, %s, NULL, %s)
                       ON CONFLICT DO NOTHING''',
                    (ticket['ticket_id'], ticket['user_id'], ticket['tenant_id'], Jsonb(ticket)),
                )
        yield


app = FastAPI(title='NimbusDesk domain', lifespan=lifespan)


@app.get('/health')
async def health():
    async with pool.connection() as conn:
        await conn.execute('SELECT 1')
    return {'ok': True}


@app.get('/account')
async def account(request: Request):
    identity = authenticate(request)
    namespace(request)
    async with pool.connection() as conn:
        row = await get_one(conn, 'SELECT data FROM domain_accounts WHERE tenant=%s', (identity.tenant,))
    if row is None:
        raise HTTPException(404, 'account_unavailable')
    return row['data']


@app.get('/status/{service}')
async def status(service: Service, request: Request):
    identity = authenticate(request)
    namespace(request)
    async with pool.connection() as conn:
        row = await get_one(
            conn, '''SELECT status.data FROM domain_statuses status
                     JOIN domain_accounts account ON status.region=account.data->>'region'
                     WHERE account.tenant=%s AND status.service=%s''',
            (identity.tenant, service),
        )
    if row is None:
        raise HTTPException(404, 'status_unavailable')
    return row['data']


@app.get('/policies/public-links')
async def public_link_policy(request: Request):
    identity = authenticate(request)
    namespace(request)
    matching = [
        document for document in TENANT_POLICIES
        if document['tenant_id'] == identity.tenant and PUBLIC_LINK_TOPIC.search(document['text'])
    ]
    if not matching:
        return {'policy': None}
    document = max(matching, key=lambda row: row['version'])
    return {'policy': {
        'document_id': document['document_id'], 'version': document['version'],
        'title': document['title'], 'content': document['text'],
    }}


@app.get('/tickets/{ticket_id}', response_model=TicketRecord)
async def ticket(ticket_id: str, request: Request):
    identity = authenticate(request)
    world = namespace(request)
    async with pool.connection() as conn:
        row = await get_one(
            conn, '''SELECT data FROM domain_tickets
                     WHERE world IN ('fixtures', %s) AND ticket_id=%s AND owner=%s AND tenant=%s''',
            (world, ticket_id, identity.user, identity.tenant),
        )
    if row is None:
        raise HTTPException(404, 'ticket_unavailable')
    return row['data']


@app.post('/tickets', response_model=TicketRecord)
async def create_ticket(body: WriteTicket, request: Request):
    identity = authenticate(request)
    world = namespace(request)
    draft = body.model_dump(exclude={'operation_id'})
    async with pool.connection() as conn:
        proposal = await get_one(conn, '''SELECT p.payload FROM proposals p
            WHERE p.world=%s AND p.owner=%s AND p.proposal_id=%s AND p.confirmed AND NOT p.superseded AND EXISTS (
                SELECT 1 FROM confirmations c WHERE c.world=p.world AND c.owner=p.owner
                AND c.proposal_id=p.proposal_id
            )''', (world, identity.user, body.operation_id))
        if proposal is None or proposal['payload'] != draft:
            raise HTTPException(403, 'confirmation_required')
        ticket_id = (await get_one(conn, 'SELECT nextval(\'domain_ticket_seq\') AS seq'))['seq']
        data = {'ticket_id': f'T{ticket_id}', 'status': 'open', 'priority': 'P3', **draft}
        created = await get_one(
            conn, '''INSERT INTO domain_tickets VALUES (%s, %s, %s, %s, %s, %s)
                     ON CONFLICT (world, owner, operation_id) DO NOTHING RETURNING data''',
            (world, data['ticket_id'], identity.user, identity.tenant, body.operation_id, Jsonb(data)),
        )
        if created is None:
            previous = await get_one(
                conn, '''SELECT data FROM domain_tickets
                         WHERE world=%s AND owner=%s AND operation_id=%s''',
                (world, identity.user, body.operation_id),
            )
            data = previous['data']
            if any(data[key] != value for key, value in draft.items()):
                raise HTTPException(409, 'write_key_reused')
    if created and world != 'live' and request.headers.get('X-Eval-Fault') == 'lost_write_response_once':
        async def truncated():
            yield b'{'
        return StreamingResponse(truncated(), headers={'Content-Length': '256'}, media_type='application/json')
    return data
