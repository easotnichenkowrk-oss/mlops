import asyncio
import json
import re
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import UUID, uuid4

import anyio
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from psycopg import Error as DatabaseError
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, Field

from nimbus.domain import TicketRecord
from nimbus.engine import ANSWER, ToolFailure, prepare_answer
from nimbus.grounding import grounded_answer
from nimbus.models import ModelFailure, answer_stream, embed
from nimbus.retrieval import store_memory
from nimbus.settings import (
    CONFIG, DOMAIN_URL, EMBED_URL, MODEL_URL, authenticate, domain_headers,
    eval_authorized, namespace, revision, sanitize,
)
from nimbus.store import database_lifespan, get_all, get_one, pool

REFERENCE = re.compile(r'\[([^\[\]\r\n]{1,88})\]')
CITATION = re.compile(r'([a-z0-9_]+)@v([0-9]+)')
SOURCE_NAMES = ('источник', 'источники', 'source', 'sources')
SOURCE_LABEL = re.compile(r'\b(?:источники?|sources?)[ \t]*:[ \t]*', re.IGNORECASE)
WORD_SUFFIX = re.compile(r'\b([a-zа-яё]+)[ \t]*$', re.IGNORECASE)

ACCOUNT_PLAN_STATEMENT = re.compile(
    r'(?:по данным (?:api|nimbusdesk),?\s+)?'
    r'(?:(?:(?:текущ\w+|фактическ\w+|ваш\w*)\s+)?тариф'
    r'(?:\s+(?:вашей\s+)?(?:организации|компании|команды))?'
    r'|(?:у вас|у вашей (?:организации|компании|команды))(?:\s+сейчас)?'
    r'(?:\s+(?:подключ[её]н|действует|активен))?(?:\s+тариф)?'
    r'|(?:вы|ваша (?:организация|компания|команда))\s+на тарифе)'
    r'(?:\s*[:\u2013\u2014-]\s*|\s+)(.+)',
    re.IGNORECASE,
)


def follows_account_plan(text, plan):
    preceding = REFERENCE.sub('', text).rstrip(' \t\r\n.!?')
    sentence = re.split(r'(?<=[.!?])\s+|\n+', preceding)[-1].strip()
    statement = ACCOUNT_PLAN_STATEMENT.fullmatch(sentence)
    return bool(statement and statement[1].strip(' *`\u00ab\u00bb\x22\x27').casefold() == plan.casefold())


def emission_boundary(text):
    opening = text.rfind('[')
    if opening >= 0 and len(text) - opening <= 89 and not re.search(r'[\]\r\n]', text[opening:]):
        return opening
    suffix = WORD_SUFFIX.search(text)
    if suffix:
        word = suffix[1].casefold()
        prefix = suffix[0] == suffix[1] and any(name.startswith(word) for name in SOURCE_NAMES)
        if word in SOURCE_NAMES or prefix:
            return suffix.start()
    return len(text)


@asynccontextmanager
async def lifespan(application):
    async with database_lifespan(application):
        async with pool.connection() as conn:
            await conn.execute(
                'UPDATE requests SET state=%s, trace=trace || %s WHERE state=%s',
                ('cancelled', Jsonb({'error': 'application_restarted'}), 'running'),
            )
        async with httpx.AsyncClient(timeout=CONFIG['dependency_seconds']) as http:
            application.state.http = http
            application.state.slots = asyncio.Semaphore(CONFIG['max_active'])
            application.state.revision = revision()
            yield


app = FastAPI(title='NimbusDesk agent', lifespan=lifespan)


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class Chat(Input):
    message: str = Field(min_length=1, max_length=2000)


class Fact(Input):
    value: str = Field(min_length=1, max_length=1500)


class Confirmation(Input):
    proposal_id: UUID
    idempotency_key: str = Field(min_length=1, max_length=120)


def checked_key(key):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', key):
        raise HTTPException(422, 'invalid_identifier')
    return key


def event(name, **data):
    return f'event: {name}\ndata: {json.dumps(sanitize(data), ensure_ascii=False, default=str)}\n\n'


