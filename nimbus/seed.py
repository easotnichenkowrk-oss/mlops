import asyncio

from nimbus.retrieval import index_knowledge
from nimbus.store import pool


async def main():
    await pool.open(wait=True)
    try:
        await index_knowledge()
    finally:
        await pool.close()


if __name__ == '__main__':
    asyncio.run(main())
