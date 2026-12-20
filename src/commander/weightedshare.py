"""One share per card from every list read about a commander: its tournament lists and recent peer decks
(ADR 0026).

Each list or deck gets a weight, recent and well placed ones more. A source's weights are scaled to a mean
of one, so each list still counts as about one vote and the weights only reorder within a source; the two
sources then pool by their list counts. A card counts once per list.

A deck can name grace cards (ADR 0039): a list holding one weighs its factor more, so the lists that play
like the deck count for more. The factors multiply before scaling, up to 10 per match and 40 per list.
A deck can also isolate (ADR 0070): only the lists holding enough grace cards count, as long as
MIN_ISOLATED_LISTS of them do.

A card is only an idea when the lower bound of its share is high enough: the Wilson score interval, taken on
the Kish effective sample size of the weights, so a few heavy lists count as the few they are.
"""

import logging
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import compress
from types import MappingProxyType

from commander.answers import card_key
from commander.deckcache import Clock
from commander.grace import GraceSearch
from commander.metadata import GraceDiscovery, MetaData, PeerList, listed_entries
from commander.tournaments import Entry

log = logging.getLogger(__name__)

# A list or deck weighs half as much for every 30 days since its tournament or last update.
HALF_LIFE_DAYS = 30.0
# The event size a placement counts once over (ADR 0026).
EVENT_SIZE_BASE = 16
# Under about ten players the size factor would reach zero or below; a small event stays a small voice.
MIN_SIZE_FACTOR = 0.25
# 95% confidence, two-sided.
WILSON_Z = 1.96
# The most one grace card can multiply a list's weight by.
MAX_GRACE = 10.0
MAX_LIST_GRACE = 40.0
# Isolating needs this many lists holding the grace cards: under it one list moves a share by 20 points or
# more, so the soft weights are used. The same order as meta.MIN_PEER_LISTS (3) and THIN_LISTS (10), which
# this module cannot import.
MIN_ISOLATED_LISTS = 5
# A card is an idea when the Wilson lower bound of its weighted share reaches this. A backtest's best F1 was
# at 0.32; 0.30 is within noise of it and was chosen for recall.
IDEA_LOWER_BOUND = 0.30


@dataclass(slots=True, frozen=True)
class SourceShare:
    """A card's share of one source: the weighted share, and the raw count of lists playing it."""

    share: float
    count: int
    total: int


@dataclass(slots=True, frozen=True)
class WeightedShare:
    """A card's share of all the lists read (`count` of `total` run it) and its part from each source."""

    share: float
    count: int
    total: int
    # None when that source gave no lists.
    meta: SourceShare | None
    archidekt: SourceShare | None
    # Raw share in the nonmatching lists, when the table compares the two groups.
    other: SourceShare | None = None

    @property
    def lift(self) -> float | None:
        """The difference in raw shares between matching and nonmatching lists."""
        if self.other is None:
            return None
        # Use a common denominator so equal differences take the same rank.
        numerator = self.count * self.other.total - self.other.count * self.total
        return numerator / (self.total * self.other.total)


@dataclass(slots=True, frozen=True)
class Isolation:
    """What the profile's isolate setting did: it asked for lists holding `minimum` grace cards, `matched` of
    the `read` lists did, and `applied` says whether only those were counted."""

    minimum: int
    matched: int
    read: int
    applied: bool

    @property
    def note(self) -> str | None:
        """Why the setting was not applied; None when it was."""
        if self.applied:
            return None
        return (
            f"isolating lists with {self.minimum}+ grace cards matched only {self.matched} of {self.read}, "
            f"under the {MIN_ISOLATED_LISTS} needed: using the grace weights alone"
        )


@dataclass(slots=True, frozen=True)
class ShareTable:
    """Every card's weighted share, by `card_key`; falsy when no list was read."""

    cards: Mapping[str, WeightedShare]
    # What a card no list plays gets: none of the lists read.
    absent: WeightedShare
    # The Kish effective sample size of every list's weight; 0 when no list was read.
    effective_n: float = 0.0
    # How many of the lists counted (only the kept ones when isolating) hold at least one grace card.
    graced: int = 0
    # What the isolate setting did; None when the profile does not ask for it or no list was read.
    isolation: Isolation | None = None
    discovery: GraceDiscovery | None = None

    def __bool__(self) -> bool:
        return self.absent.total > 0

    def of(self, name: str) -> WeightedShare | None:
        """The card's share, zero when no list plays it; None when no list was read at all."""
        return self.cards.get(card_key(name), self.absent) if self else None

    def fractions(self) -> dict[str, float]:
        """Just the weighted shares, by `card_key`."""
        return {key: share.share for key, share in self.cards.items()}

    def is_idea(self, name: str) -> bool:
        """Whether the Wilson lower bound of the card's weighted share, on the effective sample size, reaches
        IDEA_LOWER_BOUND."""
        share = self.cards.get(card_key(name), self.absent)
        return wilson_lower_bound(share.share, self.effective_n) >= IDEA_LOWER_BOUND


