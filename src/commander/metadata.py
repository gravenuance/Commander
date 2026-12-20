"""What other players run with a commander, gathered for `cmdr meta` and for the ideas `cmdr sync` compiles.

Each answer is cached in the cache folder (never the repo: the tournament data is not ours to redistribute),
for a day unless stated, and the sources are fetched in parallel, each at its own service's pace:

- the commander's tournament entries with decklists, from TopDeck.gg, for decks at bracket 4 and 5,
- the most-played commanders and their best-placed tournament lists (bracket 5 only), worked out from the same
  stored events,
- the most-viewed recent Archidekt decks for the commander at the deck's bracket and the one above, other
  players' only (a search answer is refreshed every third day, staggered per commander, paging only to the
  newest deck it already holds), each deck read kept until its owner edits it (ADR 0027); and beside them,
  under the same rules and caps of their own, the most-viewed recent Moxfield decks (ADR 0066),
- the combos inside each top commander's core cards, from Commander Spellbook (a week; bracket 5 only),
- the deck's own combos, from Commander Spellbook (a week, until the list changes; bracket 5 only),
- for `sync`, the decks of the commanders the profile names as alike and of other commanders carrying one of
  the deck's theme tags (ADR 0028), beside the above rather than inside `MetaData`.
"""

import logging
import os
import sys
import threading
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from commander.archidekt import (
    TAG_SEARCH_PAGES_PER_BRACKET,
    TAG_SEARCH_READS,
    ArchidektError,
    ArchidektSearch,
)
from commander.background import in_background
from commander.config import MetaSettings
from commander.credentials import KeyringKeyStore, KeyStore
from commander.deckcache import (
    NOT_FETCHED,
    Accepted,
    Answer,
    AnswerSource,
    Clock,
    DeckCache,
    NotFetchedError,
    cache_item,
    cached_answer,
)
from commander.deckreads import FOLDER as DECK_READS_FOLDER
from commander.deckreads import DeckRead, DeckReads, decode_multiples, read_of
from commander.grace import EXTRA_PAGES, EXTRA_READS, MATCH_TARGET, GraceSearch
from commander.jsonshape import (
    ShapeError,
    as_list,
    as_object,
    opt_int,
    opt_str,
    req_bool,
    req_float,
    req_int,
    req_list,
    req_object,
    req_str,
    str_list,
)
from commander.models import CEDH_BRACKET, Deck, short_commander_name
from commander.moxfield import MoxfieldBlockedError, MoxfieldError, MoxfieldSearch
from commander.net import (
    Fetcher,
    HttpStatusError,
    LazyClient,
    NetworkError,
    Pacer,
    WaitListener,
    requests_for,
)
from commander.peerschedule import fresh_for as peer_fresh_for
from commander.peersearch import (
    ALIKE_READ_DIVISOR,
    ALIKE_SEARCH_PAGES_PER_BRACKET,
    MAX_SEARCH_PAGES,
    MIN_DECKS,
    SEARCH_INTERVAL_SECONDS,
    VIEW_FLOORS,
    PeerDeck,
    Site,
    brackets_to_read,
    most_viewed,
)
from commander.spellbook import FRESH_FOR as SPELLBOOK_FRESH_FOR
from commander.spellbook import (
    META_REQUEST_INTERVAL_SECONDS,
    ComboDetail,
    ComboPiece,
    SpellbookClient,
    SpellbookError,
    deck_request,
)
from commander.topdeck import (
    MAX_HISTORY_DAYS,
    REQUEST_INTERVAL_SECONDS,
    SLOW_QUERY_SECONDS,
    TopdeckClient,
    TopdeckError,
)
from commander.topdeckstore import TournamentStore
from commander.tournaments import (
    CommanderStats,
    DecklistCard,
    Entry,
    EntrySort,
    Tournament,
    TournamentSource,
    commander_name,
)

if TYPE_CHECKING:
    import httpx

log = logging.getLogger(__name__)

# A deck read answered with one of these means that deck went private or was deleted, not that Archidekt is
# unwell.
_DECK_GONE_STATUSES = frozenset({403, 404, 410})

FRESH_FOR = timedelta(hours=24)
CACHE_VERSION = 2
CACHE_FOLDER = "meta"
# The page cap that a commander's cached Archidekt answer was keyed with before ADR 0050. The key stays as it
# was so those answers stay valid and each is refreshed on its own day, not all in the next sync.
_COMMANDER_REQUEST_PAGES = 20
# The same for a deck-tag answer: the 3 pages a bracket a tag search paged before it was cut to fewer, so the
# answers stored then stay fresh.
_TAG_REQUEST_PAGES = 3
# Meta answers of the retired EDHTop16 provider (ADR 0047), which no run reads again.
_RETIRED_PREFIX = "edhtop16"
# Decks at these brackets learn from the commander's tournament lists too: bracket 4 plays near cEDH.
TOURNAMENT_BRACKETS = frozenset({4, CEDH_BRACKET})
# What a source answers when the deck's bracket does not read it; a choice, not a failure to report.
NOT_READ_BELOW_4 = "not read below bracket 4"
NOT_READ_BELOW_5 = "not read below bracket 5"
NOT_READ = frozenset({NOT_READ_BELOW_4, NOT_READ_BELOW_5})
# Enough for the busiest commanders' two months.
MAX_OWN_ENTRIES = 400


_ERRORS = (
    NetworkError,
    TopdeckError,
    ArchidektError,
    MoxfieldError,
    MoxfieldBlockedError,
    SpellbookError,
    NotFetchedError,
)
# A Moxfield deck read answered with one of these was deleted or made private (a 403 comes as MoxfieldError).
_MOXFIELD_GONE_STATUSES = frozenset({404, 410})
# A card in this share of a commander's lists is part of its core, where its combos are looked for.
COMBO_CORE_SHARE = 0.2

Progress = Callable[[str], None]


@dataclass(slots=True, frozen=True)
class CommanderEntries:
    commander: str
    # False when no event in the window had the commander.
    known: bool
    entries: tuple[Entry, ...]


@dataclass(slots=True, frozen=True)
class MetaCommander:
    stats: CommanderStats
    entries: tuple[Entry, ...]


@dataclass(slots=True, frozen=True)
class PeerList:
    deck: PeerDeck
    cards: tuple[str, ...]
    # The cards its owner files under a category naming the plan, like "Combo Pieces" (ADR 0017).
    planned: tuple[str, ...] = ()
    # Cards played more than once (basic lands mostly), with their count; None in caches from before
    # ADR 0019, which can't say how many lands a deck runs.
    multiples: tuple[tuple[str, int], ...] | None = ()
    # The deck's commanders; empty in caches from before tag searches, which never needed them.
    commanders: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class PeerLists:
    decks: tuple[PeerList, ...]
    # Decks the search listed but whose card list could not be read.
    skipped: int
    # Each site whose decks could not be read at all, with why, when another site's stand in; reported, and
    # no part of what the ideas are judged by (ADR 0066).
    missing: tuple[tuple[Site, str], ...] = ()
    # Each site whose refresh failed, with why, while its stored decks stand in; reported the same way.
    stale: tuple[tuple[Site, str], ...] = ()
    # A joined sample counts one copy but must exclude both IDs from further searches.
    cross_posts: tuple[PeerDeck, ...] = ()


@dataclass(slots=True, frozen=True)
class GraceDiscovery:
    """Matches in the full sample, before isolation, and how many the wider search contributed."""

    minimum: int
    matched: int
    added: int
    window_days: int
    incomplete: bool


@dataclass(slots=True, frozen=True)
class MetaData:
    commander: str
    since: date
    lists: Answer[CommanderEntries]
    field: Answer[tuple[MetaCommander, ...]]
    peers: Answer[PeerLists]
    combos: Answer[tuple["CommanderCombos", ...]]
    # The combos inside the deck itself, which the meta's answers are checked against.
    own_combos: Answer[tuple[ComboDetail, ...]]
    discovery: GraceDiscovery | None = None


# Reads the meta that needs TopDeck and joins it with what was started earlier.
FinishMeta = Callable[[], MetaData]


def entries_since(entries: Iterable[Entry], since: date) -> tuple[Entry, ...]:
    # A cached answer from an earlier day can reach a little further back than today's window.
    return tuple(e for e in entries if e.tournament.held_on >= since)


def listed_entries(data: MetaData) -> list[Entry]:
    """Every list with a decklist in the window, whatever it placed."""
    return [
        e for e in entries_since(data.lists.data.entries if data.lists.data else (), data.since) if e.cards
    ]


