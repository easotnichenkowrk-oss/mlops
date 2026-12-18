import asyncio
import json
import re

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()


@app.get('/v1/models')
async def models():
    return {'data': [{'id': 'test-double'}]}


@app.post('/v1/embeddings')
async def embeddings(request: Request):
    inputs = (await request.json())['input']
    if any('EMBED_FAIL' in text for text in inputs):
        return JSONResponse({'error': 'test'}, status_code=503)
    return {'data': [{'index': i, 'embedding': [1.0, *([0.0] * 1023)]} for i, _ in enumerate(inputs)]}


@app.post('/v1/chat/completions')
async def chat(request: Request):
    body = await request.json()
    context = json.loads(body['messages'][-1]['content'])
    question = context['question']
    actions = context['tool_results']
    if 'MODEL_FAIL' in question:
        return JSONResponse({'error': 'test'}, status_code=429)
    if body.get('stream'):
        result = ' / '.join(
            [fact['value'] for fact in context['memory']]
            + [str(item['result']) for item in actions]
            + ['[{document_id}@v{version}]'.format(**doc) for doc in context['knowledge']]
        ) or 'Тестовый ответ.'

        parts = [result, ' Готово.']
        if question.startswith('Проверь фактический тариф'):
            account = next(item['result'] for item in actions if item['name'] == 'get_account')
            plan = account['plan']
            parts = ['Текущий тариф компании ', f'\u2014 {plan}. [api_', 'limits@v2]']
            if 'лимит API' in question:
                parts += [' Лимит для этого тарифа составляет 600 запросов в минуту. [api_', 'limits@v2]']
        if 'CITATION_TEST' in question:
            document = context['knowledge'][0]
            key, version = document['document_id'], document['version']
            parts = ['Ответ. [know', f'ledge] [{key}@', f'v{version}] ', '[unknown@v1]\nИс', 'точник', ':']

        async def chunks():
            for content in parts:
                yield 'data: ' + json.dumps({'choices': [{'delta': {'content': content}}]}) + '\n\n'
                if 'SLOW_TEST' in question:
                    await asyncio.sleep(10)
            finish = {'choices': [{'delta': {}, 'finish_reason': 'stop'}]}
            yield 'data: ' + json.dumps(finish) + '\n\n'
            yield 'data: [DONE]\n\n'

        return StreamingResponse(chunks(), media_type='text/event-stream')
    name, args = 'finish', {}
    if 'INVALID_TOOL' in question:
        name, args = 'get_account', {'tenant_id': 'borealis'}
    elif question == 'REPEATED_READ_TEST Проверь текущий тариф. Доступен ли SAML SSO?':
        name = 'get_account'
    elif question == 'Объясни импортированную заметку NOTE-731' and not actions:
        name, args = 'search_knowledge', {'query': question}
    elif question == 'TOOL_BUDGET_TEST':
        if len(actions) < 3:
            name, args = 'search_knowledge', {'query': f'Запрос {len(actions) + 1}'}
        else:
            name, args = 'get_service_status', {'service_id': 'auth'}
    elif not actions and question == 'Как долго действует адрес для внешнего доступа в моей организации?':
        name = 'get_public_link_policy'
    elif not actions and 'NOTE-997' in question:
        name, args = 'get_ticket', {'ticket_id': 'T997'}
    elif not actions and (ticket := re.search(r'T[0-9]+', question)):
        name, args = 'get_ticket', {'ticket_id': ticket.group()}
    elif not actions and 'Подготовь' in question:
        name, args = 'prepare_ticket', {
            'service_id': 'search', 'subject': 'Сбой поиска', 'description': question,
        }
    elif not actions and 'Проверь вход' in question:
        name, args = 'get_service_status', {'service_id': 'auth'}
    elif not actions and 'тариф' in question:
        name = 'get_account'
    return {'choices': [{'message': {'content': json.dumps({'name': name, 'arguments': args})},
                         'finish_reason': 'stop'}]}
