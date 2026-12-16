"""Why a deck's bracket estimate disagrees with the bracket it is set to (ADR 0021).

The causes follow Commander Spellbook's own `estimate_bracket` (backend/spellbook/models/variant.py, MIT),
so each one names the cards or the combo that lifted Spellbook's tag. When Spellbook's tag and these rules
disagree, Spellbook changed its rules, and the check says the causes may be incomplete. Each cause also has
the lowest official bracket that allows it, which can be above its tag's (ADR 0072).
"""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum

from commander.spellbook import BracketEstimate, BracketTag, CardFlag, Combo, ComboFlag, FlaggedCard, TwoCard

log = logging.getLogger(__name__)

MAX_GAME_CHANGERS = 3
MIN_EXTRA_TURN_CARDS = 2
# The official brackets 4 (High-Power) and 5 (Unlimited, no restrictions).
HIGH_POWER = 4
UNLIMITED = 5
# The official bracket 4 limits (Commander Brackets update of 2026-12-14), which Spellbook's tags predate:
# up to six game changers, at most three of them fast mana; bracket 3 allows no fast mana.
MAX_HIGH_POWER_GAME_CHANGERS = 6
MAX_HIGH_POWER_FAST_MANA = 3
# The official "Permanent Fast Mana" game changers, by name, casefolded.
FAST_MANA_GAME_CHANGERS = frozenset(
    name.casefold()
    for name in (
        "Ancient Tomb",
        "Chrome Mox",
        "Gaea's Cradle",
        "Gemstone Caverns",
        "Grim Monolith",
        "Lion's Eye Diamond",
        "Mana Vault",
        "Mishra's Workshop",
        "Mox Amber",
        "Mox Diamond",
        "Mox Opal",
        "Serra's Sanctum",
    )
)


def is_fast_mana(name: str) -> bool:
    """Whether the card is one of the official fast-mana game changers."""
    return name.casefold() in FAST_MANA_GAME_CHANGERS


# Spellbook's combo speed: 4 and up needs at most 4 mana, 3 at most 6, 2 at most 8.
FAST = 4
MEDIUM = 3
SLOW = 2


class Reason(Enum):
    BANNED = "not legal in Commander"
    MANY_GAME_CHANGERS = f"more than {MAX_HIGH_POWER_GAME_CHANGERS} game changers"
    GAME_CHANGERS = f"more than {MAX_GAME_CHANGERS} game changers"
    GAME_CHANGER = "a game changer"
    MUCH_FAST_MANA = f"more than {MAX_HIGH_POWER_FAST_MANA} fast-mana game changers"
    FAST_MANA = "a fast-mana game changer"
    EXTRA_TURN_CARDS = f"{MIN_EXTRA_TURN_CARDS} or more extra-turn cards"
    EXTRA_TURN_CARD = "an extra-turn card"
    MASS_LAND_DENIAL = "mass land denial"
    EXTRA_TURN_COMBO = "a combo that takes extra turns"
    LAND_DENIAL_COMBO = "a combo that denies lands"
    CONTROL_ALL_COMBO = "a combo that takes control of every opponent"
    FAST_TWO_CARD = "a fast two-card combo that wins"
    FAST_NEARLY_TWO_CARD = "a fast combo of about two cards"
    LOCK_COMBO = "a combo that locks the game"
    SKIP_TURNS_COMBO = "a combo that makes players skip turns"
    CONTROL_SOME_COMBO = "a combo that takes control of an opponent"
    TWO_CARD = "a two-card combo that wins"
    NEARLY_TWO_CARD = "a combo of about two cards"
    SLOW_TWO_CARD = "a slow two-card combo that wins"
    WINNING_NEARLY_TWO_CARD = "a combo of about two cards that wins"