@dataclass(slots=True, frozen=True)
class CommanderCombos:
    commander: str
    combos: tuple[ComboDetail, ...]


class ItemLocks:
    """A lock for each cache item, made on first use and kept for the life of its owner."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    @contextmanager
    def hold(self, item: str) -> Generator[None]:
        with self._guard:
            lock = self._locks.setdefault(item, threading.Lock())
        with lock:
            yield


@dataclass(slots=True, frozen=True)
class MetaSources:
    tournaments: TournamentSource
    archidekt: ArchidektSearch
    spellbook: SpellbookClient
    # Spellbook asks for a few calls per interaction; the core of each top commander is one.
    spellbook_pacer: Pacer
    # The Archidekt user whose own decks never count as other players' lists.
    user: str
    settings: MetaSettings
    # Decks read side by side can want the same Archidekt search or Spellbook core; the second waits for
    # the first's answer.
    searches: ItemLocks = field(default_factory=ItemLocks)
    # The second site of peer decks (ADR 0066); None reads Archidekt's alone.
    moxfield: MoxfieldSearch | None = None


def topdeck_client(
    http: "httpx.Client | LazyClient",
    pacer_factory: Callable[[float], Pacer],
    cache_root: Path,
    keys: KeyStore | None = None,
    *,
    waits: WaitListener | None = None,
    on_send: Callable[[str], None] | None = None,
) -> TopdeckClient:
    """The TopDeck client over the cache folder's stored events, with the key from the secret store; `waits`
    hears each wait for a 429 and `on_send` the step of each request as its slot is granted."""
    pacer = pacer_factory(REQUEST_INTERVAL_SECONDS)
    if on_send is not None:
        pacer.on_grant(on_send)
    return TopdeckClient(
        Fetcher(http, slow_after=SLOW_QUERY_SECONDS),
        pacer,
        TournamentStore(cache_root),
        keys or KeyringKeyStore(),
        waits=waits,
    )


def meta_sources(
    http: "httpx.Client | LazyClient",
    pacer_factory: Callable[[float], Pacer],
    user: str,
    settings: MetaSettings,
    cache_root: Path,
    *,
    waits: WaitListener | None = None,
    rank: Callable[[int], int] | None = None,
    rank_changes: Callable[[Callable[[], None]], None] | None = None,
    on_send: Callable[[str], None] | None = None,
    archidekt_pacer: Pacer | None = None,
) -> MetaSources:
    """TopDeck, Archidekt search, Moxfield search and Spellbook clients over one HTTP client, each at its own
    pace.

    With `rank`, Archidekt's and Moxfield's requests for several decks at once go out by the deck's rank,
    lowest first (`Pacer.rank_by`); `rank_changes` is given the function to call whenever the ranking
    changes. `on_send` hears the step (`net.requests_for`) of each request as any of the pacers grants its
    slot."""
    archidekt_pacer = archidekt_pacer or pacer_factory(SEARCH_INTERVAL_SECONDS)
    moxfield_pacer = pacer_factory(SEARCH_INTERVAL_SECONDS)
    spellbook_pacer = pacer_factory(META_REQUEST_INTERVAL_SECONDS)
    if on_send is not None:
        for pacer in (archidekt_pacer, moxfield_pacer, spellbook_pacer):
            pacer.on_grant(on_send)
    if rank is not None:
        for pacer in (archidekt_pacer, moxfield_pacer):
            pacer.rank_by(rank)
            if rank_changes is not None:
                rank_changes(pacer.rank_changed)
    return MetaSources(
        topdeck_client(http, pacer_factory, cache_root, waits=waits, on_send=on_send),
        ArchidektSearch(Fetcher(http), archidekt_pacer),
        SpellbookClient(Fetcher(http)),
        spellbook_pacer,
        user,
        settings,
        moxfield=MoxfieldSearch(Fetcher(http), moxfield_pacer),
    )


def cache_stamp(cache_root: Path) -> str:
    """Changes whenever a meta answer is saved, rewritten or removed; cheap enough to poll."""
    count = newest = 0
    try:
        with os.scandir(cache_root / CACHE_FOLDER) as entries:
            for entry in entries:
                if entry.is_file():
                    count += 1
                    newest = max(newest, entry.stat().st_mtime_ns)
    except FileNotFoundError:
        return "-"
    return f"{count}:{newest}"


def utc_today(now: datetime) -> date:
    return now.astimezone(UTC).date()


def window_start(now: datetime, settings: MetaSettings) -> date:
    return utc_today(now) - timedelta(days=settings.window_days)


def _grace_days(days: int) -> int:
    return min(days * 2, MAX_HISTORY_DAYS)


def _own_step(deck: Deck, name: str) -> str:
    """The step for the deck's own commander's decks; every step names the deck it reads for, because the
    deck reads run side by side and the progress line shows one of them."""
    return f"{deck.short_name}: {name} decks"


def _alike_step(deck: Deck, name: str) -> str:
    # The short name keeps the progress line within its twelve words (ui.md).
    return f"{deck.short_name}: {short_commander_name(name)} decks (alike)"


def _tag_step(deck: Deck, tag: str) -> str:
    return f"{deck.short_name}: {tag} decks (theme)"


class _Steps:
    """Tells a caller where a read is: each step as it starts and as it ends, even when it fails."""

    def __init__(self, on_progress: Progress | None, on_done: Progress | None) -> None:
        self._on_progress = on_progress
        self._on_done = on_done

    @contextmanager
    def running(self, step: str) -> Generator[None]:
        if self._on_progress is not None:
            self._on_progress(step)
        try:
            with requests_for(step):
                yield
        finally:
            if self._on_done is not None:
                self._on_done(step)


def gather(
    deck: Deck,
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool = False,
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
) -> MetaData:
    """Everything `cmdr meta` reads about the deck's commander, from cache when it is under a day old.

    offline reads only the cache, whatever its age: an older copy comes back stale, none unavailable.
    """
    return start_gather(
        deck,
        sources,
        cache_root,
        now=now,
        refresh=refresh,
        offline=offline,
        on_progress=on_progress,
        on_done=on_done,
    )()


def start_gather(
    deck: Deck,
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool = False,
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
    prune: bool = True,
) -> FinishMeta:
    """Start `gather`'s reads that need no TopDeck (the peer decks and the deck's own combos) in the
    background and return at once; calling what it returns reads the tournament lists, the meta field and its
    combos, which wait for TopDeck, and joins all of it. A caller that reads several decks side by side
    passes prune=False and prunes once, when they are all read (`prune_deck_reads`)."""
    if not deck.commanders:
        raise ValueError(f"{deck.name} has no commander")
    name = commander_name(deck.commanders)
    settings = sources.settings
    since = window_start(now(), settings)
    until = utc_today(now())
    folder = cache_root / CACHE_FOLDER

    steps = _Steps(on_progress, on_done)

    def lists() -> Answer[CommanderEntries]:
        with steps.running(f"TopDeck: {name} lists"):
            return _commander_lists(
                name, sources, folder, since, until, now=now, refresh=refresh, offline=offline
            )

    def field() -> Answer[tuple[MetaCommander, ...]]:
        request: Mapping[str, object] = {
            "minEventSize": settings.min_event_size,
            "commanders": settings.meta_commanders,
            "lists": settings.meta_lists,
            "windowDays": settings.window_days,
        }
        with steps.running("TopDeck: the most-played commanders"):
            return cached_answer(
                "tournament-meta",
                request,
                _live(offline, lambda: _meta_field(sources.tournaments, since, until, settings)),
                _cache(folder, "tournament meta", _encode_field, _decode_field),
                now=now,
                refresh=refresh,
                fresh_for=FRESH_FOR,
                errors=_ERRORS,
                stale=sources.tournaments.stale_note,
            )

    def peers() -> Answer[PeerLists]:
        with steps.running(_own_step(deck, name)):
            return _peers(deck, sources, folder, since, now=now, refresh=refresh, offline=offline)

    def own_combos() -> Answer[tuple[ComboDetail, ...]]:
        request = deck_request(deck)
        with steps.running(f"Commander Spellbook: {deck.short_name}'s own combos"):
            return cached_answer(
                cache_item("spellbook-deck", str(deck.id)),
                request,
                _live(offline, partial(_paced_details, sources, request)),
                _cache(folder, "Spellbook deck combos", _encode_combos, _decode_combos),
                now=now,
                refresh=refresh,
                fresh_for=SPELLBOOK_FRESH_FOR,
                errors=_ERRORS,
            )

    def field_and_combos() -> tuple[Answer[tuple[MetaCommander, ...]], Answer[tuple[CommanderCombos, ...]]]:
        answer = field()
        with steps.running("Commander Spellbook: the top commanders' combos"):
            return answer, _meta_combos(answer, sources, folder, now=now, refresh=refresh, offline=offline)

    # Different services, so they run side by side; each client keeps its own pace.
    peer = in_background(peers, name="meta-peers")
    deck_combos = in_background(own_combos, name="meta-combos")

    def finish() -> MetaData:
        own = in_background(lists, name="meta-lists")
        meta = in_background(field_and_combos, name="meta-field")
        field_answer, combos = meta.result()
        data = MetaData(name, since, own.result(), field_answer, peer.result(), combos, deck_combos.result())
        if prune:
            _prune_reads(folder, since, now=now, offline=offline)
        return data

    return finish


def _commander_lists(
    name: str,
    sources: MetaSources,
    folder: Path,
    since: date,
    until: date,
    *,
    now: Clock,
    refresh: bool,
    offline: bool,
) -> Answer[CommanderEntries]:
    settings = sources.settings
    request: Mapping[str, object] = {
        "commander": name,
        "minEventSize": settings.min_event_size,
        "windowDays": settings.window_days,
    }
    return cached_answer(
        cache_item("tournaments", name),
        request,
        _live(offline, lambda: _own_entries(sources.tournaments, name, since, until, settings)),
        _cache(folder, "tournament lists", _encode_entries, _decode_entries),
        now=now,
        refresh=refresh,
        fresh_for=FRESH_FOR,
        errors=_ERRORS,
        stale=sources.tournaments.stale_note,
    )


def gather_peers(
    deck: Deck,
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool = False,
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
) -> MetaData:
    """The recent Archidekt and Moxfield decks for the commander at the deck's bracket and the one above, for
    decks below bracket 5, plus the commander's tournament lists at bracket 4. The rest of what the
    tournaments cover (the most played commanders and their combos) is left unavailable."""
    return start_gather_peers(
        deck,
        sources,
        cache_root,
        now=now,
        refresh=refresh,
        offline=offline,
        on_progress=on_progress,
        on_done=on_done,
    )()


def start_gather_peers(
    deck: Deck,
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool = False,
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
    prune: bool = True,
) -> FinishMeta:
    """Start `gather_peers`'s peer-deck read in the background and return at once; calling what it returns
    reads the tournament lists (bracket 4), which wait for TopDeck, and joins both."""
    if not deck.commanders:
        raise ValueError(f"{deck.name} has no commander")
    name = commander_name(deck.commanders)
    now_utc = now()
    since = window_start(now_utc, sources.settings)
    until = utc_today(now_utc)
    folder = cache_root / CACHE_FOLDER
    read_lists = deck.bracket in TOURNAMENT_BRACKETS

    steps = _Steps(on_progress, on_done)

    def peers() -> Answer[PeerLists]:
        with steps.running(_own_step(deck, name)):
            return _peers(deck, sources, folder, since, now=now, refresh=refresh, offline=offline)

    def lists() -> Answer[CommanderEntries]:
        with steps.running(f"TopDeck: {name} lists"):
            return _commander_lists(
                name, sources, folder, since, until, now=now, refresh=refresh, offline=offline
            )

    peer = in_background(peers, name="meta-peers")

    def finish() -> MetaData:
        # Different services, so the two run side by side.
        own = in_background(lists, name="meta-lists") if read_lists else None
        tournament_lists: Answer[CommanderEntries] = (
            own.result()
            if own is not None
            else Answer(None, AnswerSource.UNAVAILABLE, None, NOT_READ_BELOW_4)
        )
        why = NOT_READ_BELOW_5
        field: Answer[tuple[MetaCommander, ...]] = Answer(None, AnswerSource.UNAVAILABLE, None, why)
        combos: Answer[tuple[CommanderCombos, ...]] = Answer(None, AnswerSource.UNAVAILABLE, None, why)
        own_combos: Answer[tuple[ComboDetail, ...]] = Answer(None, AnswerSource.UNAVAILABLE, None, why)
        peers_answer = peer.result()
        if prune:
            _prune_reads(folder, since, now=now, offline=offline)
        return MetaData(name, since, tournament_lists, field, peers_answer, combos, own_combos)

    return finish


def gather_grace(
    deck: Deck,
    data: MetaData,
    search: GraceSearch,
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool = False,
    warn: Progress | None = None,
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
) -> MetaData:
    """Supplement a sparse grace sample for shares and ideas, leaving the ordinary meta alone."""
    if not search.keys:
        return data
    recent = listed_entries(data)
    peers = data.peers.data.decks if data.peers.data else ()
    matches = sum(search.matches(c.name for c in e.cards) for e in recent)
    matches += sum(search.matches(p.cards) for p in peers)
    days = sources.settings.window_days
    incomplete = bool(
        (data.lists.error and data.lists.error not in NOT_READ)
        or data.peers.error
        or (data.peers.data and data.peers.data.skipped)
    )
    if incomplete and warn:
        warn(f"{deck.short_name}: some ordinary lists were unavailable for grace discovery")
    if matches >= MATCH_TARGET:
        return replace(data, discovery=GraceDiscovery(search.minimum, matches, 0, days, incomplete))

    wider = _GraceGather(
        deck,
        search,
        sources,
        cache_root / CACHE_FOLDER,
        now,
        refresh,
        offline,
        _grace_days(days),
        utc_today(now()),
    )
    with _Steps(on_progress, on_done).running(f"{deck.short_name}: looking for grace cards"):
        return wider.supplement(data, matches, warn, incomplete=incomplete)


@dataclass(slots=True, frozen=True)
class _GraceGather:
    deck: Deck
    search: GraceSearch
    sources: MetaSources
    folder: Path
    now: Clock
    refresh: bool
    offline: bool
    days: int
    until: date

    @property
    def since(self) -> date:
        return self.until - timedelta(days=self.days)

    def supplement(
        self, data: MetaData, matches: int, warn: Progress | None, *, incomplete: bool
    ) -> MetaData:
        peers = data.peers.data.decks if data.peers.data else ()
        jobs: list[tuple[Site, Future[Answer[PeerLists]]]] = []
        if self.sources.settings.peer_decks and data.peers.data is not None:
            ordinary = [p.deck for p in peers]
            ordinary.extend(data.peers.data.cross_posts)
            for site in Site:
                if site is Site.MOXFIELD and self.sources.moxfield is None:
                    continue
                task = partial(self._peers, site, {p.id for p in ordinary if p.site is site})
                jobs.append((site, in_background(task, name=f"grace-{site.value}")))
        lists = self._entries() if data.lists.data is not None else None
        sites = [(site, job.result()) for site, job in jobs]
        if self.offline and (lists is None or _not_fetched(lists)) and all(_not_fetched(a) for _, a in sites):
            return data
        failures = [(site.value, a.error) for site, a in sites if a.error]
        failures.extend(
            (site.value, f"skipped {a.data.skipped} unreadable decks")
            for site, a in sites
            if a.data and a.data.skipped
        )
        if lists and lists.error:
            failures.append(("TopDeck", lists.error))
        if warn:
            for label, error in failures:
                warn(f"{self.deck.short_name}: wider {label} grace search incomplete ({error})")
        incomplete = incomplete or bool(failures)
        entries = self._extra_entries(data, lists)
        additions = self._extra_peers(peers, sites)
        added = len(entries) + len(additions)
        discovery = GraceDiscovery(self.search.minimum, matches + added, added, self.days, incomplete)
        result = replace(data, discovery=discovery)
        if entries and data.lists.data is not None:
            # Widening since must not bring expired non-matches from the ordinary cache back in.
            combined = replace(data.lists.data, known=True, entries=(*listed_entries(data), *entries))
            result = replace(result, since=self.since, lists=replace(data.lists, data=combined))
        if additions and data.peers.data is not None:
            merged = replace(data.peers.data, decks=(*peers, *additions))
            result = replace(result, peers=replace(data.peers, data=merged))
        return result

    def _extra_entries(self, data: MetaData, answer: Answer[CommanderEntries] | None) -> list[Entry]:
        if answer is None or answer.data is None:
            return []
        seen = {(e.tournament.tid, e.standing) for e in listed_entries(data)}
        return [
            e
            for e in answer.data.entries
            if self.since <= e.tournament.held_on <= self.until
            and (e.tournament.tid, e.standing) not in seen
            and self.search.matches(c.name for c in e.cards)
        ]

    def _extra_peers(
        self, peers: Sequence[PeerList], answers: Sequence[tuple[Site, Answer[PeerLists]]]
    ) -> list[PeerList]:
        seen = {p.deck.id for p in peers}
        copies = {site: {_same_list_key(p) for p in peers if p.deck.site is site} for site in Site}
        found: list[PeerList] = []
        for site, answer in answers:
            if answer.data is None:
                continue
            for peer in answer.data.decks:
                key = _same_list_key(peer)
                if peer.deck.id in seen or any(key in keys for s, keys in copies.items() if s is not site):
                    continue
                if peer.deck.updated_at >= _start_of(self.since) and self.search.matches(peer.cards):
                    copies[site].add(key)
                    seen.add(peer.deck.id)
                    found.append(peer)
        return found

    def _entries(self) -> Answer[CommanderEntries]:
        name = commander_name(self.deck.commanders)
        size = self.sources.settings.min_event_size
        item = cache_item("grace-tournaments", name, str(self.deck.id))

        def fetch() -> CommanderEntries:
            # TopDeck filters locally. Search all seats before applying the ordinary list cap.
            entries = self.sources.tournaments.entries(
                name,
                since=self.since,
                until=self.until,
                min_event_size=size,
                sort=EntrySort.NEW,
                limit=sys.maxsize,
            )
            matching = tuple(e for e in entries or () if self.search.matches(c.name for c in e.cards))
            return CommanderEntries(name, bool(entries), matching[:MAX_OWN_ENTRIES])

        with self.sources.searches.hold(item):
            return cached_answer(
                item,
                {"commander": name, "minEventSize": size, **self._request()},
                _live(self.offline, fetch),
                _cache(self.folder, "grace lists", _encode_entries, _decode_entries),
                now=self.now,
                refresh=self.refresh,
                fresh_for=FRESH_FOR,
                errors=_ERRORS,
                stale=self.sources.tournaments.stale_note,
            )

    def _request(self) -> dict[str, object]:
        return {"windowDays": self.days, "cards": sorted(self.search.keys), "minimum": self.search.minimum}

    def _peers(self, site: Site, seen: set[int | str]) -> Answer[PeerLists]:
        group = tuple(self.deck.commanders)
        name = commander_name(group)
        bracket = self.deck.bracket
        limit = min(EXTRA_READS, self.sources.settings.peer_decks)
        item = cache_item("grace", site.value, str(self.deck.id))
        request = {
            **self._request(),
            "commander": name,
            "brackets": list(brackets_to_read(bracket)),
            "user": self.sources.user.casefold(),
            "exclude": sorted(seen, key=str),
            "decks": limit,
            "pages": EXTRA_PAGES,
        }

        def fetch() -> PeerLists:
            reads = DeckReads(self.folder / DECK_READS_FOLDER)
            pick = partial(self.search.candidates, seen=seen, limit=limit)
            if site is Site.MOXFIELD and self.sources.moxfield is not None:
                result = _moxfield_peer_lists(
                    self.sources.moxfield,
                    self.sources,
                    reads,
                    group,
                    bracket,
                    lone_alike=False,
                    since=self.since,
                    now=self.now,
                    item=item,
                    limit=limit,
                    max_pages=EXTRA_PAGES,
                    pick=pick,
                )
            else:
                result = _peer_lists(
                    self.sources,
                    reads,
                    group,
                    bracket,
                    own_id=self.deck.id,
                    since=self.since,
                    now=self.now,
                    item=item,
                    limit=limit,
                    max_pages=EXTRA_PAGES,
                    pick=pick,
                )
            return replace(result, decks=tuple(p for p in result.decks if self.search.matches(p.cards)))

        with self.sources.searches.hold(item):
            return cached_answer(
                item,
                request,
                _live(self.offline, fetch),
                _peer_cache(self.folder, f"{site.value} grace decks"),
                now=self.now,
                refresh=self.refresh,
                fresh_for=peer_fresh_for(item, self.now()),
                errors=_ERRORS,
            )


def gather_for(
    deck: Deck,
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool = False,
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
) -> MetaData:
    """What other players do with the deck's commander: `gather` at bracket 5, else `gather_peers`."""
    return start_gather_for(
        deck,
        sources,
        cache_root,
        now=now,
        refresh=refresh,
        offline=offline,
        on_progress=on_progress,
        on_done=on_done,
    )()


