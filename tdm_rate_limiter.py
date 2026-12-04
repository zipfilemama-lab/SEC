"""Process-wide TDM request gate; no automatic retries of POST requests."""
import math
import threading
import time
from email.utils import parsedate_to_datetime

_lock = threading.Lock()
_next = 0.0
_blocked = 0.0
_failures = 0
MIN_INTERVAL = 1.0


def limited_request(method, *args, stop_event=None, **kwargs):
    global _next, _blocked, _failures
    while True:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError('SEC stopping')
        with _lock:
            now = time.monotonic()
            wait = max(_next, _blocked) - now
            if wait <= 0:
                # Serialize request initiation and header receipt, not SSE reading.
                _next = now + MIN_INTERVAL
                response = method(*args, **kwargs)
                if response.status_code == 429:
                    _failures += 1
                    delay = min(900, 60 * 2 ** min(_failures - 1, 4))
                    raw = response.headers.get('Retry-After', '')
                    try:
                        server = float(raw)
                    except (ValueError, TypeError):
                        try:
                            server = parsedate_to_datetime(raw).timestamp() - time.time()
                        except (ValueError, TypeError, OverflowError, AttributeError):
                            server = 0
                    if math.isfinite(server):
                        delay = max(delay, server)
                    _blocked = max(_blocked, time.monotonic() + delay)
                    print(f'[TDM LIMIT] HTTP 429; all requests paused for {delay:.0f} s', flush=True)
                # Do not reset backoff on unrelated successful upload requests.
                elif time.monotonic() >= _blocked + 900:
                    _failures = 0
                return response
        if stop_event is None:
            # Drop this operation while blocked; do not accumulate old photos/replies.
            import requests
            if time.monotonic() < _blocked:
                raise requests.RequestException('[TDM LIMIT] Request skipped during cooldown')
            time.sleep(min(wait, 1.0))
        elif stop_event.wait(min(wait, 1.0)):
            raise InterruptedError('SEC stopping')
