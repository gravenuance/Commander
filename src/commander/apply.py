"""Turn a plan into checked changes against a deck as it is on Archidekt now, and save them (ADR 0004)."""

import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum

from commander.analysis import game_changers, tagged_count
from commander.archidekt import ArchidektError, AuthError
from commander.archidekt_edit import (
    ArchidektEditor,
    CardEdit,
    EditKind,
    EntryState,
    LiveDeck,
    ReadBackError,
    label_value,
    new_entry_state,
)
from commander.bracketcheck import is_fast_mana
from commander.carddb import CardDb, CardInfo, Printing, Role, front_type, name_keys
from commander.copylimit import copy_limit
from commander.models import COMMANDER_CATEGORY, DONT_HAVE_LABEL, Deck, DeckCard
from commander.net import NetworkError
from commander.plan import AddCard, Plan, RemoveCard
from commander.pricing import FOIL_FINISH, NONFOIL_FINISH
from commander.scryfall import SetCard
from commander.suggest import BracketRaise, card_raise, deck_identity, fast_mana_count

log = logging.getLogger(__name__)

# The category Archidekt files a new card under is its first card type in this order.
_TYPE_CATEGORIES = (
    "Land",
    "Creature",
    "Planeswalker",
    "Battle",
    "Instant",
    "Sorcery",
    "Artifact",
    "Enchantment",
)
COMMANDER_DECK_SIZE = 100
# How long to wait before reading the account's card labels a second time after a failed read.
LABEL_RETRY_SECONDS = 3.0
# The Maybeboard and Sideboard are retired (ADR 0035): a plan may not add a card to either.
_RETIRED_CATEGORIES = frozenset({"maybeboard", "sideboard"})


class ChangeKind(Enum):
    ADD = "add"
    MORE = "more copies"
    FEWER = "fewer copies"
    REMOVE = "remove"


@dataclass(slots=True, frozen=True)
class Change:
    kind: ChangeKind
    name: str
    before: int
    after: int
    category: str
    in_deck: bool
    # The printing: for an add the one chosen, otherwise the deck's own.
    set_code: str
    collector_number: str
    scryfall_id: str
    price_cents: int | None = None
    # Archidekt's finish modifier for an add: the printing's price is the one for this finish.
    finish: str = NONFOIL_FINISH
    raises: BracketRaise | None = None
    # Known for cards already in the deck; looked up on Archidekt for adds when saving.
    card_id: int | None = None
    entry_id: int | None = None

    @property
    def counted_before(self) -> int:
        return self.before if self.in_deck else 0

    @property
    def counted_after(self) -> int:
        return self.after if self.in_deck else 0


@dataclass(slots=True, frozen=True)
class Resolution:
    deck: Deck
    changes: tuple[Change, ...]
    problems: tuple[str, ...]
    warnings: tuple[str, ...]
    # Lines of the plan the deck already meets.
    skipped: tuple[str, ...] = ()

    @property
    def main_before(self) -> int:
        return self.deck.main_count

    @property
    def main_after(self) -> int:
        delta = sum(c.counted_after - c.counted_before for c in self.changes)
        return self.deck.main_count + delta


@dataclass(slots=True, frozen=True)
class _Pick:
    """The printing an add saves, in the finish that makes it cheapest, and what that costs."""

    printing: Printing
    finish: str
    cents: int | None

    def order(self) -> tuple[int, bool, str, str]:
        # Cheapest first; at the same price a nonfoil; then the same order every run.
        return (
            self.cents or 0,
            self.finish != NONFOIL_FINISH,
            self.printing.set_code,
            self.printing.collector_number,
        )


