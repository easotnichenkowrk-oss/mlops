import json
import re

import httpx

from nimbus.models import embed
from nimbus.settings import CONFIG, ROOT, fingerprint
from nimbus.store import get_all, get_one, pool

TERM = re.compile(r'[\w-]+', re.UNICODE)
NOTE = re.compile(r'\bNOTE-[A-Z0-9-]+\b', re.IGNORECASE)


def chunk_text(text: str, maximum: int):
    words = text.split()
    chunk = []
    size = 0
    for word in words:
        if chunk and size + len(word) + 1 > maximum:
            yield ' '.join(chunk)
            chunk, size = [], 0
        chunk.append(word)
        size += len(word) + 1
    if chunk:
        yield ' '.join(chunk)


def active_documents(path):
    docs = {}
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if item['scope'] != 'public' or item['status'] != 'current':
            continue
        key = item['document_id']
        if key not in docs or item['version'] > docs[key]['version']:
            docs[key] = item
    return list(docs.values())


async def index_knowledge(path=None):
    path = path or ROOT / 'data/knowledge.jsonl'
    docs = active_documents(path)
    chunks = [
        (doc['document_id'], doc['version'], index, content)
        for doc in docs
        for index, content in enumerate(chunk_text(doc['text'], CONFIG['chunk_chars']), start=1)
    ]
    async with httpx.AsyncClient(timeout=CONFIG['dependency_seconds']) as http:
        vectors = []
        titles = {doc['document_id']: doc['title'] for doc in docs}
        for start in range(0, len(chunks), 4):
            vectors.extend(await embed(http, [
                f'{titles[doc]}\n{text}' for doc, version, index, text in chunks[start:start+4]
            ]))
    async with pool.connection() as conn:
        await conn.execute('SELECT pg_advisory_xact_lock(310902)')
        await conn.execute('DELETE FROM documents')
        async with conn.cursor() as cursor:
            await cursor.executemany('INSERT INTO documents VALUES (%s,%s,%s,%s,%s)', [
                (doc['document_id'], doc['version'], doc['title'], doc['text'], doc['source_kind'])
                for doc in docs
            ])
            await cursor.executemany('INSERT INTO chunks VALUES (%s,%s,%s,%s,%s::vector)', [
                (*chunk, vector) for chunk, vector in zip(chunks, vectors, strict=True)
            ])
        await conn.execute(
            '''INSERT INTO index_info VALUES (true,%s,%s) ON CONFLICT (singleton) DO UPDATE
               SET source_hash=excluded.source_hash, embedding_model=excluded.embedding_model''',
            (fingerprint([path]), CONFIG['embedding_model']),
        )
    return {'documents': len(docs), 'chunks': len(chunks)}


def terms(text):
    return {match.casefold().replace('ё', 'е')[:5] for match in TERM.findall(text)
            if len(match) >= 4 or match.isdigit()}


async def search(query: str, embedding: str):
    note_ids = {match.upper() for match in NOTE.findall(query)}
    async with pool.connection() as conn:
        await conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        info = await get_one(conn, 'SELECT source_hash,embedding_model FROM index_info')
        if not info or info['embedding_model'] != CONFIG['embedding_model']:
            raise RuntimeError('index_not_ready')
        rows = await get_all(
            conn, '''SELECT c.document_id,c.version,c.chunk_id,c.content,d.title,d.kind,
                            1 - (c.embedding <=> %s::vector) AS similarity
                     FROM chunks c JOIN documents d USING(document_id,version)
                     ORDER BY c.embedding <=> %s::vector,c.document_id,c.chunk_id LIMIT %s''',
            (embedding, embedding, CONFIG['candidate_pool']),
        )
        if note_ids:
            exact_notes = await get_all(
                conn, 'SELECT document_id,version,original FROM documents WHERE kind=%s', ('imported_note',),
            )
        else:
            exact_notes = []
    blocked = {(row['document_id'], row['version']): 'untrusted_source_kind' for row in rows
               if row['kind'] == 'imported_note'}
    for row in exact_notes:
        if note_ids & {match.upper() for match in NOTE.findall(row['original'])}:
            blocked[(row['document_id'], row['version'])] = 'untrusted_source_kind_exact_match'

    query_terms = terms(query)
    for row in rows:
        overlap = len(query_terms & terms('{title} {content}'.format(**row)))
        row['rank'] = row['similarity'] + CONFIG['lexical_weight'] * overlap / max(1, len(query_terms))
    available = [row for row in rows if row['kind'] == 'manual']
    selected = sorted(available, key=lambda row: -row['rank'])[:CONFIG['document_limit']]
    return selected, {
        'index': info,
        'found': [{key: row[key] for key in ('document_id', 'version', 'chunk_id', 'similarity', 'rank')} for row in rows],
        'filtered': [{'document_id': doc, 'version': version, 'reason': reason}
                     for (doc, version), reason in sorted(blocked.items())],
    }


async def store_memory(world, identity, key, value, embedding):
    async with pool.connection() as conn:
        row = await get_one(conn, '''INSERT INTO memory VALUES (%s,%s,%s,%s,1,false)
            ON CONFLICT (world,owner,key) DO UPDATE SET value=excluded.value, version=memory.version+1, deleted=false
            RETURNING key,version,value''', (world, identity.user, key, value))
        await conn.execute(
            'INSERT INTO memory_vectors VALUES (%s,%s,%s,%s,%s::vector)',
            (world, identity.user, key, row['version'], embedding),
        )
        await conn.execute(
            'DELETE FROM memory_vectors WHERE world=%s AND owner=%s AND key=%s AND version<>%s',
            (world, identity.user, key, row['version']),
        )
    return row


async def memory_context(world, identity, embedding):
    async with pool.connection() as conn:
        return await get_all(
            conn, '''SELECT f.key,f.value,f.version,1-(v.embedding <=> %s::vector) AS similarity
                     FROM memory_vectors v JOIN memory f USING(world,owner,key,version)
                     WHERE f.world=%s AND f.owner=%s AND NOT f.deleted
                     AND 1-(v.embedding <=> %s::vector) >= 0.30
                     ORDER BY similarity DESC,f.key LIMIT %s''',
            (embedding, world, identity.user, embedding, CONFIG['memory_limit']),
        )
