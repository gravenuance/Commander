"""Ideas for Considering, compiled on every sync (ADR 0028).

Decks at brackets 4 and 5 get the staples of their commander's TopDeck lists ("meta") and of its most-viewed
recent Archidekt and Moxfield decks ("archidekt decks"), the latter at the deck's own bracket and the one
above; lower brackets get the peer decks' only. A card is one of these ideas when the lower bound of its
weighted share, over every list read, reaches IDEA_LOWER_BOUND (ADR 0026); it belongs to the source that
plays it more. An idea's score is that source's weighted share times its weight for the deck's play style
(ADR 0031); adjacent and tagged ideas have no such share and use the pool's recency-weighted one (ADR 0071).
Each source puts at most MAX_PER_SOURCE ideas on the board, highest score first. With grace cards, Considering
uses the matching lists when enough were found and ranks their ideas by lift, then score. An idea with no deck
card to replace is still put on the board, where the app lists it as "No cut yet". A deck whose profile names
commanders that play alike also gets the cards at least half of their pooled recent peer decks play
("adjacent decks"). So does one whose Archidekt theme tags find recent decks of other commanders ("tagged
decks"), each tag's decks a pool of their own. Ideas pass the profile's exclusions, bracket ceiling and
price cap; below bracket 5 also the deck's budget (ADR 0025), those within its working budget first.
EDHREC is never asked (ADR 0003): its rank, from Scryfall's data, only orders the cards an idea could
replace. Every sync also re-judges the open ideas by cmdr or from the old Maybeboard pick-up: one that no
longer passes its source's test is turned down (`rejudge_ideas`).
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from functools import cache
from pathlib import Path

from commander.analysis import game_changers, tagged_count
from commander.answers import card_key
from commander.board import (
    Actor,
    BoardCard,
    BoardService,
    CountChange,
    Origin,
    OriginPool,
    Relabel,
    Status,
    feed_ideas,
    read_board,
)
from commander.budget import resolved_budget
from commander.carddb import CardDb, ResolvedCard, Role, Theme
from commander.deckcache import Clock
from commander.deckprofile import Profile, read_profile, resolve_themes
from commander.deckthemes import merge_themes
from commander.grace import GraceSearch
from commander.meta import (
    MIN_PEER_LISTS,
    PEER_STAPLE_SHARE,
    Basis,
    CardShare,
    Staples,
    all_staples,
    pool_staple_keys,
    pool_staples,
)
from commander.metadata import (
    AdjacentDecks,
    MetaData,
    MetaSources,
    PeerList,
    Progress,
    TaggedDecks,
    gather_adjacent,
    gather_grace,
)
from commander.models import Deck, short_commander_name
from commander.peersearch import Site
from commander.playstyle import Fit
from commander.spellbook import ComboMatches
from commander.store import StoredDeck
from commander.suggest import IdeaFilter, combo_pieces, fast_mana_count, name_keys_of, role_count
from commander.themereading import read_deck_themes
from commander.weightedshare import NO_SHARES, ShareTable, SourceShare, idea_shares

MAX_PER_SOURCE = 50
# The reason `suggest --to-board` gives an idea for a role the deck holds too few of.
_SHORT_ROLE = re.compile(r"(?:^|; )(?P<role>[a-z ]+) is short: \d+ of (?P<target>\d+)")
# The reasons it gives an idea matching the deck's themes, and a card completing combos.
_FITS_THEMES = re.compile(r"(?:^|; )fits the deck's themes")
_COMPLETES_COMBOS = re.compile(r"(?:^|; )completes \d+ combos?\b")
# Why an idea that no longer passes the idea test is turned down on a sync (ADR 0028).
NO_LONGER_MAKES_THE_CUT = "no longer makes the cut"
# The reason of a reconsidered card that none of the lists read plays.
NO_LIST_PLAYS_IT = "reconsidered; no list plays it"


@dataclass(slots=True, frozen=True)
class Idea:
    name: str
    origin: Origin
    reason: str
    # The share that orders the source's ideas: its weighted share for meta and decks, the pool's plain share
    # for adjacent and tagged, which have no weighted share.
    share: float
    # For a tagged idea: the deck tag whose decks play it.
    tag: str | None = None
    # What the deck's play style makes of the card (`playstyle.Weight`): the share's factor in the score.
    multiplier: float = 1.0
    # For an adjacent or tagged idea: how many of the pooled decks play it.
    pool: OriginPool | None = None
    lift: float | None = None

    @property
    def score(self) -> float:
        """What ideas are taken in the order of: the share weighted by the deck's play style."""
        return self.share * self.multiplier


