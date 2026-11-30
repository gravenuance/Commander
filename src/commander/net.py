"""The one HTTP client: timeouts, capped retries with backoff, size limits, JSON and file downloads."""

import itertools
import json
import logging
import math
import random
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, Self

from commander import __version__
from commander.fetchpriority import fetching_deck
from commander.jsonshape import as_object, opt_float

# httpx is imported inside the functions that need it, and only named in annotations (as strings) elsewhere:
# it takes 60 ms to load, which the app should not wait for before it has a window.
if TYPE_CHECKING:
    import httpx

log = logging.getLogger(__name__)

USER_AGENT = f"Commander/{__version__} (personal deck tracker)"
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_ATTEMPTS = 4
BASE_DELAY_SECONDS = 1.0
MAX_DELAY_SECONDS = 30.0
SLOW_CALL_SECONDS = 5.0
# What `send_paced` waits when a 429 names no time, and the least it waits, so a 429 that asks for none
# cannot loop for ever.
RATE_LIMIT_FALLBACK_SECONDS = 30.0
RATE_LIMIT_MIN_SECONDS = 1.0
# The most `send_paced` waits on 429s for one request before it gives up.
MAX_RATE_LIMIT_WAIT_SECONDS = 300.0
# How long a `Pacer` waiter waits for its turn before it looks at the ranking again.
RANK_RECHECK_SECONDS = 1.0
ERROR_DETAIL_BYTES = 300
HTTP_OK = 200
HTTP_NOT_FOUND = 404
HTTP_TOO_MANY_REQUESTS = 429
_SUCCESS = range(200, 300)
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# A page in place of JSON is a challenge only from a server error status; a 4xx page is that status's answer.
_SERVER_ERROR = 500
_CHALLENGE_HEADER = "cf-mitigated"


class NetworkError(Exception):
    """A request failed in a way the user should hear about (offline, server error, bad response)."""