@dataclass(slots=True, frozen=True)
class Cause:
    """Something in the deck that lifts Spellbook's tag to at least tag, and the deck to at least bracket."""

    tag: BracketTag
    reason: Reason
    cards: tuple[str, ...]
    combo: Combo | None = None

    @property
    def bracket(self) -> int | None:
        """The lowest official bracket that allows the cause; None for a card not legal in Commander."""
        lowest = _OFFICIAL_BRACKETS.get(self.reason, self.tag.minimum)
        if lowest is not None and self.combo is not None and _two_card_win(self.combo):
            return max(lowest, HIGH_POWER)
        return lowest


# Where the official rules of 2026-12-14 differ from Spellbook's tag: bracket 4 bars mass land denial,
# bracket 3 any fast mana, bracket 1 allows one extra-turn card. Bracket 3 also bars every two-card combo
# that wins, whichever rule names it (Cause.bracket). The other causes keep the lowest bracket of their tag.
_OFFICIAL_BRACKETS: dict[Reason, int] = {
    Reason.MANY_GAME_CHANGERS: UNLIMITED,
    Reason.MUCH_FAST_MANA: UNLIMITED,
    Reason.MASS_LAND_DENIAL: UNLIMITED,
    Reason.LAND_DENIAL_COMBO: UNLIMITED,
    Reason.FAST_MANA: HIGH_POWER,
    Reason.EXTRA_TURN_CARD: 1,
}


def estimate_brackets(estimate: BracketEstimate) -> str:
    """The official brackets the estimate allows, as Spellbook writes its tags ("4+", "3-4")."""
    lowest = lowest_bracket(estimate)
    return estimate.tag.brackets if lowest is None else _brackets(estimate.tag, lowest)


def lowest_bracket(estimate: BracketEstimate) -> int | None:
    """The lowest official bracket the estimate allows; None for a Banned one. Below its tag's only when the
    causes explain the tag."""
    return _floor(estimate.tag, estimate_causes(estimate))


def _arguably_two(combo: Combo) -> bool:
    return combo.two_card in {TwoCard.YES, TwoCard.ARGUABLY}


def _wins(combo: Combo) -> bool:
    return ComboFlag.RELEVANT in combo.flags


def _maybe_wins(combo: Combo) -> bool:
    return ComboFlag.BORDERLINE_RELEVANT in combo.flags


# The user's reading (2026-12-17): a combo of the commander and one card counts as two cards; one that only
# sometimes wins does not. Spellbook's slow-combo cutoff still applies.
def _two_card_win(combo: Combo) -> bool:
    return combo.speed >= SLOW and _wins(combo) and _arguably_two(combo)


# Highest tag first, so a combo is reported once, under the first rule it meets.
_COMBO_RULES: tuple[tuple[BracketTag, Reason, Callable[[Combo], bool]], ...] = (
    (BracketTag.RUTHLESS, Reason.EXTRA_TURN_COMBO, lambda c: ComboFlag.EXTRA_TURN in c.flags),
    (BracketTag.RUTHLESS, Reason.LAND_DENIAL_COMBO, lambda c: ComboFlag.MASS_LAND_DENIAL in c.flags),
    (BracketTag.RUTHLESS, Reason.CONTROL_ALL_COMBO, lambda c: ComboFlag.CONTROL_ALL_OPPONENTS in c.flags),
    (
        BracketTag.RUTHLESS,
        Reason.FAST_TWO_CARD,
        lambda c: c.speed >= FAST and _wins(c) and c.two_card is TwoCard.YES,
    ),
    (
        BracketTag.SPICY,
        Reason.FAST_NEARLY_TWO_CARD,
        lambda c: (
            c.speed >= FAST
            and ((_wins(c) and _arguably_two(c)) or (_maybe_wins(c) and c.two_card is TwoCard.YES))
        ),
    ),
    (BracketTag.SPICY, Reason.LOCK_COMBO, lambda c: ComboFlag.LOCK in c.flags),
    (BracketTag.SPICY, Reason.SKIP_TURNS_COMBO, lambda c: ComboFlag.SKIP_TURNS in c.flags),
    (BracketTag.SPICY, Reason.CONTROL_SOME_COMBO, lambda c: ComboFlag.CONTROL_SOME_OPPONENTS in c.flags),
    (
        BracketTag.POWERFUL,
        Reason.TWO_CARD,
        lambda c: c.speed >= MEDIUM and _wins(c) and c.two_card is TwoCard.YES,
    ),
    (
        BracketTag.ODDBALL,
        Reason.NEARLY_TWO_CARD,
        lambda c: c.speed >= MEDIUM and _maybe_wins(c) and _arguably_two(c),
    ),
    (
        BracketTag.CORE,
        Reason.SLOW_TWO_CARD,
        lambda c: c.speed >= SLOW and _wins(c) and c.two_card is TwoCard.YES,
    ),
    # Below Spellbook's rules: its tag ignores these, the official rules don't (Cause.bracket).
    (BracketTag.EXHIBITION, Reason.WINNING_NEARLY_TWO_CARD, _two_card_win),
)