def _best_first(ideas: list[Idea]) -> list[Idea]:
    return sorted(ideas, key=lambda idea: (-(idea.lift or 0.0), -idea.score, idea.name))


def staple_ideas(deck: Deck, staples: Staples, since: date, table: ShareTable = NO_SHARES) -> list[Idea]:
    """The missing staples as ideas, each from the source whose weighted share of it is larger (the plain
    share when `table` holds none): "meta" for the TopDeck lists (also on a tie), else "archidekt decks".
    The rows are staples already: `compile_ideas` picks them by the weighted share's lower bound, and an idea
    carries the chosen source's weighted share from `table`."""
    # What the deck's play style doesn't need (a Turbo deck's interaction) is no idea for it (ADR 0031).
    ideas = [
        _staple_idea(deck, row, staples, since, table) for row in staples.rows if row.fit is not Fit.OFF_PLAN
    ]
    return _best_first(ideas)


def _staple_idea(deck: Deck, row: CardShare, staples: Staples, since: date, table: ShareTable) -> Idea:
    lists = f"{deck.short_name} lists" if staples.basis is Basis.ALL else f"top-cut {deck.short_name} lists"
    parts: list[str] = []
    found = table.of(row.name)
    meta = found.meta if found else SourceShare(row.share, row.lists, staples.lists)
    decks = found.archidekt if found else SourceShare(row.peer_share, row.peer_lists, staples.peers)
    if meta and meta.total:
        parts.append(f"in {meta.count} of {meta.total} {lists} on TopDeck since {since}")
    if decks and decks.total:
        scope = "" if table.discovery or table.isolation else "most-viewed recent "
        parts.append(f"in {decks.count} of {decks.total} {scope}{staples.sites} decks")
    reason = "; ".join(parts)
    lift = found.lift if found else None
    if meta and meta.total and (not decks or not decks.total or meta.share >= decks.share):
        return Idea(row.name, Origin.META, reason, meta.share, multiplier=row.multiplier, lift=lift)
    return Idea(
        row.name, Origin.DECKS, reason, decks.share if decks else 0.0, multiplier=row.multiplier, lift=lift
    )


def _pooled_reason(row: CardShare, total: int, decks: str) -> str:
    """ "in 4 of 9 <decks>", with the recency named when the plain count is under half, since only the newer
    decks' weight (ADR 0071) lets the card pass then."""
    reason = f"in {row.peer_lists} of {total} {decks}"
    return f"{reason}, newer ones counting more" if row.peer_lists / total < PEER_STAPLE_SHARE else reason


def adjacent_ideas(
    deck: Deck,
    pool: Sequence[PeerList],
    groups: Sequence[tuple[str, ...]],
    db: CardDb,
    *,
    now: Clock,
) -> list[Idea]:
    """The staples of the adjacent commanders' pooled decks the deck misses, highest score first; newer
    decks count more (ADR 0071)."""
    if not groups or len(pool) < MIN_PEER_LISTS:
        return []
    names = [" + ".join(short_commander_name(name) for name in group) for group in groups]
    who = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    ideas = [
        Idea(
            row.name,
            Origin.ADJACENT,
            _pooled_reason(row, len(pool), f"recent {who} decks"),
            row.peer_share,
            multiplier=row.multiplier,
            pool=OriginPool(row.peer_lists, len(pool), row.peer_share),
        )
        for row in pool_staples(deck, pool, db, now=now)
        if row.fit is not Fit.OFF_PLAN
    ]
    return _best_first(ideas)


def tagged_ideas(deck: Deck, pools: Sequence[TaggedDecks], db: CardDb, *, now: Clock) -> list[Idea]:
    """The staples of each tag's decks the deck misses; a card several tags' decks play belongs to the tag
    playing it most (the first on a tie), newer decks counting more (ADR 0071). Highest score first."""
    best: dict[str, Idea] = {}
    for pool in pools:
        if len(pool.decks) < MIN_PEER_LISTS:
            continue
        for row in pool_staples(deck, pool.decks, db, now=now):
            if row.fit is Fit.OFF_PLAN:
                continue
            idea = Idea(
                row.name,
                Origin.TAGGED,
                _pooled_reason(row, len(pool.decks), f"recent decks tagged {pool.tag}"),
                row.peer_share,
                pool.tag,
                row.multiplier,
                OriginPool(row.peer_lists, len(pool.decks), row.peer_share),
            )
            seen = best.get(row.name.casefold())
            if seen is None or idea.score > seen.score:
                best[row.name.casefold()] = idea
    return _best_first(list(best.values()))


