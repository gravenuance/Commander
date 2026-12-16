"""Why a deck's bracket estimate disagrees with its set bracket, by Commander Spellbook's own rules and
the official brackets each cause needs."""

import copy

import pytest

from commander.bracketcheck import (
    Cause,
    Reason,
    check_bracket,
    estimate_brackets,
    estimate_causes,
    lowest_bracket,
)
from commander.spellbook import (
    BracketEstimate,
    BracketTag,
    CardFlag,
    Combo,
    ComboFlag,
    FlaggedCard,
    TwoCard,
    parse_estimate,
)
from conftest import load_fixture

WINS = frozenset({ComboFlag.RELEVANT, ComboFlag.BORDERLINE_RELEVANT})
MAYBE_WINS = frozenset({ComboFlag.BORDERLINE_RELEVANT})


def combo(
    combo_id: str, speed: int, two_card: TwoCard, flags: frozenset[ComboFlag] = WINS, cards: int = 2
) -> Combo:
    names = tuple(f"{combo_id} piece {i}" for i in range(1, cards + 1))
    return Combo(combo_id, BracketTag.EXHIBITION, names, ("Win the game",), two_card, speed, flags)


def card(name: str, *flags: CardFlag, quantity: int = 1) -> FlaggedCard:
    return FlaggedCard(name, quantity, frozenset(flags))


def estimate(
    tag: BracketTag, combos: tuple[Combo, ...] = (), cards: tuple[FlaggedCard, ...] = ()
) -> BracketEstimate:
    return BracketEstimate(tag, combos, cards)


def summary(causes: tuple[Cause, ...]) -> list[tuple[BracketTag, Reason, tuple[str, ...]]]:
    return [(c.tag, c.reason, c.cards) for c in causes]


def brackets(causes: tuple[Cause, ...]) -> list[tuple[Reason, int | None]]:
    return [(c.reason, c.bracket) for c in causes]


def test_the_fixture_deck_is_ruthless_for_a_fast_two_card_combo() -> None:
    parsed = parse_estimate(copy.deepcopy(load_fixture("spellbook_estimate.json")))
    causes = estimate_causes(parsed)
    # 1486-1651-7298: speed 5, relevant, definitely two cards. 4477-6556-7182: only arguably two cards.
    # 1486-3459-7223--67 is no two-card combo and lifts nothing. Ancient Tomb is fast mana, so bracket 4,
    # and so is the arguable two-card combo, which wins.
    assert [(c.tag, c.reason, c.combo.id if c.combo else None) for c in causes] == [
        (BracketTag.RUTHLESS, Reason.FAST_TWO_CARD, "1486-1651-7298"),
        (BracketTag.SPICY, Reason.FAST_NEARLY_TWO_CARD, "4477-6556-7182"),
        (BracketTag.POWERFUL, Reason.FAST_MANA, None),
        (BracketTag.POWERFUL, Reason.GAME_CHANGER, None),
    ]
    assert [c.bracket for c in causes] == [4, 4, 4, 3]
    assert causes[2].cards == causes[3].cards == ("Ancient Tomb",)


def test_game_changers_up_to_three_fit_bracket_three_up_to_six_bracket_four() -> None:
    three = (card("A", CardFlag.GAME_CHANGER), card("B", CardFlag.GAME_CHANGER, quantity=2))
    four = (*three, card("C", CardFlag.GAME_CHANGER))
    six = (*four, card("D", CardFlag.GAME_CHANGER), card("E", CardFlag.GAME_CHANGER))
    seven = (*six, card("F", CardFlag.GAME_CHANGER))
    assert summary(estimate_causes(estimate(BracketTag.POWERFUL, cards=three))) == [
        (BracketTag.POWERFUL, Reason.GAME_CHANGER, ("A", "B"))
    ]
    assert summary(estimate_causes(estimate(BracketTag.RUTHLESS, cards=four))) == [
        (BracketTag.RUTHLESS, Reason.GAME_CHANGERS, ("A", "B", "C"))
    ]
    assert brackets(estimate_causes(estimate(BracketTag.POWERFUL, cards=three))) == [(Reason.GAME_CHANGER, 3)]
    assert brackets(estimate_causes(estimate(BracketTag.RUTHLESS, cards=six))) == [(Reason.GAME_CHANGERS, 4)]
    assert summary(estimate_causes(estimate(BracketTag.RUTHLESS, cards=seven))) == [
        (BracketTag.RUTHLESS, Reason.MANY_GAME_CHANGERS, ("A", "B", "C", "D", "E", "F"))
    ]
    assert brackets(estimate_causes(estimate(BracketTag.RUTHLESS, cards=seven))) == [
        (Reason.MANY_GAME_CHANGERS, 5)
    ]