# Banned first, then Spellbook's order from Ruthless down.
_SEVERITY = {tag: -1 if tag is BracketTag.BANNED else index for index, tag in enumerate(BracketTag)}


def estimate_causes(estimate: BracketEstimate) -> tuple[Cause, ...]:
    """Everything that lifts the deck above Exhibition: banned cards first, then the highest bracket, then
    the highest tag."""
    causes = [*_card_causes(estimate.cards)]
    for combo in estimate.combos:
        for tag, reason, applies in _COMBO_RULES:
            if applies(combo):
                causes.append(Cause(tag, reason, combo.cards, combo))
                break
    return tuple(sorted(causes, key=_rank))


def _rank(cause: Cause) -> tuple[bool, int, int]:
    bracket = cause.bracket
    return (bracket is not None, -(bracket or 0), _SEVERITY[cause.tag])


def _expected(causes: Sequence[Cause]) -> BracketTag:
    return min((c.tag for c in causes), key=_SEVERITY.__getitem__, default=BracketTag.EXHIBITION)


def _floor(tag: BracketTag, causes: Sequence[Cause]) -> int | None:
    if tag.minimum is None:
        return None
    # Below the tag only when these rules explain it; otherwise something unseen lifted it.
    base = 1 if _expected(causes) is tag else tag.minimum
    return max((base, *(c.bracket or 0 for c in causes)))


def _card_causes(cards: Sequence[FlaggedCard]) -> list[Cause]:
    def named(flag: CardFlag) -> tuple[str, ...]:
        return tuple(card.name for card in cards if flag in card.flags)

    def count(flag: CardFlag) -> int:
        return sum(card.quantity for card in cards if flag in card.flags)

    causes: list[Cause] = []
    if banned := named(CardFlag.BANNED):
        causes.append(Cause(BracketTag.BANNED, Reason.BANNED, banned))
    causes.extend(_game_changer_causes([card for card in cards if CardFlag.GAME_CHANGER in card.flags]))
    if extra_turns := named(CardFlag.EXTRA_TURN):
        if count(CardFlag.EXTRA_TURN) >= MIN_EXTRA_TURN_CARDS:
            causes.append(Cause(BracketTag.RUTHLESS, Reason.EXTRA_TURN_CARDS, extra_turns))
        else:
            causes.append(Cause(BracketTag.CORE, Reason.EXTRA_TURN_CARD, extra_turns))
    if land_denial := named(CardFlag.MASS_LAND_DENIAL):
        causes.append(Cause(BracketTag.RUTHLESS, Reason.MASS_LAND_DENIAL, land_denial))
    return causes


def _game_changer_causes(changers: Sequence[FlaggedCard]) -> list[Cause]:
    if not changers:
        return []
    count = sum(card.quantity for card in changers)
    tag = BracketTag.RUTHLESS if count > MAX_GAME_CHANGERS else BracketTag.POWERFUL
    if count > MAX_HIGH_POWER_GAME_CHANGERS:
        reason = Reason.MANY_GAME_CHANGERS
    elif count > MAX_GAME_CHANGERS:
        reason = Reason.GAME_CHANGERS
    else:
        reason = Reason.GAME_CHANGER
    causes = [Cause(tag, reason, tuple(card.name for card in changers))]
    # Spellbook tags fast mana as any other game changer; the official rules limit it on its own.
    if fast := [card for card in changers if is_fast_mana(card.name)]:
        many = sum(card.quantity for card in fast) > MAX_HIGH_POWER_FAST_MANA
        reason = Reason.MUCH_FAST_MANA if many else Reason.FAST_MANA
        causes.append(Cause(tag, reason, tuple(card.name for card in fast)))
    return causes


