"""Token buckets that keep every tenant inside Kalshi's limits.

Kalshi limits authenticated calls per ACCOUNT (Basic tier: reads 200 tokens/s with a
600-token bucket, writes 100 tokens/s, and GET /portfolio/balance once per second with
no burst) and public market data per server IP. Buckets are keyed per tenant
("<tenant>:read", "<tenant>:write", "<tenant>:balance") plus one shared "public" bucket,
so one busy tenant can never use up another tenant's budget.
"""
import threading
import time

DEFAULT_BUCKETS = {
    # bucket suffix: (refill tokens per second, capacity)
    "read": (200.0, 600.0),
    "write": (100.0, 100.0),
    "balance": (1.0, 1.0),
    "public": (100.0, 200.0),
}


class RateLimiter:
    def __init__(self, buckets=None, clock=time.monotonic, sleep=time.sleep, safety=0.8):
        self._specs = dict(DEFAULT_BUCKETS if buckets is None else buckets)
        self._state = {}
        self._lock = threading.Lock()
        self._clock, self._sleep, self._safety = clock, sleep, safety

    def _spec(self, key):
        suffix = key.rsplit(":", 1)[-1]
        rate, capacity = self._specs.get(suffix, self._specs["read"])
        return rate * self._safety, capacity * self._safety

    def acquire(self, key: str, cost: float = 10.0) -> float:
        """Block until `cost` tokens are available in bucket `key`. Returns seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                rate, capacity = self._spec(key)
                cost_now = min(cost, capacity)
                now = self._clock()
                tokens, last = self._state.get(key, (capacity, now))
                tokens = min(capacity, tokens + (now - last) * rate)
                if tokens >= cost_now:
                    self._state[key] = (tokens - cost_now, now)
                    return waited
                self._state[key] = (tokens, now)
                delay = (cost_now - tokens) / rate
            self._sleep(delay)
            waited += delay