def test_fast_mana_game_changers_need_bracket_four_and_more_than_three_bracket_five() -> None:
    tomb = card("Ancient Tomb", CardFlag.GAME_CHANGER)
    tutor = card("Demonic Tutor", CardFlag.GAME_CHANGER)
    # Spellbook flags no game changer on a card off the list, so it is no cause, whatever its name.
    unflagged = card("Mox Amber", CardFlag.EXTRA_TURN)
    assert [c.reason for c in estimate_causes(estimate(BracketTag.CORE, cards=(unflagged,)))] == [
        Reason.EXTRA_TURN_CARD
    ]
    two = estimate(BracketTag.POWERFUL, cards=(tomb, tutor))
    assert summary(estimate_causes(two)) == [
        (BracketTag.POWERFUL, Reason.FAST_MANA, ("Ancient Tomb",)),
        (BracketTag.POWERFUL, Reason.GAME_CHANGER, ("Ancient Tomb", "Demonic Tutor")),
    ]
    assert brackets(estimate_causes(two)) == [(Reason.FAST_MANA, 4), (Reason.GAME_CHANGER, 3)]
    four = estimate(
        BracketTag.RUTHLESS,
        cards=(
            tomb,
            card("Mox Opal", CardFlag.GAME_CHANGER),
            card("mox diamond", CardFlag.GAME_CHANGER),
            card("Mana Vault", CardFlag.GAME_CHANGER),
        ),
    )
    assert brackets(estimate_causes(four)) == [(Reason.MUCH_FAST_MANA, 5), (Reason.GAME_CHANGERS, 4)]
    assert estimate_causes(four)[0].tag is BracketTag.RUTHLESS


def test_extra_turns_land_denial_and_banned_cards() -> None:
    one_turn = (card("Time Warp", CardFlag.EXTRA_TURN),)
    two_turns = (card("Time Warp", CardFlag.EXTRA_TURN, quantity=2),)
    assert summary(estimate_causes(estimate(BracketTag.CORE, cards=one_turn))) == [
        (BracketTag.CORE, Reason.EXTRA_TURN_CARD, ("Time Warp",))
    ]
    assert summary(estimate_causes(estimate(BracketTag.RUTHLESS, cards=two_turns))) == [
        (BracketTag.RUTHLESS, Reason.EXTRA_TURN_CARDS, ("Time Warp",))
    ]
    assert brackets(estimate_causes(estimate(BracketTag.RUTHLESS, cards=two_turns))) == [
        (Reason.EXTRA_TURN_CARDS, 4)
    ]
    assert brackets(estimate_causes(estimate(BracketTag.CORE, cards=one_turn))) == [
        (Reason.EXTRA_TURN_CARD, 1)
    ]
    assert check_bracket(1, None, estimate(BracketTag.CORE, cards=one_turn)).notes == ()
    cards = (card("Armageddon", CardFlag.MASS_LAND_DENIAL), card("Mana Crypt", CardFlag.BANNED))
    causes = estimate_causes(estimate(BracketTag.BANNED, cards=cards))
    assert summary(causes) == [
        (BracketTag.BANNED, Reason.BANNED, ("Mana Crypt",)),
        (BracketTag.RUTHLESS, Reason.MASS_LAND_DENIAL, ("Armageddon",)),
    ]
    # Bracket 4 bars mass land denial too since 2026-12-14.
    assert brackets(causes) == [(Reason.BANNED, None), (Reason.MASS_LAND_DENIAL, 5)]