# The key of no card, which no list plays.
_NO_CARD = ""
NO_SHARES = ShareTable({}, WeightedShare(0.0, 0, 0, None, None))
# A deck with no grace cards.
NO_GRACE: Mapping[str, float] = MappingProxyType({})


def wilson_lower_bound(share: float, n: float, z: float = WILSON_Z) -> float:
    """The lower end of the Wilson score interval for a share seen in n trials; 0 without any."""
    if n <= 0:
        return 0.0
    centre = share + z * z / (2 * n)
    margin = z * math.sqrt(share * (1 - share) / n + z * z / (4 * n * n))
    return max((centre - margin) / (1 + z * z / n), 0.0)


def effective_sample_size(weights: Iterable[float]) -> float:
    """Kish's n = (sum w)^2 / sum w^2: how many equally weighted lists would carry as much evidence."""
    held = list(weights)
    squares = sum(w * w for w in held)
    return sum(held) ** 2 / squares if squares > 0 else 0.0


def recency_weight(age_days: float) -> float:
    return 0.5 ** (max(age_days, 0.0) / HALF_LIFE_DAYS)


def size_factor(players: int) -> float:
    # One doubling of the field over EVENT_SIZE_BASE counts one more.
    return max(1 + math.log2(max(players, 1) / EVENT_SIZE_BASE), MIN_SIZE_FACTOR)


def placement_weight(entry: Entry) -> float:
    """(N - s + 1) / N for standing s in an event of N players, so 1.0 for the winner and 1/N for last, times
    the event's size factor."""
    players = max(entry.tournament.size, 1)
    percentile = min(max(1 - (entry.standing - 1) / players, 0.0), 1.0)
    return percentile * size_factor(players)


def weighted_shares(
    data: MetaData | None, *, now: Clock, grace: Mapping[str, float] = NO_GRACE, isolate: int | None = None
) -> ShareTable:
    """Each card's weighted share of the commander's lists with a decklist in the window and of its recent
    Archidekt and Moxfield decks, including any found by the deck's grace search.

    grace maps `card_key`s to the factor a list holding the card weighs more by (the profile's, ADR 0039).
    isolate counts only the lists and decks holding at least that many grace cards (ADR 0070), unless fewer
    than MIN_ISOLATED_LISTS do: then every list counts, and the table's `isolation` says so.
    """
    return _weighted_shares(data, now=now, grace=grace, isolate=isolate, compare_other=False)


def idea_shares(
    data: MetaData | None, *, now: Clock, grace: Mapping[str, float], isolate: int | None
) -> ShareTable:
    """Shares for Considering, isolating on the grace search's minimum and comparing with other lists."""
    minimum = GraceSearch.for_keys(grace, isolate).minimum if grace else isolate
    return _weighted_shares(data, now=now, grace=grace, isolate=minimum, compare_other=True)


def _weighted_shares(
    data: MetaData | None, *, now: Clock, grace: Mapping[str, float], isolate: int | None, compare_other: bool
) -> ShareTable:
    if data is None:
        return NO_SHARES
    discovery = data.discovery if grace else None
    moment = now()
    lists = listed_entries(data)
    peers = data.peers.data.decks if data.peers.data else ()
    held_in_lists = [_keys(c.name for c in e.cards) for e in lists]
    held_in_decks = [_keys(p.cards) for p in peers]
    list_weights = [_list_weight(e, moment) for e in lists]
    deck_weights = [deck_weight(p, moment) for p in peers]
    held = [*held_in_lists, *held_in_decks]
    matches = [len(keys.intersection(grace)) >= isolate for keys in held] if isolate is not None else []
    isolation = _isolation(isolate, matches)
    other_total = 0
    other_counts: Counter[str] = Counter()
    if isolation and isolation.applied:
        if compare_other and isolation.matched < isolation.read:
            other_total = isolation.read - isolation.matched
            for keys, match in zip(held, matches, strict=True):
                if not match:
                    other_counts.update(keys)
        lists_kept, decks_kept = matches[: len(lists)], matches[len(lists) :]
        held_in_lists = list(compress(held_in_lists, lists_kept))
        list_weights = list(compress(list_weights, lists_kept))
        held_in_decks = list(compress(held_in_decks, decks_kept))
        deck_weights = list(compress(deck_weights, decks_kept))
    meta = _Source.of(held_in_lists, _graced(list_weights, held_in_lists, grace))
    archidekt = _Source.of(held_in_decks, _graced(deck_weights, held_in_decks, grace))
    total = meta.total + archidekt.total
    if not total:
        return replace(NO_SHARES, discovery=discovery) if discovery is not None else NO_SHARES

    def other_share(key: str) -> SourceShare | None:
        if not other_total:
            return None
        count = other_counts[key]
        return SourceShare(count / other_total, count, other_total)

    cards = {
        key: WeightedShare(
            (meta.weight.get(key, 0.0) + archidekt.weight.get(key, 0.0)) / total,
            meta.count.get(key, 0) + archidekt.count.get(key, 0),
            total,
            meta.share_of(key),
            archidekt.share_of(key),
            other_share(key),
        )
        for key in meta.count.keys() | archidekt.count.keys() | other_counts.keys()
    }
    return ShareTable(
        cards,
        WeightedShare(
            0.0, 0, total, meta.share_of(_NO_CARD), archidekt.share_of(_NO_CARD), other_share(_NO_CARD)
        ),
        effective_sample_size([*meta.scaled, *archidekt.scaled]),
        graced_count([*held_in_lists, *held_in_decks], grace),
        isolation,
        discovery,
    )


