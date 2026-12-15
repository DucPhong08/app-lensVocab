from __future__ import annotations

import asyncio
import gc
import socket
import threading
import unittest
import warnings
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from starlette.testclient import TestClient

from app import redis_client
from app.main import app


class RedisClientLoopSafetyTests(unittest.TestCase):
    def setUp(self):
        redis_client._pools.clear()
        redis_client._guards.clear()

    def tearDown(self):
        redis_client._pools.clear()
        redis_client._guards.clear()

    def test_pools_are_isolated_per_event_loop_and_drained_before_loop_close(self):
        created = []

        def fake_from_url(*args, **kwargs):
            pool = MagicMock()
            pool.aclose = AsyncMock()
            created.append(pool)
            return pool

        with patch.object(
            redis_client.aioredis.ConnectionPool, "from_url", side_effect=fake_from_url
        ):

            async def grab_pool():
                first = redis_client.get_redis_pool()
                second = redis_client.get_redis_pool()
                self.assertIs(first, second)
                return first

            pool_one = asyncio.run(grab_pool())
            pool_one.aclose.assert_awaited_once()
            self.assertEqual(redis_client._pools, {})

            pool_two = asyncio.run(grab_pool())
            self.assertIsNot(pool_one, pool_two)
            pool_two.aclose.assert_awaited_once()
            self.assertEqual(redis_client._pools, {})
            self.assertEqual(len(created), 2)

    def test_get_redis_pool_outside_running_loop_does_not_pollute_pool_map(self):
        with patch.object(
            redis_client.aioredis.ConnectionPool, "from_url", return_value=MagicMock()
        ) as from_url:
            pool = redis_client.get_redis_pool()
            self.assertIsNotNone(pool)
            from_url.assert_called_once()
            self.assertEqual(redis_client._pools, {})

    def test_close_redis_pool_drops_closed_entries_and_closes_open_pool(self):
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        closed_pool = MagicMock()
        closed_pool.aclose = AsyncMock()
        open_pool = MagicMock()
        open_pool.aclose = AsyncMock()

        redis_client._pools[closed_loop] = closed_pool

        async def exercise():
            loop = asyncio.get_running_loop()
            redis_client._pools[loop] = open_pool
            await redis_client.close_redis_pool()

        asyncio.run(exercise())
        closed_pool.aclose.assert_not_awaited()
        open_pool.aclose.assert_awaited_once()
        self.assertEqual(redis_client._pools, {})

    def test_ephemeral_http_request_without_lifespan_closes_pool_before_loop_exit(self):
        created = []

        def fake_from_url(*args, **kwargs):
            pool = MagicMock()
            pool.aclose = AsyncMock()
            created.append(pool)
            return pool

        fake_redis = MagicMock()
        fake_redis.ping = AsyncMock(return_value=True)
        fake_motor = MagicMock()
        fake_motor.admin.command = AsyncMock(return_value={"ok": 1})

        with (
            patch.object(
                redis_client.aioredis.ConnectionPool, "from_url", side_effect=fake_from_url
            ),
            patch("app.redis_client.aioredis.Redis", return_value=fake_redis),
            patch("app.main.get_motor_client", return_value=fake_motor),
        ):
            client = TestClient(app)
            res = client.get("/health/ready")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json(), {"status": "ready"})
            self.assertIn("x-process-time", res.headers)
            self.assertEqual(len(created), 1)
            created[0].aclose.assert_awaited_once()
            self.assertEqual(redis_client._pools, {})

    def test_concurrent_asgi_requests_without_lifespan_share_pool_until_loop_shutdown(self):
        created = []
        gate = None

        def fake_from_url(*args, **kwargs):
            pool = MagicMock()
            pool.aclose = AsyncMock()
            created.append(pool)
            return pool

        class CoordinatedRedis:
            def __init__(self, connection_pool):
                self.pool = connection_pool

            async def ping(self):
                # Pool must remain open while sibling concurrent requests are still in flight.
                self.pool.aclose.assert_not_awaited()
                await gate.wait()
                self.pool.aclose.assert_not_awaited()
                return True

        fake_motor = MagicMock()
        fake_motor.admin.command = AsyncMock(return_value={"ok": 1})

        async def run_concurrent():
            nonlocal gate
            gate = asyncio.Event()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                first = asyncio.create_task(client.get("/health/ready"))
                second = asyncio.create_task(client.get("/health/ready"))
                await asyncio.sleep(0.01)
                gate.set()
                r1, r2 = await asyncio.gather(first, second)
                self.assertEqual((r1.status_code, r2.status_code), (200, 200))
                self.assertEqual(len(created), 1)
                created[0].aclose.assert_not_awaited()

        with (
            patch.object(
                redis_client.aioredis.ConnectionPool, "from_url", side_effect=fake_from_url
            ),
            patch("app.redis_client.aioredis.Redis", side_effect=CoordinatedRedis),
            patch("app.main.get_motor_client", return_value=fake_motor),
        ):
            asyncio.run(run_concurrent())
            self.assertEqual(len(created), 1)
            created[0].aclose.assert_awaited_once()
            self.assertEqual(redis_client._pools, {})

    def test_isolated_asyncio_test_case_closes_real_tcp_socket_without_resource_warning(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv.settimeout(0.1)
        port = srv.getsockname()[1]
        stopped = False

        def serve():
            while not stopped:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    continue

                def handle(sock: socket.socket):
                    try:
                        while data := sock.recv(4096):
                            replies = [
                                b"+PONG\r\n" if b"PING" in part.upper() else b"+OK\r\n"
                                for part in data.split(b"*")[1:]
                            ]
                            sock.sendall(b"".join(replies) or b"+PONG\r\n")
                    except OSError:
                        pass
                    finally:
                        sock.close()

                threading.Thread(target=handle, args=(conn,), daemon=True).start()

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()

        class DirectServiceRedisCase(unittest.IsolatedAsyncioTestCase):
            async def test_ping_without_manual_pool_teardown(self):
                with patch.object(
                    redis_client.settings, "REDIS_URL", f"redis://127.0.0.1:{port}/0"
                ):
                    assert await redis_client.get_redis().ping() is True

        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                suite = unittest.defaultTestLoader.loadTestsFromTestCase(DirectServiceRedisCase)
                result = unittest.TextTestRunner(stream=MagicMock()).run(suite)
                gc.collect()
            self.assertTrue(result.wasSuccessful())
            resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
            self.assertEqual(resource_warnings, [])
            self.assertEqual(redis_client._pools, {})
            self.assertEqual(redis_client._guards, {})
        finally:
            stopped = True
            srv.close()
            worker.join(timeout=1)