@dataclass(slots=True)
class _Resolver:
    deck: Deck
    db: CardDb
    categories: Mapping[str, bool]
    # The bracket an add's raise is measured from: the deck's, else its estimate's lowest (ADR 0051).
    bracket: int | None
    # The extra-turn cards the deck holds, counting those added so far; two lift a deck to bracket 4.
    extra_turns: int = 0
    # The fast-mana game changers the deck holds, counting those added so far; bracket 4 allows three.
    fast_mana: int = 0
    # Upcoming cards the card data lacks, by casefolded name, for an add of one (`_add_unlisted`).
    snapshots: Mapping[str, SetCard] = field(default_factory=dict[str, SetCard])
    problems: list[str] = field(default_factory=list[str])
    warnings: list[str] = field(default_factory=list[str])
    skipped: list[str] = field(default_factory=list[str])
    changes: list[Change] = field(default_factory=list[Change])
    # A card can be named by its full name or its front face, so the plan's own check on names
    # misses repeats; these catch them by card and by deck entry.
    added: set[str] = field(default_factory=set[str])
    removed_entries: set[int] = field(default_factory=set[int])

    def remove(self, wanted: RemoveCard) -> None:
        if wanted.category is not None:
            self._remove_outside(wanted, wanted.category)
            return
        # Only cards counted in the deck; a Maybeboard copy stays.
        entries = [e for e in _entries_named(self.deck, wanted.name) if e.in_deck]
        if any(COMMANDER_CATEGORY in e.categories for e in entries):
            self.problems.append(f"remove {wanted.name}: it is a commander and stays in the deck")
            return
        if any(e.entry_id in self.removed_entries for e in entries):
            self.problems.append(f"remove {wanted.name}: the plan already removes this card")
            return
        self.removed_entries.update(e.entry_id for e in entries)
        held = sum(e.quantity for e in entries)
        if held <= wanted.keep:
            what = "not in the deck" if not entries else f"already {held}"
            self.skipped.append(f"remove {wanted.name}: {what}")
            return
        self.changes.extend(_cut_to(entries, held - wanted.keep))

    def _remove_outside(self, wanted: RemoveCard, category: str) -> None:
        """Cut the copies filed under a category outside the deck; the deck's own copies stay."""
        entries = [
            e
            for e in _entries_named(self.deck, wanted.name)
            if not e.in_deck and e.primary_category.casefold() == category.casefold()
        ]
        if any(e.entry_id in self.removed_entries for e in entries):
            self.problems.append(f"remove {wanted.name}: the plan already removes it from {category}")
            return
        self.removed_entries.update(e.entry_id for e in entries)
        held = sum(e.quantity for e in entries)
        if held <= wanted.keep:
            what = f"not on {category}" if not entries else f"already {held} on {category}"
            self.skipped.append(f"remove {wanted.name}: {what}")
            return
        self.changes.extend(_cut_to(entries, held - wanted.keep))

    def add(self, wanted: AddCard, identity: str | None, changers: int) -> int:
        """Resolve one add; returns the game changers the deck holds after it."""
        info = self.db.card_named(wanted.name)
        # A card data built during a preview season holds the upcoming card, but as not legal and unpriced.
        if info is None or (not info.commander_legal and wanted.name.casefold() in self.snapshots):
            return self._add_unlisted(wanted, identity, changers)
        if self._retired(wanted, info.name):
            return changers
        held = [e for e in _entries_named(self.deck, info.name) if e.in_deck]
        problem = self._add_problem(
            info.oracle_id, info.color_identity, identity, held, legal=info.commander_legal
        )
        if problem is not None:
            self.problems.append(f"add {info.name}: {problem}")
            return changers
        limit = self._copy_limit(info) if wanted.quantity > 1 else None
        if limit == 1:
            self.warnings.append(
                f"{info.name}: {wanted.quantity} copies; Commander allows one unless the card says so"
            )
        elif limit is not None and wanted.quantity > limit:
            self.warnings.append(f"{info.name}: {wanted.quantity} copies; the card allows {limit}")
        if held:
            self._hold(info.name, wanted, held)
            return changers
        raises = card_raise(
            info, self.bracket, changers, extra_turns=self.extra_turns, fast_mana=self.fast_mana
        )
        pick = self._printing(info, wanted)
        if pick is None:
            return changers
        printing = pick.printing
        category = wanted.category or default_category(info)
        self.changes.append(
            Change(
                kind=ChangeKind.ADD,
                name=info.name,
                before=0,
                after=wanted.quantity,
                category=category,
                in_deck=counts_in_deck(category, self.categories),
                set_code=printing.set_code,
                collector_number=printing.collector_number,
                scryfall_id=printing.scryfall_id,
                price_cents=pick.cents,
                finish=pick.finish,
                raises=raises,
            )
        )
        if Role.EXTRA_TURN in info.roles:
            self.extra_turns += 1
        if is_fast_mana(info.name):
            self.fast_mana += 1
        return changers + 1 if info.game_changer else changers

    def _add_unlisted(self, wanted: AddCard, identity: str | None, changers: int) -> int:
        """Resolve an add of a card the card data lacks, or holds only as not yet legal: from the snapshot the
        board kept of an upcoming card (ADR 0055) when there is one. Its copy limit, price and bracket raise
        are unknown, so none is checked and the review says so."""
        card = self.snapshots.get(wanted.name.casefold())
        if card is None:
            self.problems.append(f"add {wanted.name}: no such card in the card data (check the spelling)")
            return changers
        if self._retired(wanted, card.name):
            return changers
        held = [e for e in _entries_named(self.deck, card.name) if e.in_deck]
        problem = self._add_problem(card.oracle_id, card.color_identity, identity, held)
        if problem is not None:
            self.problems.append(f"add {card.name}: {problem}")
            return changers
        if held:
            self._hold(card.name, wanted, held)
            return changers
        category = wanted.category or type_category(card.type_line)
        self.changes.append(
            Change(
                kind=ChangeKind.ADD,
                name=card.name,
                before=0,
                after=wanted.quantity,
                category=category,
                in_deck=counts_in_deck(category, self.categories),
                set_code=card.set_code,
                collector_number=card.collector_number,
                scryfall_id=card.scryfall_id,
            )
        )
        self.warnings.append(f"{card.name}: not in the card data yet; no price or bracket check")
        return changers

    def _retired(self, wanted: AddCard, name: str) -> bool:
        if wanted.category is None or wanted.category.casefold() not in _RETIRED_CATEGORIES:
            return False
        self.problems.append(
            f"add {name}: the Maybeboard and Sideboard are retired; name a category in the deck"
        )
        return True

    def _hold(self, name: str, wanted: AddCard, held: Sequence[DeckCard]) -> None:
        """An add of a card the deck already holds: nothing to do, or the copies it lacks."""
        entry = held[0]
        have = sum(e.quantity for e in held)
        if have >= wanted.quantity:
            self.skipped.append(f"add {name}: already {have} in the deck")
        else:
            self.changes.append(_change(ChangeKind.MORE, entry, entry.quantity + wanted.quantity - have))

    def _copy_limit(self, info: CardInfo) -> int | None:
        text = self.db.card_text(info.oracle_id)
        return copy_limit(info, text.text if text else "")

    def _add_problem(
        self,
        oracle_id: str,
        card_identity: str,
        identity: str | None,
        held: Sequence[DeckCard],
        *,
        legal: bool = True,
    ) -> str | None:
        if oracle_id in self.added:
            return "the plan already adds this card"
        self.added.add(oracle_id)
        if not legal:
            return "not legal in Commander"
        if identity is not None and not set(card_identity) <= set(identity):
            return f"its colours ({card_identity}) are outside the deck's ({identity or 'colourless'})"
        if any(e.entry_id in self.removed_entries for e in held):
            return "the plan also removes this card"
        return None

    def _printing(self, info: CardInfo, wanted: AddCard) -> _Pick | None:
        printings = self.db.printings_of(info.oracle_id)
        if wanted.set_code is not None:
            printings = [p for p in printings if p.set_code == wanted.set_code]
            if not printings:
                self.problems.append(f"add {info.name}: no printing in set {wanted.set_code!r}")
                return None
        elif any(p.regular for p in printings):
            # A gold-bordered or oversized copy is often the cheapest; it takes naming its set.
            printings = [p for p in printings if p.regular]
        offers = [
            _Pick(p, finish, cents)
            for p in printings
            for finish, cents in ((NONFOIL_FINISH, p.eur_cents), (FOIL_FINISH, p.eur_foil_cents))
            if cents is not None
        ]
        if offers:
            # The cheapest printing and finish; a foil only when it undercuts every nonfoil (ADR 0004).
            return min(offers, key=_Pick.order)
        if wanted.set_code is not None:
            return _Pick(printings[0], NONFOIL_FINISH, None)
        self.problems.append(f'add {info.name}: no printing has a EUR price; pick one with set = "..."')
        return None


