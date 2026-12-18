import os
from contextlib import asynccontextmanager

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from nimbus.settings import ROOT

pool = AsyncConnectionPool(
    os.environ['DATABASE_URL'], open=False, min_size=1, max_size=12,
    kwargs={'row_factory': dict_row}, timeout=7,
)


@asynccontextmanager
async def database_lifespan(application):
    await pool.open(wait=True)
    try:
        async with pool.connection() as conn:
            await conn.execute('SELECT pg_advisory_xact_lock(310901)')
            await conn.execute((ROOT / 'nimbus/schema.sql').read_text())
        yield
    finally:
        await pool.close()


async def get_one(conn, sql, args=()):
    return await (await conn.execute(sql, args)).fetchone()


async def get_all(conn, sql, args=()):
    return await (await conn.execute(sql, args)).fetchall()