@pytest.mark.parametrize(
    ("built", "expected"),
    [
        # Two-card combos that win, by speed: 4+ Ruthless, 3 Powerful, 2 Core, 1 nothing. Since
        # 2026-12-14 bracket 3 allows no two-card combo at all, so each needs bracket 4.
        (combo("x", 4, TwoCard.YES), (BracketTag.RUTHLESS, Reason.FAST_TWO_CARD, 4)),
        (combo("x", 3, TwoCard.YES), (BracketTag.POWERFUL, Reason.TWO_CARD, 4)),
        (combo("x", 2, TwoCard.YES), (BracketTag.CORE, Reason.SLOW_TWO_CARD, 4)),
        (combo("x", 1, TwoCard.YES), None),
        # Arguably two cards (the commander and one card) that win count as two cards, however fast,
        # down to Spellbook's slow-combo cutoff.
        (combo("x", 4, TwoCard.ARGUABLY), (BracketTag.SPICY, Reason.FAST_NEARLY_TWO_CARD, 4)),
        (combo("x", 3, TwoCard.ARGUABLY), (BracketTag.ODDBALL, Reason.NEARLY_TWO_CARD, 4)),
        (combo("x", 2, TwoCard.ARGUABLY), (BracketTag.EXHIBITION, Reason.WINNING_NEARLY_TWO_CARD, 4)),
        (combo("x", 1, TwoCard.ARGUABLY), None),
        # Two cards that only maybe win: Spellbook's own brackets.
        (combo("x", 4, TwoCard.YES, MAYBE_WINS), (BracketTag.SPICY, Reason.FAST_NEARLY_TWO_CARD, 3)),
        (combo("x", 3, TwoCard.ARGUABLY, MAYBE_WINS), (BracketTag.ODDBALL, Reason.NEARLY_TWO_CARD, 2)),
        (combo("x", 2, TwoCard.ARGUABLY, MAYBE_WINS), None),
        (combo("x", 5, TwoCard.NO), None),
        # What a combo does, however many cards and however slow.
        (
            combo("x", 1, TwoCard.NO, frozenset({ComboFlag.EXTRA_TURN})),
            (BracketTag.RUTHLESS, Reason.EXTRA_TURN_COMBO, 4),
        ),
        (
            combo("x", 1, TwoCard.NO, frozenset({ComboFlag.MASS_LAND_DENIAL})),
            (BracketTag.RUTHLESS, Reason.LAND_DENIAL_COMBO, 5),
        ),
        (
            combo("x", 1, TwoCard.NO, frozenset({ComboFlag.CONTROL_ALL_OPPONENTS})),
            (BracketTag.RUTHLESS, Reason.CONTROL_ALL_COMBO, 4),
        ),
        (
            combo("x", 1, TwoCard.NO, frozenset({ComboFlag.LOCK})),
            (BracketTag.SPICY, Reason.LOCK_COMBO, 3),
        ),
        (
            combo("x", 1, TwoCard.NO, frozenset({ComboFlag.SKIP_TURNS})),
            (BracketTag.SPICY, Reason.SKIP_TURNS_COMBO, 3),
        ),
        (
            combo("x", 1, TwoCard.NO, frozenset({ComboFlag.CONTROL_SOME_OPPONENTS})),
            (BracketTag.SPICY, Reason.CONTROL_SOME_COMBO, 3),
        ),
    ],
)
def test_each_combo_rule(built: Combo, expected: tuple[BracketTag, Reason, int] | None) -> None:
    causes = estimate_causes(estimate(BracketTag.EXHIBITION, (built,)))
    assert [(c.tag, c.reason, c.bracket) for c in causes] == ([expected] if expected else [])


def test_a_combo_meeting_several_rules_is_named_once_under_the_highest() -> None:
    locking = combo("x", 4, TwoCard.YES, WINS | {ComboFlag.LOCK})
    assert [(c.tag, c.reason) for c in estimate_causes(estimate(BracketTag.RUTHLESS, (locking,)))] == [
        (BracketTag.RUTHLESS, Reason.FAST_TWO_CARD)
    ]


def test_a_two_card_combo_named_under_another_rule_still_needs_bracket_four() -> None:
    # Spellbook names it a lock first, but bracket 3 bars it as a two-card combo that wins.
    locking = combo("x", 3, TwoCard.YES, WINS | {ComboFlag.LOCK})
    causes = estimate_causes(estimate(BracketTag.SPICY, (locking,)))
    assert [(c.tag, c.reason, c.bracket) for c in causes] == [(BracketTag.SPICY, Reason.LOCK_COMBO, 4)]
    # A lock that only maybe wins keeps the lock's own bracket.
    maybe = combo("y", 3, TwoCard.YES, MAYBE_WINS | {ComboFlag.LOCK})
    assert [c.bracket for c in estimate_causes(estimate(BracketTag.SPICY, (maybe,)))] == [3]


