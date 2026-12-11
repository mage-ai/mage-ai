import traceback

import redis

DEFAULT_SOCKET_TIMEOUT = 5


def init_redis_client(redis_url, *, check_connection: bool = True):
    """Create a client with bounded I/O and an optional initial health check."""
    if not redis_url:
        return None

    # URL query options take precedence over these defaults in redis-py.
    redis_client = redis.Redis.from_url(
        url=redis_url,
        decode_responses=True,
        socket_connect_timeout=DEFAULT_SOCKET_TIMEOUT,
        socket_timeout=DEFAULT_SOCKET_TIMEOUT,
    )
    if not check_connection:
        # Coordination must keep a configured client through outages. Redis-py's
        # pool connects on the first command and reconnects after I/O failures.
        return redis_client

    try:
        redis_client.ping()
    except redis.exceptions.RedisError:
        traceback.print_exc()
        return None
    return redis_client
