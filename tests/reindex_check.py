import asyncio
import json
import os
from pathlib import Path

from nimbus.retrieval import index_knowledge
from nimbus.settings import ROOT
from nimbus.store import get_all, get_one, pool


async def run():
    assert os.getenv('TEST_MODE') == '1'
    original = ROOT / 'data/knowledge.jsonl'
    modified = ROOT / 'nimbus/reindex-test.jsonl'
    rows = [json.loads(line) for line in original.read_text().splitlines()]
    document = next(doc for doc in rows if doc['document_id'] == 'upload_limits' and doc['status'] == 'current')
    document.update(version=3, text='Проверочный изменённый лимит Team - 2048 МиБ.')
    modified.write_text(''.join(json.dumps(doc, ensure_ascii=False) + '\n' for doc in rows))
    await pool.open(wait=True)
    try:
        initial = await index_knowledge()
        assert await index_knowledge() == initial
        async with pool.connection() as conn:
            assert (await get_one(conn, 'SELECT count(*) AS n FROM chunks'))['n'] == initial['chunks']
            nonpublic = await get_one(conn, 'SELECT count(*) AS n FROM documents WHERE document_id=%s', ('aurora_rules',))
            assert nonpublic['n'] == 0
        await index_knowledge(modified)
        async with pool.connection() as conn:
            chunks = await get_all(conn, 'SELECT version,content FROM chunks WHERE document_id=%s', ('upload_limits',))
        assert len(chunks) == 1 and chunks[0]['version'] == 3 and '2048' in chunks[0]['content'], chunks
    finally:
        await index_knowledge()
        await pool.close()
        modified.unlink(missing_ok=True)


if __name__ == '__main__':
    asyncio.run(run())
