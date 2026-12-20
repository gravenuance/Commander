"""Choosing a grace sample. Titles can suggest a deck to open, only its cards qualify it."""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from commander.answers import card_key
from commander.peersearch import PeerDeck

if TYPE_CHECKING:
    from commander.deckprofile import Profile

MATCH_TARGET = 10
EXTRA_READS = 10
EXTRA_PAGES = 2
_WORDS = re.compile(r"\w{4,}")


@dataclass(frozen=True, slots=True)
class GraceSearch:
    keys: frozenset[str]
    minimum: int

    @classmethod
    def for_profile(cls, profile: "Profile") -> "GraceSearch":
        keys = frozenset(profile.grace_by_key())
        return cls(keys, profile.isolate or min(2, len(keys)))

    def matches(self, names: Iterable[str]) -> bool:
        return len(self.keys.intersection(card_key(name) for name in names)) >= self.minimum

    def candidates(self, peers: Sequence[PeerDeck], *, seen: set[int | str], limit: int) -> list[PeerDeck]:
        """Check likely titles first, then popularity, including decks below the normal view floor."""
        words = [set(_WORDS.findall(key)) for key in self.keys]

        def rank(peer: PeerDeck) -> tuple[int, tuple[int, int, str]]:
            title = set(_WORDS.findall(peer.name.casefold()))
            return -sum(not title.isdisjoint(group) for group in words), peer.rank

        return sorted((p for p in peers if p.id not in seen), key=rank)[:limit]