MIXED = estimate(
    BracketTag.RUTHLESS,
    (combo("fast", 4, TwoCard.YES), combo("medium", 3, TwoCard.YES)),
    (card("Ancient Tomb", CardFlag.GAME_CHANGER),),
)


def test_only_causes_above_the_set_bracket_are_named_highest_bracket_first() -> None:
    # Set to 3: the two-card combos and the fast mana need bracket 4; the game changer alone fits 3.
    check = check_bracket(3, None, MIXED)
    assert check.notes == ("the estimate (4+) is above the Archidekt bracket (3)",)
    assert summary(check.causes) == [
        (BracketTag.RUTHLESS, Reason.FAST_TWO_CARD, ("fast piece 1", "fast piece 2")),
        (BracketTag.POWERFUL, Reason.FAST_MANA, ("Ancient Tomb",)),
        (BracketTag.POWERFUL, Reason.TWO_CARD, ("medium piece 1", "medium piece 2")),
    ]
    assert check.cause_cards == {
        "fast piece 1",
        "fast piece 2",
        "Ancient Tomb",
        "medium piece 1",
        "medium piece 2",
    }
    # Set to 2, the game changer lifts it too.
    assert [c.reason for c in check_bracket(2, None, MIXED).causes] == [
        Reason.FAST_TWO_CARD,
        Reason.FAST_MANA,
        Reason.TWO_CARD,
        Reason.GAME_CHANGER,
    ]
    # Set to 4, nothing does.
    assert check_bracket(4, None, MIXED).causes == ()


def test_a_powerful_two_card_combo_lifts_a_bracket_three_deck() -> None:
    powerful = estimate(BracketTag.POWERFUL, (combo("medium", 3, TwoCard.YES),))
    check = check_bracket(3, None, powerful)
    assert check.notes == ("the estimate (4+) is above the Archidekt bracket (3)",)
    assert [c.reason for c in check.causes] == [Reason.TWO_CARD]


def test_mass_land_denial_lifts_a_bracket_four_deck() -> None:
    land_denial = estimate(BracketTag.RUTHLESS, cards=(card("Armageddon", CardFlag.MASS_LAND_DENIAL),))
    check = check_bracket(4, None, land_denial)
    assert check.notes == ("the estimate (5) is above the Archidekt bracket (4)",)
    assert summary(check.causes) == [(BracketTag.RUTHLESS, Reason.MASS_LAND_DENIAL, ("Armageddon",))]
    assert check_bracket(5, None, land_denial).notes == ()


def test_the_ceiling_is_checked_too_and_the_lower_limit_picks_the_causes() -> None:
    check = check_bracket(4, 2, MIXED)
    assert check.notes == (
        "the profile's bracket ceiling (2) is below the Archidekt bracket (4)",
        "the estimate (4+) is above the profile's bracket ceiling (2)",
    )
    assert len(check.causes) == 4


def test_a_deck_set_above_what_its_cards_fit_gets_a_note_and_no_causes() -> None:
    spicy = estimate(BracketTag.SPICY, (combo("x", 4, TwoCard.YES, MAYBE_WINS),))
    check = check_bracket(5, None, spicy)
    assert check.notes == ("the deck is set to bracket 5, but its cards alone fit 3-4",)
    assert check.causes == ()
    # The commander and one card that win need bracket 4, the top of Spicy.
    commander_combo = estimate(BracketTag.SPICY, (combo("x", 4, TwoCard.ARGUABLY),))
    assert check_bracket(5, None, commander_combo).notes == (
        "the deck is set to bracket 5, but its cards alone fit 4",
    )
    # Ruthless fits 4 and up, so a bracket 5 deck fits it.
    assert check_bracket(5, None, MIXED).notes == ()


def test_no_fit_note_when_the_rules_need_more_than_the_tags_highest_bracket() -> None:
    # Oddball fits 2-3 by Spellbook's tag, but its slow two-card combo needs bracket 4 now.
    oddball = estimate(
        BracketTag.ODDBALL,
        (combo("odd", 3, TwoCard.ARGUABLY, MAYBE_WINS), combo("slow", 2, TwoCard.YES)),
    )
    assert check_bracket(4, None, oddball).notes == ()


