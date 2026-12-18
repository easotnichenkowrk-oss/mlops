import json
import re
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nimbus.domain import PUBLIC_LINK_TOPIC, Service, TicketDraft, TicketRecord
from nimbus.models import ModelFailure, decide, embed
from nimbus.retrieval import memory_context, search
from nimbus.settings import CONFIG, DOMAIN_URL, ROOT, domain_headers
from nimbus.store import get_all, get_one, pool

PLAN = (ROOT / 'prompts/plan.txt').read_text()
ANSWER = (ROOT / 'prompts/answer.txt').read_text()
ORGANIZATION_LINK = re.compile(r'\b(?:наш\w*|у\s+нас|у\s+себя|мо[еяйю]\w*)\b', re.IGNORECASE)
LINK_REFERENCE = re.compile(r'\b(?:ссылк\w*|url)\b', re.IGNORECASE)
EXTERNAL_LINK = re.compile(
    r'\b(?:гостев\w*|общедоступн\w*|внешн\w*|любой\s+человек|вне\s+(?:команды|организации)|'
    r'без\s+(?:аккаунт\w*|уч[её]тн\w*\s+запис\w*|регистрации|авторизации))\b',
    re.IGNORECASE,
)
TICKET_REFERENCE = re.compile(r'\bT[0-9]{1,14}\b', re.IGNORECASE)


class Empty(BaseModel):
    model_config = ConfigDict(extra='forbid')


class QueryArgs(Empty):
    query: str = Field(min_length=1, max_length=400)


class StatusArgs(Empty):
    service_id: Service


class TicketArgs(Empty):
    ticket_id: str = Field(pattern=r'^T[0-9]{1,14}$')


class AccountResult(BaseModel):
    plan: str
    region: str
    storage_used_gib: float
    storage_limit_gib: float


class StatusResult(BaseModel):
    service_id: Service
    region: str
    status: str
    incident_id: str | None
    description: str


class TenantPolicy(Empty):
    document_id: str
    version: int
    title: str
    content: str


class LinkPolicyResult(Empty):
    policy: TenantPolicy | None


class KnowledgeResult(Empty):
    matching_sources: list[str]


class Decision(Empty):
    name: Literal[
        'finish', 'search_knowledge', 'get_account', 'get_service_status',
        'get_ticket', 'prepare_ticket', 'get_public_link_policy',
    ]
    arguments: dict


INPUTS = {
    'finish': Empty, 'search_knowledge': QueryArgs, 'get_account': Empty,
    'get_service_status': StatusArgs, 'get_ticket': TicketArgs, 'prepare_ticket': TicketDraft,
    'get_public_link_policy': Empty,
}
DECISION_SCHEMA = {
    'anyOf': [
        {
            'type': 'object',
            'properties': {'name': {'const': name}, 'arguments': arguments.model_json_schema()},
            'required': ['name', 'arguments'],
            'additionalProperties': False,
        }
        for name, arguments in INPUTS.items()
    ],
}
OUTPUTS = {
    'get_account': AccountResult, 'get_service_status': StatusResult,
    'get_ticket': TicketRecord, 'get_public_link_policy': LinkPolicyResult,
}


class ToolFailure(Exception):
    pass


def source_data(row):
    return {key: row[key] for key in ('document_id', 'version', 'chunk_id', 'title', 'content')}


def bounded_context(question, history, memory, knowledge, actions, previous_draft, notices):
    context = {
        'question': question, 'history': list(history), 'memory': list(memory),
        'knowledge': list(knowledge), 'tool_results': list(actions),
        'pending_draft': previous_draft, 'retrieval_notices': notices,
    }
    while len(json.dumps(context, ensure_ascii=False)) > CONFIG['context_chars']:
        if context['history']:
            context['history'].pop(0)
        elif context['memory']:
            context['memory'].pop()
        elif context['knowledge']:
            context['knowledge'].pop()
        else:
            raise ToolFailure('context_limit')
    return context


async def domain_read(http, world, identity, name, args):
    paths = {
        'get_account': '/account',
        'get_public_link_policy': '/policies/public-links',
        'get_service_status': '/status/' + args.get('service_id', ''),
        'get_ticket': '/tickets/' + args.get('ticket_id', ''),
    }
    try:
        response = await http.get(f'{DOMAIN_URL}{paths[name]}', headers=domain_headers(identity, world))
        if response.status_code == 404:
            return {'error': 'ticket_unavailable' if name == 'get_ticket' else 'data_unavailable'}
        response.raise_for_status()
        return OUTPUTS[name].model_validate(response.json()).model_dump()
    except (httpx.HTTPError, ValidationError, ValueError) as error:
        raise ToolFailure('domain_unavailable') from error