def resolve_plan(
    live: Deck,
    plan: Plan,
    db: CardDb,
    *,
    categories: Mapping[str, bool] | None = None,
    estimated: int | None = None,
    upcoming: Iterable[SetCard] = (),
) -> Resolution:
    """Check every change in the plan against the deck; problems block saving, warnings do not.

    categories holds the deck's own setting of which categories count in the deck. estimated is the lowest
    bracket of the deck's estimate: with no bracket set on the deck, an add's bracket raise goes by it.
    upcoming are cards the card data may lack, a board's snapshots of previews (ADR 0055): an add of one the
    card data does not know is resolved from its snapshot.
    """
    bracket = live.bracket if live.bracket is not None else estimated
    main = db.resolve(live.main_cards)
    resolver = _Resolver(
        live,
        db,
        categories or {},
        bracket,
        extra_turns=tagged_count(main, Role.EXTRA_TURN),
        fast_mana=fast_mana_count(main),
        snapshots={key: card for card in upcoming for key in name_keys(card.name)},
    )
    identity = deck_identity(main)
    if identity is None:
        resolver.warnings.append("the deck has no known commander, so colours are not checked")
    for wanted in plan.remove:
        resolver.remove(wanted)
    changers = len(game_changers(main))
    for wanted in plan.add:
        changers = resolver.add(wanted, identity, changers)
    resolution = Resolution(
        live,
        tuple(resolver.changes),
        tuple(resolver.problems),
        tuple(resolver.warnings),
        tuple(resolver.skipped),
    )
    if resolution.changes and not resolution.problems and resolution.main_after != COMMANDER_DECK_SIZE:
        size = f"the deck will have {resolution.main_after} cards, not {COMMANDER_DECK_SIZE}"
        resolution = replace(resolution, warnings=(*resolution.warnings, size))
    return resolution