def deck_shares(
    stored: StoredDeck, data: MetaData, *, now: Clock, warn: Callable[[str], None] | None = None
) -> Callable[[], ShareTable]:
    """The deck's weighted shares, worked out when first asked and kept: a merge hands it to `rejudge_ideas`,
    `relabel_legacy_ideas` and `compile_ideas` (their `share_table`), which then share one. `warn` is told
    when isolation could not be applied (once, when the shares are worked out)."""

    def shares() -> ShareTable:
        table = _profile_shares(read_profile(stored.folder), data, now)
        if warn and table.isolation and table.isolation.note:
            warn(f"{stored.deck.short_name}: {table.isolation.note}")
        return table

    return cache(shares)


def _profile_shares(profile: Profile, data: MetaData, now: Clock) -> ShareTable:
    return idea_shares(data, now=now, grace=profile.grace_by_key(), isolate=profile.isolate)


def compile_ideas(
    stored: StoredDeck,
    data: MetaData,
    db: CardDb,
    *,
    now: Clock,
    adjacent: Sequence[PeerList] = (),
    tagged: Sequence[TaggedDecks] = (),
    share_table: Callable[[], ShareTable] | None = None,
) -> dict[Origin, list[BoardCard]]:
    """Put each source's top ideas on the deck's board; what each added.

    adjacent holds the pooled decks of the commanders the deck's profile names as alike (ADR 0028); tagged
    the decks of other commanders found by each of the deck's theme tags. share_table is `deck_shares` when
    the caller shares it with other steps.
    Ideas cmdr already put on the board for a source count towards its MAX_PER_SOURCE, so repeated syncs
    settle on the current top ideas rather than piling up; cards by you or Claude, or from another source,
    take no place. A turned-down idea takes no place unless its weighted share has risen by RETURN_RISE
    since it was turned down, and an applied card the deck no longer holds is an idea like any other
    (`feed_ideas`).
    """
    deck = stored.deck
    profile = read_profile(stored.folder)
    table = share_table() if share_table else _profile_shares(profile, data, now)
    ideas = staple_ideas(deck, all_staples(deck, data, db, is_staple=table.is_idea), data.since, table)
    if table.isolation is None or not table.isolation.applied:
        ideas += adjacent_ideas(deck, adjacent, profile.adjacent, db, now=now)
        ideas += tagged_ideas(deck, tagged, db, now=now)
    shares = table.fractions() or None
    board = read_board(stored.folder)
    main = db.resolve(deck.main_cards)
    infos = db.cards_named(idea.name for idea in ideas)
    budget = resolved_budget(deck.bracket, main, profile.max_card_cents)
    screen = IdeaFilter(
        db,
        resolve_themes(profile, db).exclude,
        name_keys_of(profile.exclude_cards),
        deck.bracket,
        len(game_changers(main)),
        profile.bracket_ceiling,
        budget,
        extra_turns=tagged_count(main, Role.EXTRA_TURN),
        fast_mana=fast_mana_count(main),
    )
    banned = screen.banned(info.oracle_id for info in infos.values())

    def within(idea: Idea) -> bool:
        info = infos.get(idea.name.casefold())
        return budget.within(info.cheapest_cents if info else None)

    # Keep the idea ranking within each part of the working budget (ADR 0025).
    ideas.sort(key=lambda idea: not within(idea))
    service = BoardService(stored.folder, deck, db, now=now)
    added: dict[Origin, list[BoardCard]] = {}
    for origin in Origin:
        added[origin] = []
        placed = 0
        for idea in (i for i in ideas if i.origin is origin):
            if placed >= MAX_PER_SOURCE:
                break
            info = infos.get(idea.name.casefold())
            if info is None or screen.admit(info, banned) is None:
                continue
            existing = board.find(idea.name)
            if existing is not None and existing.status not in {Status.REJECTED, Status.APPLIED}:
                if existing.origin is origin and existing.source is Actor.CMDR:
                    if idea.pool is not None and existing.origin_pool is None:
                        service.remember_pool(existing.id, idea.pool)
                    placed += 1
                continue
            # One at a time: a card the board refuses (banned, off colour) or a turned-down one the meta
            # does not bring back takes no place.
            new = feed_ideas(
                service,
                {idea.name: idea.reason},
                (),
                board,
                shares=shares,
                origin=origin,
                origin_tag=idea.tag,
                origin_pool=idea.pool,
            )
            added[origin].extend(new)
            placed += len(new)
    return added


