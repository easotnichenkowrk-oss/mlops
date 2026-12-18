import json
import math

import httpx

from nimbus.settings import CONFIG, EMBED_URL, MODEL_URL


class ModelFailure(Exception):
    pass


def vector(values) -> str:
    if len(values) != CONFIG['embedding_dimensions'] or not all(
        isinstance(value, (int, float)) and math.isfinite(value) for value in values
    ):
        raise ModelFailure('invalid_embedding')
    return json.dumps(values, separators=(',', ':'), allow_nan=False)


async def embed(http, texts: list[str]) -> list[str]:
    try:
        response = await http.post(
            f'{EMBED_URL}/embeddings', json={'model': CONFIG['embedding_model'], 'input': texts},
        )
        response.raise_for_status()
        rows = sorted(response.json()['data'], key=lambda item: item['index'])
        if [row['index'] for row in rows] != list(range(len(texts))):
            raise ModelFailure('incomplete_embeddings')
        return [vector(row['embedding']) for row in rows]
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
        raise ModelFailure('embedding_unavailable') from error


def completion_payload(system: str, data: dict, max_tokens: int) -> dict:
    return {
        'model': CONFIG['chat_model'], 'temperature': CONFIG['temperature'],
        'seed': CONFIG['seed'], 'max_tokens': max_tokens,
        'messages': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': json.dumps(data, ensure_ascii=False)},
        ],
    }


async def decide(http, system, data, schema):
    payload = completion_payload(system, data, CONFIG['planner_tokens'])
    payload['response_format'] = {
        'type': 'json_schema', 'json_schema': {'name': 'agent_action', 'schema': schema, 'strict': True},
    }
    try:
        response = await http.post(f'{MODEL_URL}/chat/completions', json=payload)
        response.raise_for_status()
        choice = response.json()['choices'][0]
        if choice.get('finish_reason') == 'length':
            raise ModelFailure('planner_output_limit')
        return json.loads(choice['message']['content'])
    except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as error:
        raise ModelFailure('planner_unavailable') from error


async def answer_stream(http, system, data):
    payload = {**completion_payload(system, data, CONFIG['answer_tokens']), 'stream': True}
    finished = None
    try:
        async with http.stream('POST', f'{MODEL_URL}/chat/completions', json=payload) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith('data: '):
                    continue
                raw = line[6:]
                if raw == '[DONE]':
                    break
                for choice in json.loads(raw)['choices']:
                    finished = choice.get('finish_reason') or finished
                    if text := choice.get('delta', {}).get('content'):
                        yield text
        if finished != 'stop':
            raise ModelFailure('incomplete_answer')
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
        raise ModelFailure('answer_unavailable') from error