def _isolation(isolate: int | None, matches: Sequence[bool]) -> Isolation | None:
    """What isolating on `isolate` grace cards does to these lists; None when it is not asked for or there
    are no lists. A fallback is logged here, so no caller can leave it silent."""
    if isolate is None or not matches:
        return None
    matched = sum(matches)
    isolation = Isolation(isolate, matched, len(matches), matched >= MIN_ISOLATED_LISTS)
    if isolation.note:
        log.warning("%s", isolation.note)
    return isolation


def grace_factor(held: Iterable[str], grace: Mapping[str, float]) -> float:
    """Multiply the distinct matched grace factors up to the list's cap."""
    if not grace or not (matched := grace.keys() & held):
        return 1.0
    cap = min(MAX_GRACE * len(matched), MAX_LIST_GRACE)
    return min(math.prod(grace[key] for key in matched), cap)


def graced_count(held: Iterable[frozenset[str]], grace: Mapping[str, float]) -> int:
    """How many of the lists hold at least one grace card."""
    return sum(1 for keys in held if not keys.isdisjoint(grace))


def list_age_days(entry: Entry, moment: datetime) -> int:
    """Whole days from the entry's tournament to `moment` (UTC date); negative when it is still to come."""
    return (moment.astimezone(UTC).date() - entry.tournament.held_on).days


def event_weight(entry: Entry, moment: datetime) -> float:
    """A list's weight without its placing: half per HALF_LIFE_DAYS since its tournament, times the event's
    size factor."""
    return recency_weight(list_age_days(entry, moment)) * size_factor(entry.tournament.size)


def _graced(
    weights: Sequence[float], held: Sequence[frozenset[str]], grace: Mapping[str, float]
) -> list[float]:
    return [w * grace_factor(keys, grace) for w, keys in zip(weights, held, strict=True)]


def _list_weight(entry: Entry, moment: datetime) -> float:
    return recency_weight(list_age_days(entry, moment)) * placement_weight(entry)


def deck_weight(deck: PeerList, moment: datetime) -> float:
    """What a peer deck weighs: half for every HALF_LIFE_DAYS since it was last updated."""
    return recency_weight((moment - deck.deck.updated_at) / timedelta(days=1))


@dataclass(slots=True, frozen=True)
class _Source:
    total: int
    # Per card, the scaled weights of the lists playing it summed, and how many lists play it.
    weight: Mapping[str, float]
    count: Mapping[str, int]
    # The list weights scaled to a mean of one.
    scaled: Sequence[float]

    @classmethod
    def of(cls, held: Sequence[frozenset[str]], weights: Sequence[float]) -> "_Source":
        scaled = _scaled(weights)
        weight: dict[str, float] = {}
        count: dict[str, int] = {}
        for keys, w in zip(held, scaled, strict=True):
            for key in keys:
                weight[key] = weight.get(key, 0.0) + w
                count[key] = count.get(key, 0) + 1
        return cls(len(held), weight, count, scaled)

    def share_of(self, key: str) -> SourceShare | None:
        if not self.total:
            return None
        return SourceShare(self.weight.get(key, 0.0) / self.total, self.count.get(key, 0), self.total)


def _scaled(weights: Sequence[float]) -> list[float]:
    """The weights divided by their mean, so they add up to the number of lists; all ones when none count."""
    mean = sum(weights) / len(weights) if weights else 0.0
    return [w / mean for w in weights] if mean > 0 else [1.0] * len(weights)


def _keys(names: Iterable[str]) -> frozenset[str]:
    return frozenset(card_key(name) for name in names)


def share_label(share: WeightedShare) -> str:
    return f"{share.share:.0%}"


def share_reason(share: WeightedShare) -> str:
    """'in 34% of meta lists and recent decks (12/35)', naming only the sources there are."""
    sources = " and ".join(
        name for name, part in (("meta lists", share.meta), ("recent decks", share.archidekt)) if part
    )
    return f"in {share_label(share)} of {sources} ({share.count}/{share.total})"


def share_tip(share: WeightedShare) -> str:
    """'12/35 · meta 41% (8/20 lists) · peers 27% (4/15 decks)'; the raw count leads only when two sources
    add up to it. The peers are the commander's recent Archidekt and Moxfield decks."""
    parts: list[str] = []
    if share.meta:
        parts.append(f"meta {share.meta.share:.0%} ({share.meta.count}/{share.meta.total} lists)")
    if share.archidekt:
        parts.append(
            f"peers {share.archidekt.share:.0%} ({share.archidekt.count}/{share.archidekt.total} decks)"
        )
    if share.meta and share.archidekt:
        parts.insert(0, f"{share.count}/{share.total}")
    return " · ".join(parts)