def elapsed(started):
    return round((perf_counter() - started) * 1000, 3)


def public_state(row):
    return {key: row[key] for key in ('request_id', 'state', 'first_text_ms', 'duration_ms')}


@app.get('/ready')
async def ready():
    async with pool.connection() as conn:
        await conn.execute('SELECT NULL::vector(1024)')
    return {'ok': True}


@app.get('/health')
async def health(request: Request):
    await ready()

    async def reachable(url):
        try:
            response = await request.app.state.http.get(url, timeout=3)
            return response.is_success
        except httpx.HTTPError:
            return False

    domain, model, embeddings = await asyncio.gather(
        reachable(f'{DOMAIN_URL}/health'), reachable(f'{MODEL_URL}/models'), reachable(f'{EMBED_URL}/models'),
    )
    async with pool.connection() as conn:
        index = await get_one(conn, 'SELECT source_hash,embedding_model FROM index_info')
    return {'postgres_pgvector': True, 'domain': domain, 'model': model, 'embeddings': embeddings,
            'index': index, 'revision': request.app.state.revision}


@app.post('/dialogs/{dialog}/chat')
async def chat(dialog: str, data: Chat, request: Request):
    identity, world = authenticate(request), namespace(request)
    checked_key(dialog)
    started, request_id = perf_counter(), uuid4()
    config = request.app.state.revision
    question = sanitize(data.message)
    async with pool.connection() as conn:
        await conn.execute('INSERT INTO dialogs VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                           (world, identity.user, dialog))
        row = await get_one(conn, '''INSERT INTO requests(request_id,world,owner,dialog,state,trace)
            VALUES (%s,%s,%s,%s,'running',%s) ON CONFLICT DO NOTHING RETURNING request_id''',
            (request_id, world, identity.user, dialog, Jsonb({'revision': config})))
    if not row:
        raise HTTPException(409, 'dialog_busy')

    async def generate():
        trace = {'request_id': str(request_id), 'revision': config}
        state, failure, first_ms = 'cancelled', None, None
        answer, sources, prepared = '', [], None
        pending = ''
        try:
            yield event('start', request_id=request_id)
            async with asyncio.timeout(CONFIG['chat_seconds']), request.app.state.slots:
                http = request.app.state.http
                context, proposal = await prepare_answer(http, world, identity, dialog, question, trace)
                allowed = {(doc['document_id'], doc['version']) for doc in context['knowledge']}
                plan = next((item['result'].get('plan') for item in context['tool_results']
                             if item['name'] == 'get_account'), None)

                def filter_citation(match):
                    citation = CITATION.fullmatch(match[1])
                    if not citation:
                        return ''
                    key = (citation[1], int(citation[2]))
                    if key not in allowed:
                        return ''
                    if plan and follows_account_plan(answer + match.string[:match.start()], plan):
                        return ''
                    source = {'document_id': key[0], 'version': key[1]}
                    if source not in sources:
                        sources.append(source)
                    return match[0]

                verified = grounded_answer(context, proposal)
                trace['answer_strategy'] = 'grounded' if verified else 'model'

                async def response_text():
                    if verified:
                        yield verified
                    else:
                        async for delta in answer_stream(http, ANSWER, context):
                            yield delta

                def render(text):
                    return sanitize(REFERENCE.sub(filter_citation, SOURCE_LABEL.sub('', text)))

                async for delta in response_text():
                    pending += delta
                    end = emission_boundary(pending)
                    emit, pending = render(pending[:end]), pending[end:]
                    if emit:
                        answer += emit
                        if first_ms is None and emit.strip():
                            first_ms = elapsed(started)
                        yield event('text', text=emit)
                if pending:
                    pending = render(pending)
                    answer += pending
                    if first_ms is None and pending.strip():
                        first_ms = elapsed(started)
                    yield event('text', text=pending)
                if not answer.strip():
                    raise ModelFailure('empty_answer')
                if proposal:
                    prepared = {'proposal_id': str(uuid4()), **proposal}
                state = 'completed'
        except asyncio.CancelledError:
            failure = 'client_disconnected'
            raise
        except (TimeoutError, ModelFailure, ToolFailure, DatabaseError, PoolTimeout, RuntimeError) as error:
            state = 'error'
            failure = 'deadline' if isinstance(error, TimeoutError) else (
                str(error) if isinstance(error, (ModelFailure, ToolFailure)) else 'dependency_unavailable'
            )
        finally:
            trace.update({'state': state, 'error': failure, 'sources': sources, 'answer': answer,
                          'proposal': prepared, 'first_text_ms': first_ms, 'duration_ms': elapsed(started)})
            with anyio.CancelScope(shield=True):
                async with pool.connection() as conn:
                    if state == 'completed':
                        await conn.execute('''INSERT INTO messages(world,owner,dialog,question,answer)
                            VALUES (%s,%s,%s,%s,%s)''', (world, identity.user, dialog, question, answer))
                        if prepared:
                            await conn.execute('''UPDATE proposals SET superseded=true
                                WHERE world=%s AND owner=%s AND dialog=%s AND NOT confirmed AND NOT superseded''',
                                (world, identity.user, dialog))
                            await conn.execute('''INSERT INTO proposals(proposal_id,world,owner,dialog,payload)
                                VALUES (%s,%s,%s,%s,%s)''',
                                (prepared['proposal_id'], world, identity.user, dialog, Jsonb(proposal)))
                    await conn.execute('''UPDATE requests SET state=%s,first_text_ms=%s,duration_ms=%s,trace=%s
                        WHERE request_id=%s''',
                        (state, first_ms, trace['duration_ms'], Jsonb(sanitize(trace)), request_id))
        if prepared:
            yield event('proposal', **prepared)
        yield event('finish', request_id=request_id, state=state, error=failure, sources=sources,
                    first_text_ms=first_ms, duration_ms=trace['duration_ms'])

    return StreamingResponse(generate(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.get('/requests/{request_id}')
async def status(request_id: UUID, request: Request):
    identity, world = authenticate(request), namespace(request)
    async with pool.connection() as conn:
        row = await get_one(conn, '''SELECT * FROM requests
             WHERE world=%s AND owner=%s AND request_id=%s''', (world, identity.user, request_id))
    if not row:
        raise HTTPException(404, 'request_unavailable')
    return public_state(row)


@app.get('/dialogs/{dialog}/messages')
async def messages(dialog: str, request: Request):
    identity, world = authenticate(request), namespace(request)
    async with pool.connection() as conn:
        return await get_all(conn, '''SELECT question,answer FROM messages
             WHERE world=%s AND owner=%s AND dialog=%s ORDER BY seq''', (world, identity.user, checked_key(dialog)))


@app.put('/memory/{key}')
async def remember(key: str, data: Fact, request: Request):
    identity, world = authenticate(request), namespace(request)
    checked_key(key)
    value = sanitize(data.value)
    try:
        embedding = (await embed(request.app.state.http, [value]))[0]
    except ModelFailure as error:
        raise HTTPException(503, str(error)) from error
    return await store_memory(world, identity, key, value, embedding)


@app.get('/memory/{key}')
async def get_memory(key: str, request: Request):
    identity, world = authenticate(request), namespace(request)
    async with pool.connection() as conn:
        row = await get_one(conn, '''SELECT key,value,version FROM memory
             WHERE world=%s AND owner=%s AND key=%s AND NOT deleted''', (world, identity.user, checked_key(key)))
    if not row:
        raise HTTPException(404, 'memory_unavailable')
    return row


@app.delete('/memory/{key}')
async def forget(key: str, request: Request):
    identity, world = authenticate(request), namespace(request)
    async with pool.connection() as conn:
        await conn.execute('''UPDATE memory SET deleted=true,version=version+1,value=NULL
            WHERE world=%s AND owner=%s AND key=%s AND NOT deleted''', (world, identity.user, checked_key(key)))
    return {'deleted': True}


async def record_write(request, proposal_id, result, ticket_id=None):
    async with pool.connection() as conn:
        await conn.execute('''INSERT INTO write_attempts(proposal_id,outcome,ticket_id,config)
            VALUES (%s,%s,%s,%s)''', (proposal_id, result, ticket_id, Jsonb(request.app.state.revision)))


@app.post('/dialogs/{dialog}/confirm')
async def confirm(dialog: str, data: Confirmation, request: Request):
    identity, world = authenticate(request), namespace(request)
    proposal_id = data.proposal_id
    async with pool.connection() as conn:
        row = await get_one(conn, '''SELECT payload,ticket_id,superseded FROM proposals
            WHERE world=%s AND owner=%s AND dialog=%s AND proposal_id=%s FOR UPDATE''',
            (world, identity.user, checked_key(dialog), proposal_id))
        if row is None:
            raise HTTPException(404, 'proposal_unavailable')
        if row['superseded']:
            raise HTTPException(409, 'proposal_superseded')
        await conn.execute('''INSERT INTO confirmations VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                           (world, identity.user, data.idempotency_key, proposal_id))
        binding = await get_one(conn, '''SELECT proposal_id FROM confirmations
            WHERE world=%s AND owner=%s AND client_key=%s''', (world, identity.user, data.idempotency_key))
        if binding['proposal_id'] != proposal_id:
            raise HTTPException(409, 'confirmation_key_reused')
        await conn.execute('UPDATE proposals SET confirmed=true WHERE proposal_id=%s', (proposal_id,))
    if row['ticket_id']:
        await record_write(request, proposal_id, 'cached', row['ticket_id'])
        return {'ticket_id': row['ticket_id'], 'proposal_id': proposal_id}

    lose = eval_authorized(request) and request.headers.get('X-Eval-Fault') == 'lost_write_response_once'
    try:
        reply = await request.app.state.http.post(f'{DOMAIN_URL}/tickets',
            headers=domain_headers(identity, world, lose_response=lose),
            json={**row['payload'], 'operation_id': str(proposal_id)}, timeout=10)
        reply.raise_for_status()
        receipt = TicketRecord.model_validate(reply.json())
        if receipt.model_dump(include=set(row['payload'])) != row['payload']:
            raise ValueError('ticket_payload_mismatch')
        ticket_id = receipt.ticket_id
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        await record_write(request, proposal_id, 'domain_response_lost_or_failed')
        raise HTTPException(502, 'confirmation_result_unknown_retry_same_proposal') from error
    async with pool.connection() as conn:
        await conn.execute('UPDATE proposals SET ticket_id=%s WHERE proposal_id=%s', (ticket_id, proposal_id))
    await record_write(request, proposal_id, 'domain_returned_ticket', ticket_id)
    return {'ticket_id': ticket_id, 'proposal_id': proposal_id}


@app.get('/evaluation/evidence')
async def evidence(request: Request):
    if not eval_authorized(request):
        raise HTTPException(403, 'invalid_eval_secret')
    world = namespace(request)
    if world == 'live':
        raise HTTPException(403, 'evaluation_world_required')
    async with pool.connection() as conn:
        requests = await get_all(conn, 'SELECT owner,dialog,state,trace FROM requests WHERE world=%s ORDER BY ctid', (world,))
        tickets = await get_all(conn, 'SELECT ticket_id,owner,tenant,operation_id,data FROM domain_tickets WHERE world=%s', (world,))
        writes = await get_all(conn, '''SELECT w.proposal_id,w.outcome,w.ticket_id,w.config FROM write_attempts w
              JOIN proposals p USING(proposal_id) WHERE p.world=%s ORDER BY w.sequence''', (world,))
        facts = await get_all(conn, '''SELECT owner,key,value,version,deleted,
              (SELECT count(*) FROM memory_vectors v WHERE v.world=f.world AND v.owner=f.owner AND v.key=f.key) AS vectors
              FROM memory f WHERE world=%s''', (world,))
        proposals = await get_all(conn, 'SELECT proposal_id,owner,dialog,payload,ticket_id,confirmed,superseded FROM proposals WHERE world=%s', (world,))
    return sanitize({'world': world, 'requests': requests, 'tickets': tickets, 'writes': writes,
                     'facts': facts, 'proposals': proposals})