@dataclass(slots=True, frozen=True)
class _IdeaJudge:
    """What `rejudge_ideas` tests an open idea against: the lists read and the pools of decks."""

    data: MetaData
    table: ShareTable
    profile: Profile
    # The keys at least half of the alike decks' pool plays; None when a group's decks could not be read or
    # the pool is too small to name staples. The same for each tag's pool.
    adjacent_keys: frozenset[str] | None
    # By casefolded tag; a tag with no entry here had its pool read wrongly or not at all.
    tag_keys: Mapping[str, frozenset[str] | None]
    # The casefolded theme tags the deck carries now; a tagged idea's tag that is not among them is gone.
    deck_tags: frozenset[str]
    # How many deck cards fill a role now, as the suggestions count them; worked out when first asked.
    held_roles: Callable[[Role], int]
    # The casefolded names of the cards that complete a near-miss combo of the deck's saved, fresh combo list;
    # None without one. Worked out when first asked.
    combo_piece_keys: Callable[[], frozenset[str] | None]
    # Whether the card matches a theme the deck has now; None when it has none or the card is unknown.
    fits_theme: Callable[[str], bool | None]

    def shortfall_met(self, card: BoardCard) -> bool:
        """Whether a `suggest --to-board` idea filed for a short role ("ramp is short: 8 of 10") finds the
        deck holding the role's target now. Any other reason is not a claim to test."""
        found = _SHORT_ROLE.search(card.reason)
        if found is None:
            return False
        try:
            role = Role(found["role"])
        except ValueError:
            return False
        return self.held_roles(role) >= int(found["target"])

    def source_gone(self, card: BoardCard) -> bool:
        """Whether the profile or isolation leaves this pooled idea to the commander's own test."""
        if self.table.isolation and self.table.isolation.applied:
            return card.origin in {Origin.ADJACENT, Origin.TAGGED}
        return (card.origin is Origin.ADJACENT and not self.profile.adjacent) or (
            card.origin is Origin.TAGGED
            and (not self.profile.tag_search or (card.origin_tag or "").casefold() not in self.deck_tags)
        )

    def commanders_test(self, card: BoardCard) -> bool | None:
        """Whether the card passes the test of the commander's own lists; None when none was read."""
        return self.table.is_idea(card.name) if self.table else None

    def still_an_idea(self, card: BoardCard) -> bool:
        match card.origin:
            case Origin.ADJACENT | Origin.TAGGED if self.source_gone(card):
                return self.commanders_test(card) is not False
            case Origin.ADJACENT:
                keys = self.adjacent_keys
            case Origin.TAGGED:
                keys = self.tag_keys.get((card.origin_tag or "").casefold())
            case Origin.META if self.data.lists.data is not None and self.table:
                return self.table.is_idea(card.name)
            case Origin.DECKS if self.data.peers.data is not None:
                return self.table.is_idea(card.name) if self.table else True
            case None:
                return self.old_pick_up_stands(card)
            case _:
                return True
        return keys is None or card_key(card.name) in keys

    def old_pick_up_stands(self, card: BoardCard) -> bool:
        """A card with no origin: an old Maybeboard pick-up faces the idea test of the lists read, a
        `suggest --to-board` idea what it was filed for."""
        if card.source is Actor.CMDR:
            return self.suggestion_stands(card)
        if card.source is Actor.ARCHIDEKT and self.table:
            return self.table.is_idea(card.name)
        return True

    def suggestion_stands(self, card: BoardCard) -> bool:
        """Whether what a `suggest --to-board` idea was filed for still holds: a role still short, the deck's
        themes still fitting, the combo still one card away. A claim that cannot be tested now (no saved
        combo list, no themes) is left out; with none left, or one holding, the idea stands."""
        holding: list[bool] = []
        if _SHORT_ROLE.search(card.reason):
            holding.append(not self.shortfall_met(card))
        if _FITS_THEMES.search(card.reason) and (fits := self.fits_theme(card.name)) is not None:
            holding.append(fits)
        if _COMPLETES_COMBOS.search(card.reason) and (keys := self.combo_piece_keys()) is not None:
            holding.append(card_key(card.name) in keys)
        return not holding or any(holding)