def counts_in_deck(category: str, categories: Mapping[str, bool]) -> bool:
    """Whether a card filed under category counts in the deck: by the deck's setting, and in a category the
    save creates, yes."""
    return categories.get(category, True)


def default_category(info: CardInfo) -> str:
    return type_category(info.type_line)


def type_category(type_line: str) -> str:
    """The category a card of this type line is filed under: its front face's first card type."""
    front = front_type(type_line)
    return next((t for t in _TYPE_CATEGORIES if t in front.split("—")[0].split()), "Uncategorized")


class SaveError(Exception):
    """Saving stopped; the message says whether anything reached Archidekt."""


class SaveReadBackError(SaveError, ReadBackError):
    """The changes reached Archidekt, but reading the deck back failed."""


@dataclass(slots=True, frozen=True)
class SaveResult:
    deck: Deck
    snapshot: str
    mismatches: tuple[str, ...]
    warnings: tuple[str, ...] = ()


def save(
    editor: ArchidektEditor,
    live: LiveDeck,
    resolution: Resolution,
    *,
    now: Callable[[], datetime],
    on_progress: Callable[[str], None] = lambda _: None,
    before_send: Callable[[], None] = lambda: None,
) -> SaveResult:
    """Look up new cards, snapshot the deck on Archidekt, send every change at once, then read it back.

    before_send runs once everything is checked and just ahead of the send; what it raises stops the save
    with nothing changed on the deck."""
    if resolution.problems:
        raise ValueError("a resolution with problems cannot be saved")
    if not resolution.changes:
        raise ValueError("nothing to save")
    deck = live.deck
    card_ids: dict[str, int] = {}
    for change in resolution.changes:
        if change.kind is ChangeKind.ADD:
            on_progress(f"looking up {change.name} ({change.set_code.upper()}) on Archidekt")
            card_id = editor.find_card(change.name, change.set_code, change.scryfall_id)
            if card_id is None:
                raise SaveError(
                    f"Archidekt has no {change.name} from {change.set_code.upper()}"
                    f" {change.collector_number} (yet, for a card just out); a plan can name another"
                    ' printing with set = "...". Nothing was changed'
                )
            card_ids[change.scryfall_id] = card_id
    colours, warnings = _account_colours(editor, on_progress)
    dont_have = label_value(DONT_HAVE_LABEL, colours)
    edits = card_edits(resolution.changes, live.entries, card_ids, dont_have)
    # Seconds keep two saves in one minute apart; Archidekt accepts snapshots with equal names.
    snapshot = f"before cmdr apply {now().strftime('%Y-%m-%d %H:%M:%S')} UTC"
    on_progress(f"saving snapshot '{snapshot}' on Archidekt")
    editor.create_snapshot(deck.id, snapshot, "Restore point saved by cmdr before applying a plan.")
    before_send()
    on_progress(f"sending {len(edits)} change(s) to deck {deck.id}")
    try:
        editor.modify_cards(deck.id, edits)
    except (NetworkError, ArchidektError, AuthError) as error:
        log.info("saving deck %d failed after the snapshot: %s", deck.id, error)
        raise SaveError(
            f"{error}. The snapshot '{snapshot}' is on Archidekt; check the deck there before trying again"
        ) from error
    on_progress("reading the deck back")
    try:
        after = editor.get_deck(deck.id).deck
    except (NetworkError, ArchidektError) as error:
        raise SaveReadBackError(
            f"Archidekt accepted the changes, but reading the deck back failed ({error}); "
            "the local copy may be behind"
        ) from error
    return SaveResult(after, snapshot, tuple(verify(resolution.changes, deck, after)), warnings)