class StillRateLimitedError(NetworkError):
    """`send_paced` stopped waiting out 429s, because the next wait would pass its limit.

    retry_after is the wait the server asked for last, if it named one.
    """

    def __init__(self, message: str, retry_after: float | None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ResponseTooLargeError(NetworkError):
    """The answer ran past the size cap; asking again would get the same answer, so it is not retried."""


class NotJsonError(NetworkError):
    """A 200 answer that is not JSON, like the HTML error or bot-challenge page some services serve."""


class ChallengePageError(NotJsonError):
    """A non-2xx answer that is a bot-challenge page, not a failure to retry
    (`get_json(surface_challenge=True)`)."""


class HttpStatusError(NetworkError):
    """The server answered with a status outside 2xx that retrying would not change; callers map some
    statuses to advice (a refused login, a rejected write).

    detail holds the start of the server's answer, which usually says what it rejected. It is kept out of
    the message, so a caller chooses whether to show it.
    """

    def __init__(self, message: str, status: int, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


class RateLimitedError(HttpStatusError):
    """The server answered 429 to a request that asked to see it (`get_json(surface_rate_limit=True)`); the
    caller decides how long to stay away.

    retry_after is the wait in seconds the server asked for, if it did: the longer of its Retry-After header
    and the `retryAfterSeconds` of a JSON body.
    """

    def __init__(self, message: str, retry_after: float | None) -> None:
        super().__init__(message, HTTP_TOO_MANY_REQUESTS)
        self.retry_after = retry_after


def make_client() -> "httpx.Client":
    import httpx  # noqa: PLC0415

    # Redirects are not followed, so a response can never come from a host we did not ask for.
    return httpx.Client(
        timeout=httpx.Timeout(20.0, connect=10.0),
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        follow_redirects=False,
    )


class LazyClient:
    """What a `Fetcher` needs of an HTTP client, built from `factory` by the first request.

    A call that finds every answer cached never builds one, and building one costs about 100 ms of TLS set-up.
    Used as a context manager, it closes the client it built, and a request after that is a closed client's.
    """

    def __init__(self, factory: Callable[[], "httpx.Client"]) -> None:
        self._factory = factory
        self._client: httpx.Client | None = None
        self._closed = False
        self._lock = threading.Lock()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        with self._lock:
            self._closed = True
            client, self._client = self._client, None
        if client is not None:
            client.close()

    @property
    def is_closed(self) -> bool:
        return self._closed

    def stream(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> AbstractContextManager["httpx.Response"]:
        with self._lock:
            if self._closed:
                raise RuntimeError("Cannot send a request, as the client has been closed.")
            if self._client is None:
                self._client = self._factory()
            client = self._client
        return client.stream(method, url, params=params, json=json, headers=headers)


retry_sleep: Callable[[float], None] = time.sleep


class Fetcher:
    def __init__(
        self,
        client: "httpx.Client | LazyClient",
        *,
        max_attempts: int = MAX_ATTEMPTS,
        sleep: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        jitter: Callable[[], float] = random.random,
        slow_after: float = SLOW_CALL_SECONDS,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self._slow_after = slow_after
        self._client = client
        self._max_attempts = max_attempts
        # Read when built, not when defined, so tests can swap the backoff wait for every fetcher at once.
        self._sleep = sleep if sleep is not None else retry_sleep
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._jitter = jitter

    def get_json(
        self,
        url: str,
        params: Mapping[str, str | int] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
        surface_rate_limit: bool = False,
        surface_challenge: bool = False,
    ) -> object:
        """GET a JSON document, retrying only transient failures.

        With surface_rate_limit a 429 is not retried here but raised as RateLimitedError, for a caller that
        paces its requests for a service with its own rules about how long to wait. With surface_challenge a
        5xx answer that is a page, not JSON, or any non-2xx one that carries a cf-mitigated header, is raised
        at once as ChallengePageError instead of being retried; a 4xx page keeps its status.
        """
        body = self._send(
            "GET",
            url,
            params,
            None,
            lambda r: _read_capped(r, url, MAX_RESPONSE_BYTES),
            headers=headers,
            surface_rate_limit=surface_rate_limit,
            surface_challenge=surface_challenge,
        )
        return _decode_json(url, body)

    def post_json(
        self,
        url: str,
        payload: object,
        *,
        headers: Mapping[str, str] | None = None,
        surface_rate_limit: bool = False,
    ) -> object:
        """POST a JSON query and read the JSON answer; only for read-only queries, as it retries like GET.

        The headers may hold a key, which is never logged or put in an error message. surface_rate_limit
        works as for get_json.
        """
        body = self._send(
            "POST",
            url,
            None,
            payload,
            lambda r: _read_capped(r, url, MAX_RESPONSE_BYTES),
            headers=headers,
            surface_rate_limit=surface_rate_limit,
        )
        return _decode_json(url, body)

    def send_json(
        self, method: str, url: str, payload: object, *, headers: Mapping[str, str] | None = None
    ) -> object:
        """Send a write once, never retried, as repeating it could apply it twice; any 2xx answer counts.

        Returns the decoded answer, or None for an empty one. Other statuses raise HttpStatusError. The
        payload and headers may hold secrets, so neither is ever logged or put in an error message.
        """
        body = self._send_once(
            method, url, payload, headers, lambda r: _read_capped(r, url, MAX_RESPONSE_BYTES)
        )
        return _decode_json(url, body) if body.strip() else None

    def send(
        self, method: str, url: str, payload: object, *, headers: Mapping[str, str] | None = None
    ) -> None:
        """Send a write once like send_json, for callers that ignore the answer: a 2xx counts as done
        whatever its body, which is never read, since a failure here would have the user repeat the write."""
        self._send_once(method, url, payload, headers, lambda _: None)

    def _send_once[T](
        self,
        method: str,
        url: str,
        payload: object,
        headers: Mapping[str, str] | None,
        read_success: Callable[["httpx.Response"], T],
    ) -> T:
        import httpx  # noqa: PLC0415

        started = self._monotonic()
        try:
            with self._client.stream(method, url, json=payload, headers=headers) as response:
                status = response.status_code
                if status not in _SUCCESS:
                    log.info("%s %s returned HTTP %d", method, url, status)
                    detail = _detail_text(_read_start(response, ERROR_DETAIL_BYTES))
                    raise HttpStatusError(f"{method} {url} returned HTTP {status}", status, detail)
                return read_success(response)
        except httpx.RequestError as error:
            log.warning("%s %s failed: %s", method, url, error.__class__.__name__)
            # A timeout leaves it unknown whether the server applied the write.
            raise NetworkError(
                f"{method} {url} failed ({error.__class__.__name__}); it may or may not have been applied"
            ) from error
        except (httpx.InvalidURL, RuntimeError) as error:
            raise self._not_sent(url, error) from error
        finally:
            elapsed = self._monotonic() - started
            if elapsed > self._slow_after:
                log.warning("slow request: %s %s took %.1fs", method, url, elapsed)

    def download(self, url: str, dest: Path, *, max_bytes: int) -> int:
        """Stream a file into dest (replacing it), retrying only transient failures; returns its size."""
        return self._send("GET", url, None, None, lambda r: _write_capped(r, url, dest, max_bytes))

    def redirect_location(self, url: str) -> str | None:
        """Where a GET of url is redirected (a 3xx answer's Location, made absolute against url), or None
        when url answers 200 itself, its body unread; other answers fail as in get_json. The client follows
        no redirect itself, so the caller can check the target before it asks for it."""
        import httpx  # noqa: PLC0415

        # Once: the download that follows is the step worth retrying, and a click asks again.
        try:
            with self._client.stream("GET", url) as response:
                status = response.status_code
                if status in _REDIRECTS:
                    return _location(response, url)
                if status == HTTP_OK:
                    return None
                raise HttpStatusError(f"{url} returned HTTP {status}", status)
        except httpx.RequestError as error:
            log.warning("request failed: %s (%s)", url, error.__class__.__name__)
            raise NetworkError(f"{url} failed ({error.__class__.__name__})") from error
        except (httpx.InvalidURL, RuntimeError) as error:
            raise self._not_sent(url, error) from error

    def _send[T](
        self,
        method: str,
        url: str,
        params: Mapping[str, str | int] | None,
        payload: object,
        read: Callable[["httpx.Response"], T],
        *,
        headers: Mapping[str, str] | None = None,
        surface_rate_limit: bool = False,
        surface_challenge: bool = False,
    ) -> T:
        import httpx  # noqa: PLC0415

        for attempt in range(1, self._max_attempts + 1):
            started = self._monotonic()
            limit_body = b""
            challenge = False
            try:
                with self._client.stream(
                    method, url, params=params, json=payload, headers=headers
                ) as response:
                    status = response.status_code
                    retry_after = response.headers.get("Retry-After")
                    value = read(response) if status == HTTP_OK else None
                    limit_body = _error_start(
                        response, surface_rate_limit=surface_rate_limit, surface_challenge=surface_challenge
                    )
                    challenge = surface_challenge and _is_challenge(response, limit_body)
            except (httpx.TimeoutException, httpx.TransportError) as error:
                self._give_up_or_wait(attempt, url, str(error) or type(error).__name__, None)
                continue
            except httpx.RequestError as error:
                # A body that cannot be decoded or a redirect loop will fail the same way again.
                log.warning("request failed: %s (%s)", url, error.__class__.__name__)
                raise NetworkError(f"{url} failed ({error.__class__.__name__})") from error
            except (httpx.InvalidURL, RuntimeError) as error:
                raise self._not_sent(url, error) from error
            elapsed = self._monotonic() - started
            if elapsed > self._slow_after:
                log.warning("slow request: %s took %.1fs", url, elapsed)
            if value is not None:
                return value
            if challenge:
                log.warning("%s answered HTTP %d with a challenge page", url, status)
                raise ChallengePageError(f"{url} answered HTTP {status} with a challenge page, not JSON")
            if status == HTTP_TOO_MANY_REQUESTS and surface_rate_limit:
                log.info("rate limited: %s (Retry-After: %s)", url, retry_after or "none")
                header_wait = _retry_after_seconds(retry_after, self._wall_clock())
                waits = [w for w in (header_wait, _retry_after_from_body(limit_body)) if w is not None]
                raise RateLimitedError(f"{url} returned HTTP {status}", max(waits, default=None))
            if status in _RETRY_STATUSES:
                self._give_up_or_wait(attempt, url, f"HTTP {status}", retry_after)
                continue
            raise HttpStatusError(f"{url} returned HTTP {status}", status)
        raise AssertionError("unreachable: the last attempt raises")  # pragma: no cover

    def _not_sent(self, url: str, error: Exception) -> NetworkError:
        """The error for a request that never went out: a bad URL, or a client closed under a running sync.

        Any other RuntimeError is a programming error and is raised as it is.
        """
        if isinstance(error, RuntimeError) and not self._client.is_closed:
            raise error
        log.warning("request not sent: %s (%s)", url, error.__class__.__name__)
        reason = "the HTTP client was closed" if isinstance(error, RuntimeError) else "invalid URL"
        return NetworkError(f"{url} not requested: {reason} ({error.__class__.__name__})")

    def _give_up_or_wait(self, attempt: int, url: str, reason: str, retry_after: str | None) -> None:
        if attempt >= self._max_attempts:
            log.warning("request failed after %d attempts: %s (%s)", attempt, url, reason)
            raise NetworkError(f"{url} failed after {attempt} attempts: {reason}")
        delay = _retry_after_seconds(retry_after, self._wall_clock())
        if delay is None:
            backoff = BASE_DELAY_SECONDS * 2 ** (attempt - 1)
            delay = backoff * (0.5 + self._jitter() / 2)
        delay = min(delay, MAX_DELAY_SECONDS)
        log.info("retrying %s in %.1fs (%s)", url, delay, reason)
        self._sleep(delay)


# The progress step a request is made for, set by the code that runs the step; the threads it starts inherit
# it (`background`). A request made with none names no step.
request_step: ContextVar[str | None] = ContextVar("request_step", default=None)


@contextmanager
def requests_for(step: str) -> Generator[None]:
    """Name `step` as the one the requests made in the block (and in the threads it starts) are for."""
    token = request_step.set(step)
    try:
        yield
    finally:
        request_step.reset(token)


@dataclass(slots=True, frozen=True)
class _Waiter:
    arrival: int
    deck: int | None


class Pacer:
    """Spaces calls at least `interval` seconds apart, across threads, for services that ask for unhurried
    requests.

    Callers go in the order they asked, unless `rank_by` names a ranking: then each slot goes to the waiting
    caller whose deck (`fetchpriority.fetching_deck`) ranks lowest, the order they asked within a deck, and
    callers with no deck go ahead of every deck.
    """

    def __init__(
        self,
        interval: float,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        recheck: float = RANK_RECHECK_SECONDS,
    ) -> None:
        if interval < 0:
            raise ValueError("interval must not be negative")
        if recheck <= 0:
            raise ValueError("recheck must be positive")
        self._interval = interval
        self._recheck = recheck
        self._sleep = sleep
        self._monotonic = monotonic
        self._last: float | None = None
        self._not_before = -math.inf
        self._turns = threading.Condition()
        self._queue: list[_Waiter] = []
        self._arrivals = itertools.count()
        # The one caller sleeping until the next slot opens, and when; it wakes the others when it does.
        self._sleeper: _Waiter | None = None
        self._opens_at = -math.inf
        # When the last sleeper's slot opened, which counts as now if the clock reads less.
        self._floor = -math.inf
        self._rank: Callable[[int], int] | None = None
        self._on_grant: Callable[[str], None] | None = None

    def on_grant(self, listener: Callable[[str], None] | None) -> None:
        """Tell `listener` the step (`requests_for`) of each call as `wait` grants it its slot, so a caller
        can show which request is going out and not only which ones queue; calls naming no step are not
        announced. Pass None to clear."""
        with self._turns:
            self._on_grant = listener

    def rank_by(self, rank: Callable[[int], int] | None) -> None:
        """Serve the waiting decks by `rank`, lowest first, read afresh as each slot opens. None clears."""
        with self._turns:
            self._rank = rank

    def rank_changed(self) -> None:
        """Tell the waiters the ranking moved, so each looks at whose turn it is again."""
        with self._turns:
            self._turns.notify_all()

    @property
    def waiting(self) -> int:
        """How many callers are in `wait`, sleeping or queued."""
        with self._turns:
            return len(self._queue)

    def wait(self, interval: float | None = None) -> None:
        """Block until the next call may go out, then count it as sent.

        `interval` overrides the pacer's default spacing for this call alone (e.g. `0.0` for an interactive
        edit sharing the host's cool-down with a background search); `_last` and `_not_before` are shared.
        """
        gap = self._interval if interval is None else max(interval, 0.0)
        me = _Waiter(next(self._arrivals), fetching_deck.get())
        with self._turns:
            self._queue.append(me)
        try:
            while (remaining := self._turn(me, gap)) is not None:
                if remaining > 0:
                    self._sleep(remaining)
                    self._slot_opened()
        except BaseException:
            with self._turns:
                # A sleeper left in place would keep every other caller waiting for its wake-up.
                if self._sleeper is me:
                    self._sleeper = None
                if me in self._queue:
                    self._leave(me)
            raise
        # Outside the lock: the listener may take its own.
        with self._turns:
            listener = self._on_grant
        if listener is not None and (step := request_step.get()) is not None:
            listener(step)

    def _turn(self, me: _Waiter, interval: float) -> float | None:
        """None once `me` has the slot, else how long it sleeps for it (0: it only waited for its turn)."""
        with self._turns:
            if self._sleeper is not None or self._best() is not me:
                # Bounded, so a rank change nobody announced cannot leave every waiter asleep for good.
                self._turns.wait(self._recheck)
                return 0.0
            now = max(self._monotonic(), self._floor)
            ready = self._not_before
            if self._last is not None and interval > 0:
                ready = max(ready, self._last + interval)
            remaining = ready - now
            if remaining > 0:
                self._sleeper = me
                self._opens_at = now + remaining
                return remaining
            self._last = now
            self._leave(me)
            return None

    def _slot_opened(self) -> None:
        with self._turns:
            self._sleeper = None
            self._floor = max(self._floor, self._opens_at)
            self._turns.notify_all()

    def _best(self) -> _Waiter:
        rank = self._rank

        def order(waiter: _Waiter) -> tuple[int, int]:
            if rank is None:
                return 0, waiter.arrival
            return (-1 if waiter.deck is None else rank(waiter.deck)), waiter.arrival

        return min(self._queue, key=order)

    def _leave(self, waiter: _Waiter) -> None:
        self._queue.remove(waiter)
        self._turns.notify_all()

    def cool_down(self, seconds: float) -> None:
        """Hold every call from now until `seconds` have passed, for a service that asked for quiet."""
        with self._turns:
            self._not_before = max(self._not_before, self._monotonic() + max(seconds, 0.0))


class WaitListener(Protocol):
    """Told when `send_paced` starts and ends holding off a request for a service that asked for quiet."""

    def waiting(self, seconds: float) -> None:
        """The request waits for `seconds` before it goes again."""
        ...

    def resumed(self) -> None:
        """The wait is over."""
        ...


def send_paced[T](
    pacer: Pacer,
    send: Callable[[], T],
    *,
    what: str,
    max_wait: float = MAX_RATE_LIMIT_WAIT_SECONDS,
    waits: WaitListener | None = None,
) -> T:
    """Wait the pacer's turn, then `send`; for a service that rations requests and says when to come back.

    `send` is a fetcher call made with surface_rate_limit=True. On a 429 the pacer is held for the wait the
    server asked for (30 seconds if it named none) and the request goes again, however many times it takes,
    as a 429 means the request was not served and is no failure of its own. The waits of one request add up
    to at most `max_wait`; past that it gives up with a NetworkError, so a service that never lets up cannot
    hold a run for ever. `waits` hears each wait begin and end.
    """
    waited = 0.0
    holding = False
    while True:
        pacer.wait()
        if holding and waits is not None:
            waits.resumed()
        holding = False
        try:
            return send()
        except RateLimitedError as error:
            asked = RATE_LIMIT_FALLBACK_SECONDS if error.retry_after is None else error.retry_after
            seconds = max(asked, RATE_LIMIT_MIN_SECONDS)
            if waited + seconds > max_wait:
                # Nothing waited means the caller chose not to wait, which is no warning.
                log.log(
                    logging.WARNING if waited else logging.INFO,
                    "%s is still rate limited after waiting %.0f s; giving up",
                    what,
                    waited,
                )
                raise StillRateLimitedError(
                    f"{what} is still rate limited after waiting {waited:.0f} s", error.retry_after
                ) from error
            waited += seconds
            log.info("%s rate limited; waiting %.0f s", what, seconds)
            pacer.cool_down(seconds)
            if waits is not None:
                waits.waiting(seconds)
                holding = True


def _retry_after_from_body(body: bytes) -> float | None:
    """The `retryAfterSeconds` of a JSON answer, for services that put the wait there."""
    try:
        return opt_float(as_object(json.loads(body), "answer"), "retryAfterSeconds", "answer")
    except ValueError:  # not JSON (JSONDecodeError), not an object or not a number (ShapeError)
        return None


def _retry_after_seconds(value: str | None, now: float) -> float | None:
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        log.info("ignoring unreadable Retry-After header: %r", value)
        return None
    if when.tzinfo is None:  # a "-0000" zone parses naive, and timestamp() would read it as local time
        when = when.replace(tzinfo=UTC)
    return max(0.0, when.timestamp() - now)


def _location(response: "httpx.Response", url: str) -> str:
    """A redirect's target, absolute; a redirect without one is a failed request."""
    target = response.headers.get("Location", "").strip()
    if not target:
        raise HttpStatusError(f"{url} redirected nowhere (HTTP {response.status_code})", response.status_code)
    return str(response.url.join(target))


def _read_capped(response: "httpx.Response", url: str, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_bytes():
        size += len(chunk)
        if size > max_bytes:
            raise ResponseTooLargeError(f"{url} sent more than {_megabytes(max_bytes)} MB")
        chunks.append(chunk)
    return b"".join(chunks)


def _write_capped(response: "httpx.Response", url: str, dest: Path, max_bytes: int) -> int:
    size = 0
    with dest.open("wb") as handle:
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise ResponseTooLargeError(f"{url} sent more than {_megabytes(max_bytes)} MB")
            handle.write(chunk)
    return size


def _read_start(response: "httpx.Response", limit: int) -> bytes:
    start = b""
    for chunk in response.iter_bytes():
        start += chunk
        if len(start) >= limit:
            break
    return start[:limit]


def _error_start(response: "httpx.Response", *, surface_rate_limit: bool, surface_challenge: bool) -> bytes:
    """The start of a non-2xx answer's body, read only for a caller that asked to see 429s or challenges."""
    status = response.status_code
    wanted = surface_challenge or (status == HTTP_TOO_MANY_REQUESTS and surface_rate_limit)
    return _read_start(response, ERROR_DETAIL_BYTES) if wanted and status not in _SUCCESS else b""


def _is_challenge(response: "httpx.Response", body: bytes) -> bool:
    """Whether a non-2xx answer is a bot-challenge page: it says so in a cf-mitigated header, or it is a 5xx
    whose body is markup, which JSON never starts with. A 4xx page (a private or deleted deck's) is an
    answer with its status."""
    status = response.status_code
    if status in _SUCCESS:
        return False
    if _CHALLENGE_HEADER in response.headers:
        return True
    return status >= _SERVER_ERROR and body.lstrip().startswith(b"<")


def _detail_text(body: bytes) -> str:
    # One line of printable text, so a hostile or HTML answer cannot garble the terminal.
    text = body.decode("utf-8", errors="replace")
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _megabytes(size: int) -> int:
    return size // 1024 // 1024


def _decode_json(url: str, body: bytes) -> object:
    try:
        return json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        # Services sometimes answer 200 with an HTML error page.
        raise NotJsonError(f"{url} did not return JSON ({error.__class__.__name__})") from error