@pytest.mark.parametrize(
    ("built", "expected"),
    [
        (estimate(BracketTag.EXHIBITION), 1),
        (estimate(BracketTag.POWERFUL, cards=(card("Demonic Tutor", CardFlag.GAME_CHANGER),)), 3),
        (estimate(BracketTag.POWERFUL, (combo("medium", 3, TwoCard.YES),)), 4),
        (MIXED, 4),
        (estimate(BracketTag.RUTHLESS, cards=(card("Armageddon", CardFlag.MASS_LAND_DENIAL),)), 5),
        # A tag the rules don't explain still holds as the least.
        (estimate(BracketTag.RUTHLESS, (combo("medium", 3, TwoCard.ARGUABLY, MAYBE_WINS),)), 4),
        (estimate(BracketTag.CORE), 2),
        # One extra-turn card fits bracket 1 since 2026-12-14, below Spellbook's Core.
        (estimate(BracketTag.CORE, cards=(card("Time Warp", CardFlag.EXTRA_TURN),)), 1),
        (estimate(BracketTag.POWERFUL, (combo("slow", 2, TwoCard.ARGUABLY),)), 4),
        (estimate(BracketTag.BANNED, cards=(card("Mana Crypt", CardFlag.BANNED),)), None),
    ],
)
def test_lowest_bracket_follows_the_official_rules(built: BracketEstimate, expected: int | None) -> None:
    assert lowest_bracket(built) == expected


@pytest.mark.parametrize(
    ("built", "expected"),
    [
        # The tag's own brackets where the rules ask no more of it.
        (estimate(BracketTag.EXHIBITION), "1+"),
        (estimate(BracketTag.SPICY, (combo("x", 4, TwoCard.YES, MAYBE_WINS),)), "3-4"),
        (estimate(BracketTag.RUTHLESS, (combo("fast", 4, TwoCard.YES),)), "4+"),
        # From the official lowest bracket up where they ask more, to the tag's top where it has one.
        (estimate(BracketTag.POWERFUL, (combo("medium", 3, TwoCard.YES),)), "4+"),
        (estimate(BracketTag.SPICY, (combo("x", 4, TwoCard.ARGUABLY),)), "4"),
        (estimate(BracketTag.ODDBALL, (combo("slow", 2, TwoCard.YES),)), "4+"),
        # From below the tag where they ask less.
        (estimate(BracketTag.CORE, cards=(card("Time Warp", CardFlag.EXTRA_TURN),)), "1+"),
        (estimate(BracketTag.RUTHLESS, cards=(card("Armageddon", CardFlag.MASS_LAND_DENIAL),)), "5"),
        (estimate(BracketTag.BANNED, cards=(card("Mana Crypt", CardFlag.BANNED),)), "not legal"),
    ],
)
def test_estimate_brackets_are_the_official_ones(built: BracketEstimate, expected: str) -> None:
    assert estimate_brackets(built) == expected


def test_a_ceiling_above_the_set_bracket_is_a_note_even_without_an_estimate() -> None:
    check = check_bracket(2, 3, None)
    assert check.notes == ("the profile's bracket ceiling (3) is above the Archidekt bracket (2)",)
    assert check.causes == ()


def test_banned_cards_are_always_a_cause() -> None:
    banned = estimate(BracketTag.BANNED, cards=(card("Mana Crypt", CardFlag.BANNED),))
    check = check_bracket(5, None, banned)
    assert check.notes == ("Commander Spellbook finds cards that are not legal in Commander",)
    assert summary(check.causes) == [(BracketTag.BANNED, Reason.BANNED, ("Mana Crypt",))]


def test_a_tag_the_rules_dont_explain_says_the_causes_may_be_incomplete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Spellbook says Ruthless, but nothing in the answer meets a Ruthless rule.
    unexplained = estimate(BracketTag.RUTHLESS, (combo("medium", 3, TwoCard.YES),))
    check = check_bracket(2, None, unexplained)
    assert check.notes == (
        "the estimate (4+) is above the Archidekt bracket (2)",
        "Spellbook's tag (Ruthless) differs from its rules (Powerful); causes may be incomplete",
    )
    assert [c.reason for c in check.causes] == [Reason.TWO_CARD]
    assert "differs from its rules" in caplog.text