def _account_colours(
    editor: ArchidektEditor, on_progress: Callable[[str], None]
) -> tuple[dict[str, str], tuple[str, ...]]:
    """The account's label colours, which Don't Have goes on in (ADR 0012), with a warning when they could
    not be read. A failed read is tried once more after a wait, then falls back to Archidekt's default
    colours; a refused login still stops the save, as its writes would be refused."""
    try:
        return dict(editor.account_labels()), ()
    except (NetworkError, ArchidektError) as error:
        log.info(
            "could not read the account's card labels, trying again in %.0fs: %s", LABEL_RETRY_SECONDS, error
        )
    time.sleep(LABEL_RETRY_SECONDS)
    try:
        return dict(editor.account_labels()), ()
    except (NetworkError, ArchidektError) as error:
        log.warning("could not read the account's card labels: %s", error)
        warning = f"could not read your card labels ({error}); labelling in Archidekt's default colours"
        on_progress(warning)
        return {}, (warning,)


def card_edits(
    changes: Sequence[Change],
    entries: Mapping[int, EntryState],
    card_ids: Mapping[str, int],
    dont_have: str = label_value(DONT_HAVE_LABEL),
) -> list[CardEdit]:
    """The modifyCards edits for the changes; a card coming into the deck is labelled dont_have, still to buy
    (ADR 0010)."""
    edits: list[CardEdit] = []
    for change in changes:
        if change.kind is ChangeKind.ADD:
            card_id = card_ids[change.scryfall_id]
            edits.append(
                CardEdit(
                    EditKind.ADD,
                    card_id,
                    change.after,
                    new_entry_state(change.category, dont_have, change.finish),
                )
            )
            continue
        if change.entry_id is None or change.card_id is None:
            raise ArchidektError(f"{change.name}: the deck entry is unknown")
        state = entries.get(change.entry_id)
        if state is None:
            raise ArchidektError(f"{change.name}: entry {change.entry_id} is no longer in the deck")
        if change.kind is ChangeKind.REMOVE:
            edits.append(CardEdit(EditKind.REMOVE, change.card_id, change.before, state, change.entry_id))
            continue
        edits.append(CardEdit(EditKind.MODIFY, change.card_id, change.after, state, change.entry_id))
    return edits


def verify(changes: Sequence[Change], before: Deck, after: Deck) -> list[str]:
    """Every change that the deck read back from Archidekt does not show."""
    # An add shows as a new entry; a copy already elsewhere, such as on the Maybeboard, must not count.
    old_entries = {c.entry_id for c in before.cards}
    mismatches: list[str] = []
    for change in changes:
        if change.kind is ChangeKind.ADD:
            found = sum(
                c.quantity
                for c in after.cards
                if c.scryfall_id == change.scryfall_id and c.entry_id not in old_entries
            )
            if found < change.after:
                mismatches.append(f"{change.name}: expected {change.after} added, Archidekt shows {found}")
            continue
        entry = next((c for c in after.cards if c.entry_id == change.entry_id), None)
        found = entry.quantity if entry else 0
        if found != change.after:
            mismatches.append(f"{change_label(change)}: expected {change.after}, Archidekt shows {found}")
    return mismatches