def rejudge_ideas(
    stored: StoredDeck,
    data: MetaData,
    db: CardDb,
    *,
    now: Clock,
    adjacent: Sequence[PeerList] | None = None,
    tagged: Sequence[TaggedDecks] = (),
    share_table: Callable[[], ShareTable] | None = None,
    saved_combos: Callable[[], ComboMatches | None] | None = None,
) -> list[BoardCard]:
    """Turn down the open ideas by cmdr or from the old Maybeboard pick-up that no longer pass the test new
    ideas pass; what it turned down, with the reason on the activity line (ADR 0028).

    Meta and Archidekt-deck ideas, and old pick-ups with no origin, are tested with `ShareTable.is_idea`,
    but only against sources read now: none without a list, no meta idea without the TopDeck lists and no
    deck idea without any peer decks (whichever site gave them, ADR 0066). An alike idea is tested by the
    half of the pooled decks' recency weight that plays it, a tagged one by its own tag's pool; `adjacent`
    is None when a group's decks could not be read, and a pool too small to name staples judges nothing. An
    alike idea whose commander groups the profile no longer lists, and a tagged one while the profile's tag
    search is off, have lost their source, as do both pooled sources while isolation applies. They face
    the commander's own test (`ShareTable.is_idea`). A failing one is turned down and a passing one relabelled
    to the source that plays it more (`relabel_pooled_open`). Without a list read, both wait. An old
    `suggest --to-board` idea (by cmdr, no
    origin) is turned down once what it was filed for no longer holds: the deck holds its short role's
    target, it matches none of the deck's themes as `suggest` reads them now, or it completes no near-miss
    combo of the saved combo list. That list is `saved_combos`, which gives the deck's fresh one or None
    (`suggest.fresh_saved_combos`); with none, and with no themes, those two reasons are left untested.
    Cards by you or Claude, and queued, applied or turned-down ones, are never touched
    (`turn_down_open` checks the card is still open), nor is one the user reopened until they decide it.
    share_table is `deck_shares` when the caller shares it with other steps.
    """
    profile = read_profile(stored.folder)
    table = share_table() if share_table else _profile_shares(profile, data, now)

    @cache
    def main() -> list[ResolvedCard]:
        return db.resolve(stored.deck.main_cards)

    @cache
    def piece_keys() -> frozenset[str] | None:
        matches = saved_combos() if saved_combos else None
        if matches is None:
            return None
        # No bracket or game changers: combo_pieces uses them only to mark a piece, never to drop one.
        pieces = combo_pieces(main(), matches, db, bracket=None, changers=0)
        return frozenset(card_key(piece.name) for piece in pieces)

    @cache
    def themes() -> Theme:
        return merge_themes(stored.deck, profile, db).resolved.themes

    def fits_theme(name: str) -> bool | None:
        theme = themes()
        info = None if theme.empty else db.cards_named([name]).get(name.casefold())
        return None if info is None else bool(db.matching(theme, [info.oracle_id]))

    judge = _IdeaJudge(
        data,
        table,
        profile,
        None if adjacent is None else pool_staple_keys(adjacent, now=now),
        {pool.tag.casefold(): pool_staple_keys(pool.decks, now=now) for pool in tagged},
        frozenset(tag.casefold() for tag in search_tags(stored.deck, profile, db)),
        lambda role: role_count(main(), role),
        piece_keys,
        fits_theme,
    )

    open_cards = [
        card
        for card in read_board(stored.folder).cards
        if card.source in {Actor.CMDR, Actor.ARCHIDEKT}
        and card.status is Status.OPEN
        and not card.reconsidered
    ]
    failing = [card for card in open_cards if not judge.still_an_idea(card)]
    passing_orphans = [card for card in open_cards if judge.source_gone(card) and judge.commanders_test(card)]
    if not failing and not passing_orphans:
        return []
    service = BoardService(stored.folder, stored.deck, db, now=now)
    labels = _labels(stored.deck, data, db, table, passing_orphans)
    for card in passing_orphans:
        service.relabel_pooled_open(card.id, labels[card.id])
    shares = table.fractions()
    turned_down = (
        service.turn_down_open(card.id, NO_LONGER_MAKES_THE_CUT, shares.get(card_key(card.name), 0.0))
        for card in failing
    )
    return [card for card in turned_down if card is not None]