def start_gather_for(
    deck: Deck,
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool = False,
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
    prune: bool = True,
) -> FinishMeta:
    """`gather_for` in two steps, so a caller can read the other sources while TopDeck is still answering:
    the peer-deck and Spellbook reads start now, and calling what comes back waits for TopDeck's."""
    start = start_gather if deck.bracket == CEDH_BRACKET else start_gather_peers
    return start(
        deck,
        sources,
        cache_root,
        now=now,
        refresh=refresh,
        offline=offline,
        on_progress=on_progress,
        on_done=on_done,
        prune=prune,
    )


TOURNAMENTS_STEP = "TopDeck: recent tournaments"


def start_tournament_refresh(
    decks: Iterable[Deck],
    sources: MetaSources,
    *,
    now: Clock,
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
) -> Future[None] | None:
    """Start fetching the days of the window TopDeck's store lacks, in the background, when any deck reads
    tournament lists; None when none does. The reads that follow find the events stored, and a failure is
    remembered by the client for them. The step is reported started before this returns, so it comes
    first among the steps of the sync."""
    if not any(deck.bracket in TOURNAMENT_BRACKETS for deck in decks):
        return None
    current = now()
    since, until = window_start(current, sources.settings), utc_today(current)
    if on_progress is not None:
        on_progress(TOURNAMENTS_STEP)

    def load() -> None:
        try:
            with requests_for(TOURNAMENTS_STEP):
                sources.tournaments.load(since=since, until=until)
        finally:
            if on_done is not None:
                on_done(TOURNAMENTS_STEP)

    def log_unexpected(done: Future[None]) -> None:
        # `load` keeps TopDeck's own failures; anything else would vanish in a future nobody reads.
        error = None if done.cancelled() else done.exception()
        if error is not None:
            log.warning(
                "TopDeck events for %s to %s not fetched: unexpected error", since, until, exc_info=error
            )

    future = in_background(load, name="meta-topdeck")
    future.add_done_callback(log_unexpected)
    return future