def change_label(change: Change) -> str:
    """How a mismatch names the change: the card, and for copies outside the deck, their category too, so
    the deck's own copies and the Maybeboard's are told apart."""
    return change.name if change.in_deck else f"{change.name} on {change.category}"


class NotYourDeckError(Exception):
    """The deck belongs to another Archidekt user; cmdr edits only the user's own decks."""


@dataclass(slots=True, frozen=True)
class ApplyOutcome:
    resolution: Resolution
    # None for a preview, or when the plan has problems or nothing to change.
    result: SaveResult | None


def fetch_own_deck(editor: ArchidektEditor, deck_id: int, *, user: str) -> LiveDeck:
    """The deck as it is on Archidekt now; refuses another user's deck."""
    live = editor.get_deck(deck_id)
    if live.deck.owner.casefold() != user.casefold():
        raise NotYourDeckError(
            f"deck {deck_id} belongs to {live.deck.owner}, not {user}; cmdr edits only yours"
        )
    return live


def apply_to_live(
    editor: ArchidektEditor,
    live: LiveDeck,
    plan: Plan,
    db: CardDb,
    *,
    save_changes: bool,
    now: Callable[[], datetime],
    on_progress: Callable[[str], None] = lambda _: None,
    estimated: int | None = None,
    before_send: Callable[[], None] = lambda: None,
    upcoming: Iterable[SetCard] = (),
) -> ApplyOutcome:
    """Check a plan against a deck fetched from Archidekt; save it when asked and nothing is wrong.
    estimated and upcoming are as for `resolve_plan`, before_send as for `save`."""
    resolution = resolve_plan(
        live.deck, plan, db, categories=live.categories, estimated=estimated, upcoming=upcoming
    )
    if not (save_changes and resolution.changes and not resolution.problems):
        return ApplyOutcome(resolution, None)
    saved = save(editor, live, resolution, now=now, on_progress=on_progress, before_send=before_send)
    return ApplyOutcome(resolution, saved)


def apply_plan(
    editor: ArchidektEditor,
    deck_id: int,
    plan: Plan,
    db: CardDb,
    *,
    user: str,
    save_changes: bool,
    now: Callable[[], datetime],
    on_progress: Callable[[str], None] = lambda _: None,
    estimated: int | None = None,
) -> ApplyOutcome:
    """Check a plan against the deck as it is on Archidekt now; save it when asked and nothing is wrong.
    estimated is as for `resolve_plan`."""
    live = fetch_own_deck(editor, deck_id, user=user)
    return apply_to_live(
        editor,
        live,
        plan,
        db,
        save_changes=save_changes,
        now=now,
        on_progress=on_progress,
        estimated=estimated,
    )


def _entries_named(deck: Deck, name: str) -> list[DeckCard]:
    key = name.casefold()
    return [c for c in deck.cards if c.name.casefold() == key or c.name.casefold().split(" // ")[0] == key]


def _cut_to(entries: Sequence[DeckCard], cut: int) -> list[Change]:
    """Take cut copies out of the entries, the last entry first; an emptied entry is removed whole."""
    changes: list[Change] = []
    for entry in reversed(entries):
        take = min(entry.quantity, cut)
        if take == 0:
            break
        cut -= take
        left = entry.quantity - take
        changes.append(_change(ChangeKind.REMOVE if left == 0 else ChangeKind.FEWER, entry, left))
    changes.reverse()
    return changes


def _change(kind: ChangeKind, entry: DeckCard, after: int) -> Change:
    return Change(
        kind=kind,
        name=entry.name,
        before=entry.quantity,
        after=after,
        category=entry.primary_category,
        in_deck=entry.in_deck,
        set_code=entry.set_code,
        collector_number=entry.collector_number,
        scryfall_id=entry.scryfall_id,
        card_id=entry.archidekt_card_id,
        entry_id=entry.entry_id,
    )