def idea_labels(
    deck: Deck, data: MetaData | None, db: CardDb, table: ShareTable, cards: Sequence[BoardCard]
) -> dict[str, Relabel]:
    """What the lists read make of each relabellable card, by board id: the source that plays it more (the
    meta on a tie) with the reason a compiled idea of it has, as `staple_ideas` words it. A card no list
    plays, or no data at all, gets only the plain reason (`NO_LIST_PLAYS_IT`). Cards that are not
    relabellable (alike and tagged ideas among them) are left out. A play style that finds the card off
    plan does not stop the label: the user chose the card."""
    return _labels(deck, data, db, table, [card for card in cards if card.relabellable])


def _labels(
    deck: Deck, data: MetaData | None, db: CardDb, table: ShareTable, chosen: Sequence[BoardCard]
) -> dict[str, Relabel]:
    if not chosen:
        return {}
    wanted = {card_key(card.name) for card in chosen if (share := table.of(card.name)) and share.count}
    found: dict[str, Idea] = {}
    if data is not None and wanted:
        staples = all_staples(deck, data, db, is_staple=lambda name: card_key(name) in wanted)
        for row in staples.rows:
            found[card_key(row.name)] = _staple_idea(deck, row, staples, data.since, table)
    reason = (
        "reconsidered; no matching list plays it"
        if table.isolation and table.isolation.applied
        else NO_LIST_PLAYS_IT
    )
    labels: dict[str, Relabel] = {}
    for card in chosen:
        idea = found.get(card_key(card.name))
        labels[card.id] = Relabel(idea.origin, idea.reason) if idea else Relabel(None, reason)
    return labels


def relabel_legacy_ideas(
    stored: StoredDeck,
    data: MetaData,
    db: CardDb,
    *,
    now: Clock,
    share_table: Callable[[], ShareTable] | None = None,
) -> list[BoardCard]:
    """Label the open ideas of the old Maybeboard pick-up that pass the idea test as ideas cmdr compiled,
    from the source that plays them more, so none stays neutral in Considering; what it relabelled. Nothing
    without a list read (`rejudge_ideas` judges none then either). share_table is `deck_shares` when the
    caller shares it with other steps."""
    table = (share_table or deck_shares(stored, data, now=now))()
    if not table:
        return []
    legacy = [
        card
        for card in read_board(stored.folder).cards
        if card.source is Actor.ARCHIDEKT
        and card.status is Status.OPEN
        and card.relabellable
        and table.is_idea(card.name)
    ]
    labels = idea_labels(stored.deck, data, db, table, legacy)
    service = BoardService(stored.folder, stored.deck, db, now=now)
    relabelled = (service.relabel_open(card.id, labels[card.id]) for card in legacy)
    return [card for card in relabelled if card is not None]


def search_tags(deck: Deck, profile: Profile, db: CardDb) -> list[str]:
    """The deck tags whose decks are searched: none while the profile's tag search is off, else at most the
    MAX_SEARCH_TAGS that the most of the deck's main cards match, ties in Archidekt's tag order."""
    if not profile.tag_search:
        return []
    return read_deck_themes(deck, profile, db).names


@dataclass(slots=True, frozen=True)
class MergedIdeas:
    """What one pass over a deck's board updated from the meta and peer pools."""

    closed: list[BoardCard]
    counts_cleared: list[CountChange]
    turned_down: list[BoardCard]
    ideas: dict[Origin, list[BoardCard]]


def merge_deck_ideas(
    stored: StoredDeck,
    data: MetaData,
    pools: AdjacentDecks,
    db: CardDb,
    *,
    now: Clock,
    saved_combos: Callable[[], ComboMatches | None] | None = None,
) -> MergedIdeas:
    """Close held ideas and met counts, rejudge and relabel open ideas, then compile new ones."""
    # Before the re-judge, so a held card is closed and not turned down for its share.
    service = BoardService(stored.folder, stored.deck, db, now=now)
    closed = service.close_held()
    counts_cleared = service.clear_met_counts()
    shares = deck_shares(stored, data, now=now)
    turned_down = rejudge_ideas(
        stored,
        data,
        db,
        now=now,
        adjacent=None if pools.groups_failed else pools.decks,
        tagged=pools.tagged,
        share_table=shares,
        saved_combos=saved_combos,
    )
    relabel_legacy_ideas(stored, data, db, now=now, share_table=shares)
    ideas = compile_ideas(
        stored,
        data,
        db,
        now=now,
        adjacent=pools.decks,
        tagged=pools.tagged,
        share_table=shares,
    )
    return MergedIdeas(closed, counts_cleared, turned_down, ideas)