@dataclass(slots=True, frozen=True)
class TaggedDecks:
    """The recent Archidekt decks of other commanders that carry one of the deck's theme tags."""

    tag: str
    decks: tuple[PeerList, ...]


@dataclass(slots=True, frozen=True)
class AdjacentDecks:
    """The recent peer decks of the commanders a profile names as playing alike, pooled (ADR 0028), and
    those of other commanders sharing the deck's theme tags, a pool per tag."""

    decks: tuple[PeerList, ...]
    # Each commander group or tag that could not be read, by name, with why.
    errors: tuple[tuple[str, str], ...]
    tagged: tuple[TaggedDecks, ...] = ()
    # Whether a commander group's decks could not be read, so `decks` pools only part of the groups.
    groups_failed: bool = False
    # Each site that could not be read for a group whose other site's decks stood in, with why: reported,
    # never a reason to judge less (ADR 0066).
    unread: tuple[tuple[Site, str], ...] = ()
    # Each site whose refresh failed for a group while its stored decks stood in, with why: reported the same
    # way.
    stale: tuple[tuple[Site, str], ...] = ()


def gather_adjacent(
    deck: Deck,
    groups: Sequence[tuple[str, ...]],
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool = False,
    tags: Sequence[str] = (),
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
    prune: bool = True,
) -> AdjacentDecks:
    """Each group's recent Archidekt and Moxfield decks at the deck's bracket, cached as a deck's own peers
    are; and for each deck tag, the Archidekt ones of any other commander than the deck's own (Moxfield has
    no tag search, ADR 0066). The pool is whatever was gathered: a site unread for a group, while the other
    stood in, is named in `unread` and one whose refresh failed in `stale`, and neither changes anything
    else; a group neither site could read names itself in `errors` and counts as failed."""
    since = window_start(now(), sources.settings)
    folder = cache_root / CACHE_FOLDER
    steps = _Steps(on_progress, on_done)
    decks: dict[tuple[Site, int | str], PeerList] = {}
    errors: list[tuple[str, str]] = []
    unread: list[tuple[Site, str]] = []
    stale: list[tuple[Site, str]] = []
    groups_failed = False
    for group in groups:
        name = commander_name(group)
        with steps.running(_alike_step(deck, name)):
            answer = _peers_on_both_sites(
                group,
                deck.bracket,
                sources,
                folder,
                since,
                own_id=None,
                now=now,
                refresh=refresh,
                offline=offline,
            )
        if answer.data is None:
            errors.append((name, answer.error or "unavailable"))
            groups_failed = True
            continue
        unread.extend(item for item in answer.data.missing if item not in unread)
        stale.extend(item for item in answer.data.stale if item not in stale)
        for peer in answer.data.decks:
            decks.setdefault((peer.deck.site, peer.deck.id), peer)
    own = {name.casefold() for name in deck.commanders}
    tagged: list[TaggedDecks] = []
    for tag in _distinct_tags(tags):
        with steps.running(_tag_step(deck, tag)):
            answer = _tag_peers(
                tag, deck.bracket, sources, folder, since, now=now, refresh=refresh, offline=offline
            )
        if answer.data is None:
            errors.append((f"{tag}-tagged", answer.error or "unavailable"))
            continue
        others = tuple(p for p in answer.data.decks if own.isdisjoint(c.casefold() for c in p.commanders))
        tagged.append(TaggedDecks(tag, others))
    if prune:
        _prune_reads(folder, since, now=now, offline=offline)
    return AdjacentDecks(
        tuple(decks.values()), tuple(errors), tuple(tagged), groups_failed, tuple(unread), tuple(stale)
    )


