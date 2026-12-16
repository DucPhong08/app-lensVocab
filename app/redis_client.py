from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator

import redis.asyncio as aioredis

from app.config import settings

_pools: dict[asyncio.AbstractEventLoop, aioredis.ConnectionPool] = {}
_guards: dict[asyncio.AbstractEventLoop, AsyncGenerator[None, None]] = {}


def _create_pool() -> aioredis.ConnectionPool:
    return aioredis.ConnectionPool.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        max_connections=settings.REDIS_MAX_CONNECTIONS,
        socket_connect_timeout=2.0,
        socket_timeout=3.0,
        health_check_interval=30,
    )


def _prune_closed_pools() -> None:
    for loop in [lp for lp in _pools if lp.is_closed()]:
        _pools.pop(loop, None)
        _guards.pop(loop, None)


async def _pool_guard(loop: asyncio.AbstractEventLoop) -> AsyncGenerator[None, None]:
    try:
        yield
    finally:
        _guards.pop(loop, None)
        pool = _pools.pop(loop, None)
        if pool is not None and not loop.is_closed():
            await pool.aclose()


def _register_guard(loop: asyncio.AbstractEventLoop) -> None:
    # Advance to yield so loop.shutdown_asyncgens() drains the pool before loop.close().
    guard = _pool_guard(loop)
    coro = guard.asend(None)
    try:
        coro.send(None)
    except StopIteration:
        _guards[loop] = guard
    else:
        coro.close()


def get_redis_pool() -> aioredis.ConnectionPool:
    _prune_closed_pools()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _create_pool()
    pool = _pools.get(loop)
    if pool is None:
        pool = _create_pool()
        _pools[loop] = pool
        _register_guard(loop)
    return pool


def get_redis() -> aioredis.Redis:
    return aioredis.Redis(connection_pool=get_redis_pool())


async def close_redis_pool() -> None:
    _prune_closed_pools()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    guard = _guards.pop(loop, None)
    pool = _pools.pop(loop, None)
    if guard is not None:
        await guard.aclose()
    if pool is not None:
        await pool.aclose()
