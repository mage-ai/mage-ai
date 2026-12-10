import unittest
from unittest.mock import patch

import redis

from mage_ai.orchestration.utils.distributed_lock import DistributedLock


class DistributedLockRedisRecoveryTests(unittest.TestCase):
    @patch('mage_ai.orchestration.utils.distributed_lock.REDIS_URL', None)
    @patch('mage_ai.services.redis.redis.redis.Redis.from_url')
    def test_no_redis_keeps_single_scheduler_behavior(self, mock_from_url):
        lock = DistributedLock()

        self.assertTrue(lock.try_acquire_lock('schedule'))
        lock.release_lock('schedule')
        mock_from_url.assert_not_called()

    @patch('mage_ai.orchestration.utils.distributed_lock.REDIS_URL', 'redis://localhost:6379/0')
    @patch.object(redis.Redis, 'ping')
    def test_unavailable_startup_does_not_bypass_lock_and_can_recover(self, mock_ping):
        lock = DistributedLock()
        self.assertIsInstance(lock.redis_client, redis.Redis)
        self.addCleanup(lock.redis_client.close)
        mock_ping.assert_not_called()

        with patch.object(
            lock.redis_client,
            'set',
            side_effect=[redis.ConnectionError('still unavailable'), True, False],
        ) as mock_set:
            with self.assertRaises(redis.ConnectionError):
                lock.try_acquire_lock('schedule')
            self.assertTrue(lock.try_acquire_lock('schedule', timeout=10))
            self.assertFalse(lock.try_acquire_lock('schedule', timeout=10))
            mock_set.assert_called_with('LOCK_KEY_schedule', '1', nx=True, ex=10)

    @patch('mage_ai.orchestration.utils.distributed_lock.REDIS_URL', 'redis://localhost:6379/0')
    @patch.object(redis.Redis, 'ping', return_value=True)
    def test_io_errors_reach_existing_supervisor_recovery_path(self, _mock_ping):
        lock = DistributedLock()
        self.addCleanup(lock.redis_client.close)
        with patch.object(lock.redis_client, 'set', side_effect=redis.TimeoutError('silent flow')):
            with self.assertRaises(redis.TimeoutError):
                lock.try_acquire_lock('schedule')
        with patch.object(
            lock.redis_client, 'delete', side_effect=redis.TimeoutError('silent flow')
        ):
            with self.assertRaises(redis.TimeoutError):
                lock.release_lock('schedule')