def prune_deck_reads(cache_root: Path, settings: MetaSettings, *, now: Clock) -> None:
    """Prune once the reads of several decks are all over, as they may share cached deck reads meanwhile."""
    _prune_reads(cache_root / CACHE_FOLDER, window_start(now(), settings), now=now, offline=False)


def _prune_reads(folder: Path, since: date, *, now: Clock, offline: bool) -> None:
    """Drop cached deck reads no run can use again; a cache-only run leaves the cache as it found it."""
    if offline:
        return
    _drop_retired(folder)
    # A later grace search can still use the previous window's unchanged decks.
    today = utc_today(now())
    earliest = today - timedelta(days=_grace_days((today - since).days))
    window_start = _start_of(earliest)
    removed = DeckReads(folder / DECK_READS_FOLDER).prune(now=now(), window_start=window_start)
    if removed:
        log.info("dropped %d cached peer decks nothing will read again", removed)


def _drop_retired(folder: Path) -> None:
    """Delete the cached answers of the EDHTop16 provider, which no run reads again."""
    try:
        retired = list(folder.glob(f"{_RETIRED_PREFIX}*.json"))
    except OSError as error:
        log.warning("could not list the retired EDHTop16 answers in %s: %s", folder, error)
        return
    for path in retired:
        try:
            path.unlink()
        except OSError as error:
            log.warning("could not remove the retired EDHTop16 answer %s: %s", path.name, error)


def _peers(
    deck: Deck,
    sources: MetaSources,
    folder: Path,
    since: date,
    *,
    now: Clock,
    refresh: bool,
    offline: bool,
) -> Answer[PeerLists]:
    group = tuple(deck.commanders)
    return _peers_on_both_sites(
        group, deck.bracket, sources, folder, since, own_id=deck.id, now=now, refresh=refresh, offline=offline
    )


def _peers_on_both_sites(
    group: tuple[str, ...],
    bracket: int | None,
    sources: MetaSources,
    folder: Path,
    since: date,
    *,
    own_id: int | None,
    now: Clock,
    refresh: bool,
    offline: bool,
) -> Answer[PeerLists]:
    """The group's Archidekt decks (`_group_peers`) and its Moxfield ones (`_moxfield_group_peers`), read side
    by side, each at its own pace and under its own caps, and joined (`joined_peers`)."""

    def moxfield_peers(search: MoxfieldSearch) -> Answer[PeerLists]:
        return _moxfield_group_peers(
            group,
            bracket,
            sources,
            folder,
            since,
            search=search,
            alike=own_id is None,
            now=now,
            refresh=refresh,
            offline=offline,
        )

    moxfield = (
        in_background(partial(moxfield_peers, sources.moxfield), name="meta-moxfield")
        if sources.moxfield is not None
        else None
    )
    archidekt = _group_peers(
        group, bracket, sources, folder, since, own_id=own_id, now=now, refresh=refresh, offline=offline
    )
    return joined_peers(archidekt, moxfield.result() if moxfield is not None else None)


def joined_peers(archidekt: Answer[PeerLists], moxfield: Answer[PeerLists] | None) -> Answer[PeerLists]:
    """One answer for both sites' decks, Archidekt's first: a Moxfield deck with the same commanders and
    main cards as an Archidekt one is the same list cross-posted and counts once. A site that could not be
    read is named in `PeerLists.missing` and in the answer's error while the other stands in, a site whose
    refresh failed in `PeerLists.stale` (both are reported, neither changes what is judged), and the
    decks are as fresh as the site that was read: stale when either read one is, as old as the older. The
    answer is unavailable when no site could be read, or one could not and the other found no decks. A
    cache-only read treats a site with nothing stored (`NOT_FETCHED`) as no site at all: no error, not
    missing."""
    if moxfield is None or _not_fetched(moxfield):
        return archidekt
    if _not_fetched(archidekt):
        return moxfield
    sites = ((Site.ARCHIDEKT, archidekt), (Site.MOXFIELD, moxfield))
    error = "; ".join(f"{site.value}: {a.error}" for site, a in sites if a.error) or None
    read = [(a, a.data) for _, a in sites if a.data is not None]
    missing = tuple((site, a.error or "unavailable") for site, a in sites if a.data is None)
    stale = tuple((site, a.error) for site, a in sites if a.source is AnswerSource.STALE and a.error)
    if not read or (missing and not any(lists.decks for _, lists in read)):
        return Answer(None, AnswerSource.UNAVAILABLE, None, error, archidekt.key_problem)
    first = archidekt.data.decks if archidekt.data else ()
    seen = {_same_list_key(p) for p in first}
    later = moxfield.data.decks if moxfield.data else ()
    kept = list(first)
    copies: list[PeerDeck] = []
    for peer in later:
        if _same_list_key(peer) in seen:
            copies.append(peer.deck)
        else:
            kept.append(peer)
    if copies:
        log.info("counted %d Moxfield decks once: Archidekt holds the same lists", len(copies))
    data = PeerLists(tuple(kept), sum(lists.skipped for _, lists in read), missing, stale, tuple(copies))
    times = [a.fetched_at for a, _ in read if a.fetched_at is not None]
    states = {a.source for a, _ in read}
    if AnswerSource.STALE in states:
        source = AnswerSource.STALE
    elif states == {AnswerSource.CACHED}:
        source = AnswerSource.CACHED
    else:
        source = AnswerSource.FETCHED
    return Answer(data, source, min(times) if times else None, error)


def _not_fetched[T](answer: Answer[T]) -> bool:
    """Whether a cache-only read found nothing stored for the answer."""
    return answer.data is None and answer.error == NOT_FETCHED


_ListKey = tuple[frozenset[str], tuple[str, ...], tuple[tuple[str, int], ...] | None]


def _same_list_key(peer: PeerList) -> _ListKey:
    """What a list cross-posted to both sites has the same on each: its commanders, cards and counts."""
    return frozenset(name.casefold() for name in peer.commanders), peer.cards, peer.multiples


def _group_request(name: str, bracket: int | None, sources: MetaSources, reads: int) -> Mapping[str, object]:
    """The question a commander's search answers. The page cap stays the value stored answers were keyed with
    (_COMMANDER_REQUEST_PAGES), whatever the search pages now."""
    settings = sources.settings
    return {
        "commander": name,
        "brackets": list(brackets_to_read(bracket)),
        "pages": _COMMANDER_REQUEST_PAGES,
        "decks": reads,
        "viewFloors": list(VIEW_FLOORS),
        "minDecks": MIN_DECKS,
        "windowDays": settings.window_days,
        "user": sources.user.casefold(),
    }