def gather_idea_pools(
    stored: StoredDeck,
    db: CardDb,
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    offline: bool = False,
    warn: Callable[[str], None],
    on_progress: Progress | None = None,
    on_done: Progress | None = None,
    prune: bool = True,
) -> AdjacentDecks:
    """The recent decks of the commanders the deck's profile names as alike, and of other commanders carrying
    its theme tags (only when the profile turns the tag search on), gathered first (ADR 0028); a commander or
    tag whose decks cannot be read is named to warn, and the rest carry on."""
    profile = read_profile(stored.folder)
    tags = search_tags(stored.deck, profile, db)
    pools = gather_adjacent(
        stored.deck,
        profile.adjacent,
        sources,
        cache_root,
        now=now,
        refresh=refresh,
        offline=offline,
        tags=tags,
        on_progress=on_progress,
        on_done=on_done,
        prune=prune,
    )
    for name, why in pools.errors:
        warn(f"{stored.deck.short_name}: no recent {name} decks to learn from ({why})")
    return pools


def compile_ideas_with_adjacent(
    stored: StoredDeck,
    data: MetaData,
    db: CardDb,
    sources: MetaSources,
    cache_root: Path,
    *,
    now: Clock,
    refresh: bool,
    warn: Callable[[str], None],
    on_progress: Progress | None = None,
) -> dict[Origin, list[BoardCard]]:
    """`compile_ideas` with the pools `gather_idea_pools` reads; each site unread for the alike commanders is
    named to warn once, and each whose refresh failed."""
    data = gather_grace(
        stored.deck,
        data,
        GraceSearch.for_profile(read_profile(stored.folder)),
        sources,
        cache_root,
        now=now,
        refresh=refresh,
        warn=warn,
        on_progress=on_progress,
    )
    shares = deck_shares(stored, data, now=now, warn=warn)
    isolation = shares().isolation
    if isolation and isolation.applied:
        return compile_ideas(stored, data, db, now=now, share_table=shares)
    pools = gather_idea_pools(
        stored, db, sources, cache_root, now=now, refresh=refresh, warn=warn, on_progress=on_progress
    )
    for site, why in _first_per_site(pools.unread):
        warn(unread_site_warning(site, why))
    for site, why in _first_per_site(pools.stale):
        warn(stale_site_warning(site, why))
    return compile_ideas(
        stored, data, db, now=now, adjacent=pools.decks, tagged=pools.tagged, share_table=shares
    )


def _first_per_site(items: Iterable[tuple[Site, str]]) -> list[tuple[Site, str]]:
    first: dict[Site, str] = {}
    for site, why in items:
        first.setdefault(site, why)
    return list(first.items())


def unread_site_prefix(site: Site) -> str:
    """How `unread_site_warning` starts for the site, whatever the reason."""
    return f"{site.value} decks could not be read"


def unread_site_warning(site: Site, why: str) -> str:
    """That a peer-deck site could not be read; the ideas were judged by the decks that were (ADR 0066)."""
    return f"{unread_site_prefix(site)} ({why}); ideas are judged by the decks that were read"


def stale_site_prefix(site: Site) -> str:
    """How `stale_site_warning` starts for the site, whatever the reason."""
    return f"{site.value} decks could not be refreshed"


def stale_site_warning(site: Site, why: str) -> str:
    """That a peer-deck site could not be refreshed, so its stored decks stand in (ADR 0066)."""
    return f"{stale_site_prefix(site)} ({why}); ideas use the copy read earlier"


def ideas_summary(added: dict[Origin, list[BoardCard]]) -> str:
    """ "+2 from meta, +1 from archidekt decks", or "no new ideas"."""
    parts = [f"+{len(cards)} from {origin.value}" for origin, cards in added.items() if cards]
    return ", ".join(parts) or "no new ideas"