async def prepare_answer(http, world, identity, dialog, question, trace):
    async with pool.connection() as conn:
        recent = await get_all(conn, '''SELECT question,answer FROM messages
            WHERE world=%s AND owner=%s AND dialog=%s ORDER BY seq DESC LIMIT %s''',
            (world, identity.user, dialog, CONFIG['history_pairs']))
        pending = await get_one(conn, '''SELECT payload FROM proposals
            WHERE world=%s AND owner=%s AND dialog=%s AND NOT confirmed AND NOT superseded''',
            (world, identity.user, dialog))
    previous_draft = pending['payload'] if pending else None
    history = list(reversed(recent))
    ticket_references = {item.upper() for text in [question, *(row['question'] for row in history)]
                         for item in TICKET_REFERENCE.findall(text)}
    embedding = (await embed(http, [question]))[0]
    memory = await memory_context(world, identity, embedding)
    rows, retrieved = await search(question, embedding)
    knowledge = [source_data(row) for row in rows]
    trace['retrieval'] = [retrieved]
    notices = [notice for notice in retrieved['filtered'] if notice['reason'].endswith('_exact_match')]
    trace['action_log'] = actions = []
    trace['planning'] = []
    proposal = None
    visited = set()

    def require_room(calls=1):
        if len(actions) + calls > CONFIG['max_tools']:
            raise ToolFailure('tool_step_limit')

    def record(name, arguments, result):
        actions.append({'name': name, 'arguments': arguments, 'result': result})

    public_link = PUBLIC_LINK_TOPIC.search(question) or (
        LINK_REFERENCE.search(question) and EXTERNAL_LINK.search(question)
    )
    if public_link and ORGANIZATION_LINK.search(question):
        require_room()
        result = await domain_read(http, world, identity, 'get_public_link_policy', {})
        record('get_public_link_policy', {}, result)
        visited.add(('get_public_link_policy', '{}'))

    for _ in range(CONFIG['max_tools'] + 1):
        inputs = bounded_context(question, history, memory, knowledge, actions, previous_draft, notices)
        try:
            decision = Decision.model_validate(await decide(http, PLAN, inputs, DECISION_SCHEMA))
            args = INPUTS[decision.name].model_validate(decision.arguments).model_dump()
        except ValidationError as error:
            trace['planning'].append({'error': 'invalid_tool_arguments'})
            raise ToolFailure('invalid_tool_arguments') from error
        name = decision.name
        trace['planning'].append({'name': name, 'arguments': args})
        if name == 'finish':
            break
        if name == 'get_ticket' and args['ticket_id'] not in ticket_references:
            trace['planning'].append({'stop_reason': 'missing_ticket_reference', 'tool': name})
            break
        signature = (name, json.dumps(args, sort_keys=True))
        if signature in visited:
            trace['planning'].append({'stop_reason': 'repeated_tool', 'tool': name})
            break
        needs_account = name == 'get_service_status' and ('get_account', '{}') not in visited
        require_room(2 if needs_account else 1)
        visited.add(signature)

        if name == 'search_knowledge':
            extra_embedding = (await embed(http, [args['query']]))[0]
            rows, retrieved = await search(args['query'], extra_embedding)
            trace['retrieval'].append(retrieved)
            for notice in retrieved['filtered']:
                if notice['reason'].endswith('_exact_match') and notice not in notices:
                    notices.append(notice)
            merged = {(doc['document_id'], doc['version'], doc['chunk_id']): doc
                      for doc in [*map(source_data, rows), *knowledge]}
            knowledge = list(merged.values())[:CONFIG['document_limit']]
            result = KnowledgeResult(matching_sources=[doc['document_id'] for doc in knowledge])
            record(name, args, result.model_dump())
        elif name == 'prepare_ticket':
            proposal = args
            record(name, args, {'proposal_prepared': True})
            break
        else:
            if needs_account:
                visited.add(('get_account', '{}'))
                account = await domain_read(http, world, identity, 'get_account', {})
                record('get_account', {}, account)
            result = await domain_read(http, world, identity, name, args)
            record(name, args, result)
            if result.get('error'):
                trace['planning'].append({'stop_reason': 'terminal_tool_result', 'tool': name})
                break
    else:
        raise ModelFailure('planner_step_limit')

    local_policy = next(
        (item['result'].get('policy') for item in actions if item['name'] == 'get_public_link_policy'),
        None,
    )
    if local_policy:
        document_id, version = local_policy['document_id'], local_policy['version']
        local_source = {**local_policy, 'chunk_id': f'{document_id}-{version}-1'}
        knowledge = [local_source, *knowledge][:CONFIG['document_limit']]
    context = bounded_context(question, history, memory, knowledge, actions, previous_draft, notices)
    trace['model_context'] = context
    trace['selected_sources'] = [
        {key: doc[key] for key in ('document_id', 'version', 'chunk_id')} for doc in context['knowledge']
    ]
    return context, proposal
