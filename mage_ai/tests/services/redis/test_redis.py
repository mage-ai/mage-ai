import unittest
from unittest.mock import patch

import redis

from mage_ai.services.redis.redis import init_redis_client


class RedisClientTests(unittest.TestCase):
    @patch('mage_ai.services.redis.redis.redis.Redis.from_url')
    def test_missing_url_does_not_create_client(self, mock_from_url):
        for url in (None, ''):
            with self.subTest(url=url):
                self.assertIsNone(init_redis_client(url))
        mock_from_url.assert_not_called()

    @patch.object(redis.Redis, 'ping', return_value=True)
    def test_default_connection_deadlines(self, mock_ping):
        client = init_redis_client('redis://localhost:6379/2')
        self.addCleanup(client.close)
        connection = client.connection_pool.make_connection()
        self.addCleanup(connection.disconnect)

        self.assertEqual(connection.socket_connect_timeout, 5)
        self.assertEqual(connection.socket_timeout, 5)
        self.assertEqual(connection.db, 2)
        self.assertTrue(connection.encoder.decode_responses)
        mock_ping.assert_called_once_with()

    @patch.object(redis.Redis, 'ping', return_value=True)
    def test_url_options_override_default_deadlines(self, _mock_ping):
        for url in (
            'redis://localhost:6379/3?socket_connect_timeout=0.2&socket_timeout=0.6',
            'rediss://localhost:6379/3?socket_connect_timeout=0.2&socket_timeout=0.6',
            'unix:///tmp/mage-test-redis.sock?db=3&socket_connect_timeout=0.2&socket_timeout=0.6',
        ):
            with self.subTest(url=url):
                client = init_redis_client(url)
                self.addCleanup(client.close)
                connection = client.connection_pool.make_connection()
                self.addCleanup(connection.disconnect)

                self.assertEqual(connection.socket_connect_timeout, 0.2)
                self.assertEqual(connection.socket_timeout, 0.6)
                self.assertEqual(connection.db, 3)

    @patch.object(redis.Redis, 'ping', return_value=True)
    def test_partial_url_override_keeps_other_default(self, _mock_ping):
        client = init_redis_client('redis://localhost:6379/0?socket_timeout=12')
        self.addCleanup(client.close)
        connection = client.connection_pool.make_connection()
        self.addCleanup(connection.disconnect)

        self.assertEqual(connection.socket_connect_timeout, 5)
        self.assertEqual(connection.socket_timeout, 12)

    @patch.object(redis.Redis, 'ping', return_value=True)
    def test_tls_and_unix_connections_keep_deadlines(self, _mock_ping):
        for url, connection_class in (
            ('rediss://localhost:6379/0', redis.SSLConnection),
            ('unix:///tmp/mage-test-redis.sock?db=1', redis.UnixDomainSocketConnection),
        ):
            with self.subTest(url=url):
                client = init_redis_client(url)
                self.addCleanup(client.close)
                connection = client.connection_pool.make_connection()
                self.addCleanup(connection.disconnect)
                self.assertIsInstance(connection, connection_class)
                self.assertEqual(connection.socket_timeout, 5)
                self.assertEqual(connection.socket_connect_timeout, 5)

    @patch('mage_ai.services.redis.redis.traceback.print_exc')
    def test_checked_client_keeps_existing_unavailable_fallback(self, mock_print_exc):
        for error in (
            redis.ConnectionError('unavailable'),
            redis.TimeoutError('silent connection'),
            redis.AuthenticationError('credentials rejected'),
            redis.BusyLoadingError('Redis is loading'),
        ):
            with self.subTest(error=type(error).__name__):
                with patch.object(redis.Redis, 'ping', side_effect=error):
                    client = init_redis_client('redis://localhost:6379/0')
                self.assertIsNone(client)
        self.assertEqual(mock_print_exc.call_count, 4)

    @patch.object(redis.Redis, 'ping')
    def test_lazy_client_does_not_require_redis_during_initialization(self, mock_ping):
        client = init_redis_client('redis://localhost:6379/0', check_connection=False)
        self.assertIsInstance(client, redis.Redis)
        self.addCleanup(client.close)
        mock_ping.assert_not_called()

    def test_invalid_configuration_is_not_treated_as_no_redis(self):
        for url in (
            'https://localhost:6379/0',
            'redis://localhost:6379/0?socket_timeout=invalid',
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    init_redis_client(url)

    @patch.object(redis.Redis, 'ping', side_effect=RuntimeError('unexpected error'))
    def test_unexpected_initialization_error_is_not_suppressed(self, _mock_ping):
        with self.assertRaisesRegex(RuntimeError, 'unexpected error'):
            init_redis_client('redis://localhost:6379/0')