@dataclass(slots=True, frozen=True)
class BracketCheck:
    # One sentence per disagreement between the set bracket, the profile's ceiling and the estimate.
    notes: tuple[str, ...]
    # What lifts the deck above the lower of the set bracket and the ceiling, highest bracket first.
    causes: tuple[Cause, ...]

    @property
    def cause_cards(self) -> frozenset[str]:
        return frozenset(name for cause in self.causes for name in cause.cards)


def check_bracket(
    set_bracket: int | None, ceiling: int | None, estimate: BracketEstimate | None
) -> BracketCheck:
    """Compare the bracket set on Archidekt, the profile's bracket ceiling and Spellbook's estimate."""
    notes: list[str] = []
    if ceiling is not None and set_bracket is not None and ceiling != set_bracket:
        side = "above" if ceiling > set_bracket else "below"
        notes.append(
            f"the profile's bracket ceiling ({ceiling}) is {side} the Archidekt bracket ({set_bracket})"
        )
    if estimate is None:
        return BracketCheck(tuple(notes), ())
    tag = estimate.tag
    causes = estimate_causes(estimate)
    expected = _expected(causes)
    limits = [b for b in (set_bracket, ceiling) if b is not None]
    floor = _floor(tag, causes)
    if floor is None:
        notes.append("Commander Spellbook finds cards that are not legal in Commander")
    else:
        brackets = _brackets(tag, floor)
        if set_bracket is not None and floor > set_bracket:
            notes.append(f"the estimate ({brackets}) is above the Archidekt bracket ({set_bracket})")
        if ceiling is not None and floor > ceiling:
            notes.append(f"the estimate ({brackets}) is above the profile's bracket ceiling ({ceiling})")
        fits = tag.maximum is not None and floor <= tag.maximum
        if fits and set_bracket is not None and tag.maximum is not None and set_bracket > tag.maximum:
            notes.append(f"the deck is set to bracket {set_bracket}, but its cards alone fit {brackets}")
    if expected is not tag:
        log.warning("Spellbook's tag %s differs from its rules' %s", tag.label, expected.label)
        notes.append(
            f"Spellbook's tag ({tag.label}) differs from its rules ({expected.label}); "
            "causes may be incomplete"
        )
    target = min(limits) if limits else None
    above = tuple(c for c in causes if target is not None and _lifts_above(c.bracket, target))
    return BracketCheck(tuple(notes), above)


def cause_brackets(cause: Cause) -> str:
    """The official brackets that allow the cause, as Spellbook writes its tags ("4+", "3-4")."""
    return cause.tag.brackets if cause.bracket is None else _brackets(cause.tag, cause.bracket)


def _brackets(tag: BracketTag, lowest: int) -> str:
    """The tag's brackets, or from lowest up when the official rules ask more than the tag."""
    if lowest == tag.minimum:
        return tag.brackets
    highest = UNLIMITED if tag.maximum is None or lowest > tag.maximum else tag.maximum
    if lowest == highest:
        return str(lowest)
    return f"{lowest}+" if highest == UNLIMITED else f"{lowest}-{highest}"


def check_json(check: BracketCheck) -> dict[str, object]:
    return {
        "notes": list(check.notes),
        "causes": [
            {
                "tag": cause.tag.label,
                "brackets": cause_brackets(cause),
                "reason": cause.reason.value,
                "cards": list(cause.cards),
                "comboUrl": cause.combo.url if cause.combo else None,
            }
            for cause in check.causes
        ],
    }


def _lifts_above(lowest: int | None, bracket: int) -> bool:
    return lowest is None or lowest > bracket