def _group_peers(
    group: tuple[str, ...],
    bracket: int | None,
    sources: MetaSources,
    folder: Path,
    since: date,
    *,
    own_id: int | None,
    now: Clock,
    refresh: bool,
    offline: bool,
) -> Answer[PeerLists]:
    """Recent Archidekt decks led by the commander, or by both partners, at the bracket.

    The deck's own commander (own_id given) is read in full. A commander the profile names as alike
    (own_id None) is searched smaller and read for an alike_reads(peer_decks) cut of it; an answer stored for
    the deck-sized question also serves it, cut to that many decks.

    An alike answer has an item of its own, because an item keeps one request and a refetch of the 15-deck
    alike answer must not replace the 60-deck own one, the stale fallback when the own refetch fails. While
    the own answer is the newest, it serves the alike question, but it lacks the decks led with a partner or
    Background, which own answers drop; the alike answer's own fetch brings them in. Alike answers stored in
    the own item before this stay accepted there (ADR 0053).
    """
    settings = sources.settings
    name = commander_name(group)
    alike = own_id is None
    full = _group_request(name, bracket, sources, settings.peer_decks)
    reads = alike_reads(settings.peer_decks) if alike else settings.peer_decks
    request = _group_request(name, bracket, sources, reads) if alike else full
    own_item = cache_item("archidekt", name, str(bracket))
    item = cache_item("archidekt-alike", name, str(bracket)) if alike else own_item
    accepted = [Accepted(own_item, request), Accepted(own_item, full)] if alike else []
    # The commander's one lock, so an alike read waits for the own read of it and finds its answer.
    with sources.searches.hold(own_item):
        answer = cached_answer(
            item,
            request,
            _live(
                offline,
                lambda: _peer_lists(
                    sources,
                    DeckReads(folder / DECK_READS_FOLDER),
                    group,
                    bracket,
                    own_id=own_id,
                    since=since,
                    now=now,
                    item=item,
                    limit=reads,
                    max_pages=ALIKE_SEARCH_PAGES_PER_BRACKET if alike else MAX_SEARCH_PAGES,
                ),
            ),
            _peer_cache(folder, "Archidekt decks"),
            now=now,
            refresh=refresh,
            fresh_for=peer_fresh_for(own_item, now()),
            errors=_ERRORS,
            also_accept=accepted,
        )
    return _cut_to(answer, reads)


def _moxfield_group_peers(
    group: tuple[str, ...],
    bracket: int | None,
    sources: MetaSources,
    folder: Path,
    since: date,
    *,
    search: MoxfieldSearch,
    alike: bool,
    now: Clock,
    refresh: bool,
    offline: bool,
) -> Answer[PeerLists]:
    """Recent Moxfield decks led by the commander, or by both partners, at the bracket, under the caps
    `_group_peers` keeps for Archidekt, counted apart from Archidekt's (ADR 0066): the deck's own commander
    read in full, an alike one searched smaller and read for an alike_reads(peer_decks) cut. An alike answer
    has an item of its own, and the own answer, cut, serves it while newer, as on Archidekt."""
    settings = sources.settings
    name = commander_name(group)
    reads = alike_reads(settings.peer_decks) if alike else settings.peer_decks
    pages = ALIKE_SEARCH_PAGES_PER_BRACKET if alike else MAX_SEARCH_PAGES

    def question(decks: int, max_pages: int) -> Mapping[str, object]:
        return {
            "site": Site.MOXFIELD.value,
            "commander": name,
            "brackets": list(brackets_to_read(bracket)),
            "pages": max_pages,
            "decks": decks,
            "viewFloors": list(VIEW_FLOORS),
            "minDecks": MIN_DECKS,
            "windowDays": settings.window_days,
            "user": sources.user.casefold(),
        }

    request = question(reads, pages)
    own_item = cache_item("moxfield", name, str(bracket))
    item = cache_item("moxfield-alike", name, str(bracket)) if alike else own_item
    accepted = [Accepted(own_item, question(settings.peer_decks, MAX_SEARCH_PAGES))] if alike else []
    with sources.searches.hold(own_item):
        answer = cached_answer(
            item,
            request,
            _live(
                offline,
                lambda: _moxfield_peer_lists(
                    search,
                    sources,
                    DeckReads(folder / DECK_READS_FOLDER),
                    group,
                    bracket,
                    lone_alike=alike and len(group) == 1,
                    since=since,
                    now=now,
                    item=item,
                    limit=reads,
                    max_pages=pages,
                ),
            ),
            _peer_cache(folder, "Moxfield decks"),
            now=now,
            refresh=refresh,
            fresh_for=peer_fresh_for(own_item, now()),
            errors=_ERRORS,
            also_accept=accepted,
        )
    return _cut_to(answer, reads)


def _moxfield_peer_lists(
    search: MoxfieldSearch,
    sources: MetaSources,
    reads: DeckReads,
    group: tuple[str, ...],
    bracket: int | None,
    *,
    lone_alike: bool,
    since: date,
    now: Clock,
    item: str,
    limit: int,
    max_pages: int,
    pick: Callable[[Sequence[PeerDeck]], list[PeerDeck]] | None = None,
) -> PeerLists:
    """As `_peer_lists` reads Archidekt; a commander Moxfield has no card for has no decks there."""
    if limit == 0:
        return PeerLists((), 0)
    card_id = search.commander_card_id(group[0])
    if card_id is None:
        log.info("Moxfield knows no card named %s, so it has no decks for %s", group[0], item)
        return PeerLists((), 0)
    found = search.popular_decks(
        card_id,
        brackets=brackets_to_read(bracket),
        since=_start_of(since),
        label=item,
        max_pages=max_pages,
        limit=None if pick else limit,
        readable=_other_players(sources, None),
    )
    wanted = {name.casefold() for name in group}
    return _read_peers(
        sources,
        reads,
        found,
        limit,
        own_id=None,
        now=now,
        keep=lambda read: _led_by(wanted, read, lone=lone_alike),
        read_deck=partial(_read_moxfield_deck, search),
        pick=pick,
    )


def _read_moxfield_deck(search: MoxfieldSearch, peer: PeerDeck) -> DeckRead | None:
    """The deck's list; None, logged, for one Moxfield cannot give, which costs only itself."""
    try:
        return search.deck(str(peer.id))
    except MoxfieldError as error:
        log.warning("skipping Moxfield deck %s: %s", peer.id, error)
    except HttpStatusError as error:
        if error.status not in _MOXFIELD_GONE_STATUSES:
            raise
        log.warning("skipping Moxfield deck %s: %s", peer.id, error)
    return None


def _distinct_tags(tags: Sequence[str]) -> list[str]:
    """Each tag once, in order, compared without case: Archidekt matches tags that way."""
    first: dict[str, str] = {}
    for tag in tags:
        first.setdefault(tag.casefold(), tag)
    return list(first.values())


def alike_reads(peer_decks: int) -> int:
    """How many decks an alike commander's search reads: a quarter of a commander's, rounded up."""
    return -(-peer_decks // ALIKE_READ_DIVISOR)


def tag_reads(peer_decks: int) -> int:
    """How many decks a tag search reads: TAG_SEARCH_READS, and never more than an alike commander's."""
    return min(TAG_SEARCH_READS, alike_reads(peer_decks))


def _cut_to(answer: Answer[PeerLists], reads: int) -> Answer[PeerLists]:
    """The answer with only its `reads` most viewed decks, for one stored when more were read."""
    peers = answer.data
    if peers is None or len(peers.decks) <= reads:
        return answer
    ranked = sorted(peers.decks, key=lambda p: (-p.deck.views, p.deck.id))
    return replace(answer, data=PeerLists(tuple(ranked[:reads]), peers.skipped))


def _tag_peers(
    tag: str,
    bracket: int | None,
    sources: MetaSources,
    folder: Path,
    since: date,
    *,
    now: Clock,
    refresh: bool,
    offline: bool,
) -> Answer[PeerLists]:
    """Recent Archidekt decks of any commander carrying the deck tag, at the bracket and the one above.

    Cached by tag and bracket alone, so every deck wanting the tag shares it; the caller leaves out its own
    commander's decks.
    """
    settings = sources.settings
    key = tag.casefold()
    # The fingerprint keeps the limits answers were stored under (3 pages a bracket, a quarter of peer_decks
    # read), so those still count as fresh; the reads are cut to tag_reads on the way out.
    request: Mapping[str, object] = {
        "tag": key,
        "brackets": list(brackets_to_read(bracket)),
        "pages": _TAG_REQUEST_PAGES,
        "decks": alike_reads(settings.peer_decks),
        "viewFloors": list(VIEW_FLOORS),
        "minDecks": MIN_DECKS,
        "windowDays": settings.window_days,
        "user": sources.user.casefold(),
    }
    item = cache_item("archidekt-tag", key, str(bracket))
    with sources.searches.hold(item):
        answer = cached_answer(
            item,
            request,
            _live(
                offline,
                lambda: _tag_peer_lists(
                    sources,
                    DeckReads(folder / DECK_READS_FOLDER),
                    tag,
                    bracket,
                    since=since,
                    now=now,
                    item=item,
                ),
            ),
            _peer_cache(folder, "Archidekt tagged decks"),
            now=now,
            refresh=refresh,
            fresh_for=peer_fresh_for(item, now()),
            errors=_ERRORS,
        )
    return _cut_to(answer, tag_reads(settings.peer_decks))


def core_request(commander: MetaCommander) -> dict[str, object] | None:
    """The commander and the cards at least COMBO_CORE_SHARE of its lists play, as a Spellbook request."""
    lists = [e for e in commander.entries if e.cards]
    if not lists:
        return None
    counts = Counter(name for e in lists for name in {card.name for card in e.cards})
    names = commander.stats.name.split(" / ")
    core = sorted(n for n, k in counts.items() if k / len(lists) >= COMBO_CORE_SHARE and n not in names)
    return {
        "commanders": [{"card": n, "quantity": 1} for n in names],
        "main": [{"card": n, "quantity": 1} for n in core],
    }


def _meta_combos(
    field: Answer[tuple[MetaCommander, ...]],
    sources: MetaSources,
    folder: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool,
) -> Answer[tuple[CommanderCombos, ...]]:
    if field.data is None:
        return Answer(None, AnswerSource.UNAVAILABLE, None, field.error or "no meta lists")
    cache = _cache(folder, "Spellbook meta combos", _encode_combos, _decode_combos)
    answers: list[tuple[str, Answer[tuple[ComboDetail, ...]]]] = []
    for commander in field.data:
        request = core_request(commander)
        if request is None:
            continue
        item = cache_item("spellbook", commander.stats.name)
        # Decks read side by side share a commander's core; the later ones find the first one's answer.
        with sources.searches.hold(item):
            answer = cached_answer(
                item,
                request,
                _live(offline, partial(_paced_details, sources, request)),
                cache,
                now=now,
                refresh=refresh,
                fresh_for=SPELLBOOK_FRESH_FOR,
                errors=_ERRORS,
            )
        answers.append((commander.stats.name, answer))
    return _combined(answers)


def _paced_details(sources: MetaSources, request: Mapping[str, object]) -> tuple[ComboDetail, ...]:
    sources.spellbook_pacer.wait()
    return sources.spellbook.combo_details(request)


def _combined(
    answers: Sequence[tuple[str, Answer[tuple[ComboDetail, ...]]]],
) -> Answer[tuple[CommanderCombos, ...]]:
    """One answer for every commander's combos: the worst source among them, and the oldest time."""
    found = tuple(CommanderCombos(name, a.data) for name, a in answers if a.data is not None)
    error = "; ".join(sorted({a.error for _, a in answers if a.error})) or None
    if not found:
        return Answer(None, AnswerSource.UNAVAILABLE, None, error or "no meta lists to look in")
    times = [a.fetched_at for _, a in answers if a.fetched_at is not None]
    oldest = min(times) if times else None
    seen = {a.source for _, a in answers}
    if seen & {AnswerSource.STALE, AnswerSource.UNAVAILABLE}:
        return Answer(found, AnswerSource.STALE, oldest, error)
    if seen == {AnswerSource.CACHED}:
        return Answer(found, AnswerSource.CACHED, oldest, None)
    return Answer(found, AnswerSource.FETCHED, oldest, None)


def _live[T](offline: bool, fetch: Callable[[], T]) -> Callable[[Mapping[str, object]], T]:  # noqa: FBT001 — mirrors gather's flag
    def run(_: Mapping[str, object]) -> T:
        if offline:
            raise NotFetchedError(NOT_FETCHED)
        return fetch()

    return run


def _own_entries(
    source: TournamentSource, name: str, since: date, until: date, settings: MetaSettings
) -> CommanderEntries:
    found = source.entries(
        name,
        since=since,
        until=until,
        min_event_size=settings.min_event_size,
        sort=EntrySort.NEW,
        limit=MAX_OWN_ENTRIES,
    )
    return CommanderEntries(name, found is not None, found or ())


def _meta_field(
    source: TournamentSource, since: date, until: date, settings: MetaSettings
) -> tuple[MetaCommander, ...]:
    if settings.meta_commanders == 0:
        return ()
    ranked = source.top_commanders(
        since=since, until=until, min_event_size=settings.min_event_size, count=settings.meta_commanders
    )
    field: list[MetaCommander] = []
    for stats in ranked:
        entries = source.entries(
            stats.name,
            since=since,
            until=until,
            min_event_size=settings.min_event_size,
            sort=EntrySort.TOP,
            limit=settings.meta_lists,
        )
        field.append(MetaCommander(stats, entries or ()))
    return tuple(field)


def _peer_lists(
    sources: MetaSources,
    reads: DeckReads,
    group: tuple[str, ...],
    bracket: int | None,
    *,
    own_id: int | None,
    since: date,
    now: Clock,
    item: str,
    limit: int,
    max_pages: int,
    pick: Callable[[Sequence[PeerDeck]], list[PeerDeck]] | None = None,
) -> PeerLists:
    if limit == 0:
        return PeerLists((), 0)
    found = sources.archidekt.popular_decks(
        group[0],
        brackets=brackets_to_read(bracket),
        since=_start_of(since),
        label=item,
        max_pages=max_pages,
        limit=None if pick else limit,
        readable=_other_players(sources, own_id),
    )
    wanted = {name.casefold() for name in group}
    # The search finds one commander. A deck led by a lone alike commander counts whoever it is paired with;
    # the deck's own commander, and a pair, keep only decks led by exactly those, so a deck pairing it with
    # a partner or Background and one led by only one of a pair are read and dropped.
    lone_alike = own_id is None and len(group) == 1
    return _read_peers(
        sources,
        reads,
        found,
        limit,
        own_id=own_id,
        now=now,
        keep=lambda read: _led_by(wanted, read, lone=lone_alike),
        pick=pick,
    )


def _led_by(wanted: set[str], read: DeckRead, *, lone: bool) -> bool:
    led = {name.casefold() for name in read.commanders}
    return wanted <= led if lone else wanted == led


def _tag_peer_lists(
    sources: MetaSources,
    reads: DeckReads,
    tag: str,
    bracket: int | None,
    *,
    since: date,
    now: Clock,
    item: str,
) -> PeerLists:
    limit = tag_reads(sources.settings.peer_decks)
    if limit == 0:
        return PeerLists((), 0)
    found = sources.archidekt.popular_decks(
        None,
        brackets=brackets_to_read(bracket),
        since=_start_of(since),
        label=item,
        tag=tag,
        max_pages=TAG_SEARCH_PAGES_PER_BRACKET,
        limit=limit,
        readable=_other_players(sources, None),
    )
    return _read_peers(sources, reads, found, limit, own_id=None, now=now, keep=lambda _: True)


def _start_of(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _other_players(sources: MetaSources, own_id: int | None) -> Callable[[PeerDeck], bool]:
    """Whether a deck is another player's: not the user's own, nor the deck being read for."""
    user = sources.user.casefold()
    return lambda deck: deck.owner.casefold() != user and deck.id != own_id


def _read_peers(
    sources: MetaSources,
    reads: DeckReads,
    found: Sequence[PeerDeck],
    limit: int,
    *,
    own_id: int | None,
    now: Clock,
    keep: Callable[[DeckRead], bool],
    read_deck: Callable[[PeerDeck], DeckRead | None] | None = None,
    pick: Callable[[Sequence[PeerDeck]], list[PeerDeck]] | None = None,
) -> PeerLists:
    """The most-viewed other players' decks of a search, read or cached, and filtered by keep. `read_deck`
    reads one deck, None for one that cannot be read; Archidekt's by default."""
    others = list(filter(_other_players(sources, own_id), found))
    read_one = read_deck or partial(_read_archidekt_deck, sources.archidekt)
    lists: list[PeerList] = []
    skipped = 0
    for peer in pick(others) if pick else most_viewed(others, limit=limit):
        read = reads.load(peer, now())
        if read is None:
            read = read_one(peer)
            if read is None:
                # One unreadable deck shouldn't cost the others; the count is shown with the results.
                skipped += 1
                continue
            _keep(reads, peer, read, now())
        if keep(read):
            lists.append(PeerList(peer, read.cards, read.planned, read.multiples, read.commanders))
    return PeerLists(tuple(lists), skipped)


def _read_archidekt_deck(search: ArchidektSearch, peer: PeerDeck) -> DeckRead | None:
    """The deck's list; None, logged, for one that went private, was deleted or does not parse."""
    if not isinstance(peer.id, int):
        raise TypeError(f"{peer.site.value} deck {peer.id!r} is not an Archidekt deck")
    try:
        return read_of(search.deck(peer.id))
    except ArchidektError as error:
        log.warning("skipping Archidekt deck %d: %s", peer.id, error)
    except HttpStatusError as error:
        if error.status not in _DECK_GONE_STATUSES:
            raise
        log.warning("skipping Archidekt deck %d: %s", peer.id, error)
    return None


def _keep(reads: DeckReads, peer: PeerDeck, read: DeckRead, at: datetime) -> None:
    try:
        reads.save(peer, read, at)
    except OSError as error:
        log.warning("could not cache %s deck %s: %s", peer.site.value, peer.id, error)


def _cache[T](
    folder: Path, what: str, encode: Callable[[T], object], decode: Callable[[object], T]
) -> DeckCache[T]:
    return DeckCache(folder, version=CACHE_VERSION, what=what, encode=encode, decode=decode)


def _peer_cache(folder: Path, what: str) -> DeckCache[PeerLists]:
    return _cache(folder, what, _encode_peers, _decode_peers)


def _encode_entry(entry: Entry) -> object:
    t = entry.tournament
    return {
        "standing": entry.standing,
        "tournament": {
            "tid": t.tid,
            "date": t.held_on.isoformat(),
            "size": t.size,
            "topCut": t.top_cut,
        },
        "cards": [[card.name, card.count] for card in entry.cards],
    }


def _decode_entry(raw: object, where: str) -> Entry:
    obj = as_object(raw, where)
    t = req_object(obj, "tournament", where)
    cards: list[DecklistCard] = []
    for index, item in enumerate(req_list(obj, "cards", where)):
        name, count = as_list(item, f"{where}.cards[{index}]")
        if not isinstance(name, str) or not isinstance(count, int):
            raise ShapeError(f"{where}.cards[{index}]: expected [name, count]")
        cards.append(DecklistCard(name, count))
    return Entry(
        standing=req_int(obj, "standing", where),
        tournament=Tournament(
            tid=req_str(t, "tid", where),
            held_on=date.fromisoformat(req_str(t, "date", where)),
            size=req_int(t, "size", where),
            top_cut=req_int(t, "topCut", where),
        ),
        cards=tuple(cards),
    )


def _encode_entries(data: CommanderEntries) -> object:
    return {
        "commander": data.commander,
        "known": data.known,
        "entries": [_encode_entry(e) for e in data.entries],
    }


def _decode_entries(raw: object) -> CommanderEntries:
    obj = as_object(raw, "answer")
    return CommanderEntries(
        commander=req_str(obj, "commander", "answer"),
        known=req_bool(obj, "known", "answer"),
        entries=_decode_entry_list(req_list(obj, "entries", "answer"), "answer.entries"),
    )


def _decode_entry_list(items: Sequence[object], where: str) -> tuple[Entry, ...]:
    return tuple(_decode_entry(item, f"{where}[{index}]") for index, item in enumerate(items))


def _encode_field(field: tuple[MetaCommander, ...]) -> object:
    return [
        {
            "name": c.stats.name,
            "entries": c.stats.entries,
            "topCuts": c.stats.top_cuts,
            "conversion": c.stats.conversion,
            "metaShare": c.stats.meta_share,
            "lists": [_encode_entry(e) for e in c.entries],
        }
        for c in field
    ]


def _decode_field(raw: object) -> tuple[MetaCommander, ...]:
    field: list[MetaCommander] = []
    for index, item in enumerate(as_list(raw, "answer")):
        where = f"answer[{index}]"
        obj = as_object(item, where)
        stats = CommanderStats(
            name=req_str(obj, "name", where),
            entries=req_int(obj, "entries", where),
            top_cuts=req_int(obj, "topCuts", where),
            conversion=req_float(obj, "conversion", where),
            meta_share=req_float(obj, "metaShare", where),
        )
        field.append(
            MetaCommander(stats, _decode_entry_list(req_list(obj, "lists", where), f"{where}.lists"))
        )
    return tuple(field)


def _encode_peer_deck(deck: PeerDeck) -> dict[str, object]:
    # An Archidekt deck carries no site, as answers stored before Moxfield (ADR 0066) do not.
    site: dict[str, object] = {} if deck.site is Site.ARCHIDEKT else {"site": deck.site.value}
    return {
        "id": deck.id,
        "name": deck.name,
        "owner": deck.owner,
        "views": deck.views,
        "updatedAt": deck.updated_at.isoformat(),
        "bracket": deck.bracket,
        **site,
    }


def _decode_peer_deck(d: Mapping[str, object], where: str) -> PeerDeck:
    updated_at = datetime.fromisoformat(req_str(d, "updatedAt", where))
    if updated_at.tzinfo is None:
        raise ShapeError(f"{where}.updatedAt: no time zone")
    site = Site(opt_str(d, "site", where) or Site.ARCHIDEKT.value)
    return PeerDeck(
        id=req_int(d, "id", where) if site is Site.ARCHIDEKT else req_str(d, "id", where),
        name=req_str(d, "name", where),
        owner=req_str(d, "owner", where),
        views=req_int(d, "views", where),
        updated_at=updated_at,
        bracket=opt_int(d, "bracket", where),
        site=site,
    )


def _encode_peers(peers: PeerLists) -> object:
    return {
        "skipped": peers.skipped,
        "decks": [
            {
                **_encode_peer_deck(p.deck),
                "cards": list(p.cards),
                "planned": list(p.planned),
                "multiples": None if p.multiples is None else [[name, count] for name, count in p.multiples],
                "commanders": list(p.commanders),
            }
            for p in peers.decks
        ],
    }


def _decode_peers(raw: object) -> PeerLists:
    # Answers stored before ADR 0050 also hold a "search" field, which nothing reads any more.
    obj = as_object(raw, "answer")
    decks: list[PeerList] = []
    for index, item in enumerate(req_list(obj, "decks", "answer")):
        where = f"answer.decks[{index}]"
        d = as_object(item, where)
        cards = as_list(d.get("cards"), f"{where}.cards")
        # Caches from before ADR 0017 have no "planned"; they read as none until their next refresh.
        planned = as_list(d.get("planned", []), f"{where}.planned")
        if not all(isinstance(card, str) for card in (*cards, *planned)):
            raise ShapeError(f"{where}.cards: expected names")
        decks.append(
            PeerList(
                _decode_peer_deck(d, where),
                tuple(str(card) for card in cards),
                tuple(str(card) for card in planned),
                _multiples(d, where),
                str_list(d, "commanders", where) if "commanders" in d else (),
            )
        )
    return PeerLists(tuple(decks), req_int(obj, "skipped", "answer"))


def _multiples(d: Mapping[str, object], where: str) -> tuple[tuple[str, int], ...] | None:
    raw = d.get("multiples")
    return None if raw is None else decode_multiples(raw, f"{where}.multiples")


def _encode_combos(combos: tuple[ComboDetail, ...]) -> object:
    return [
        {
            "id": c.id,
            "pieces": [{"name": p.name, "type": p.type_line, "zones": list(p.zones)} for p in c.pieces],
            "requirements": list(c.requirements),
            "results": list(c.results),
            "description": c.description,
        }
        for c in combos
    ]


def _decode_combos(raw: object) -> tuple[ComboDetail, ...]:
    combos: list[ComboDetail] = []
    for index, item in enumerate(as_list(raw, "answer")):
        where = f"answer[{index}]"
        obj = as_object(item, where)
        pieces: list[ComboPiece] = []
        for number, piece in enumerate(req_list(obj, "pieces", where)):
            at = f"{where}.pieces[{number}]"
            fields = as_object(piece, at)
            pieces.append(
                ComboPiece(
                    req_str(fields, "name", at), req_str(fields, "type", at), str_list(fields, "zones", at)
                )
            )
        combos.append(
            ComboDetail(
                id=req_str(obj, "id", where),
                pieces=tuple(pieces),
                requirements=str_list(obj, "requirements", where),
                results=str_list(obj, "results", where),
                description=req_str(obj, "description", where),
            )
        )
    return tuple(combos)
