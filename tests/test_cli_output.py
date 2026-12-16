import io

from commander.bracketcheck import check_bracket
from commander.bracketpreview import BracketPreview
from commander.cli_output import print_bracket_preview, print_check, write_json
from commander.deckcache import Answer, AnswerSource
from commander.spellbook import BracketEstimate, BracketTag, CardFlag, Combo, ComboFlag, FlaggedCard, TwoCard

TUTOR = FlaggedCard("Demonic Tutor", 1, frozenset({CardFlag.GAME_CHANGER}))
TWO_CARD = Combo(
    "1-2",
    BracketTag.EXHIBITION,
    ("A", "B"),
    ("Win the game",),
    TwoCard.YES,
    3,
    frozenset({ComboFlag.RELEVANT}),
)


def test_the_bracket_preview_shows_the_official_brackets_before_and_after() -> None:
    before = BracketEstimate(BracketTag.POWERFUL, (), (TUTOR,))
    after = BracketEstimate(BracketTag.POWERFUL, (TWO_CARD,), (TUTOR,))
    answer = Answer(after, AnswerSource.FETCHED, None, None)
    out = io.StringIO()

    print_bracket_preview(BracketPreview(before, answer, check_bracket(3, None, after)), out)

    # Spellbook tags both Powerful (3+); bracket 3 bars the two-card combo since 2026-12-14.
    assert out.getvalue().splitlines() == [
        "  bracket after these changes: 4+ (Powerful), was 3+",
        "  ! the estimate (4+) is above the Archidekt bracket (3)",
        "  because of:",
        "    4+   Powerful   a two-card combo that wins: A + B",
    ]


def test_a_banned_cause_has_no_brackets_column() -> None:
    banned = BracketEstimate(
        BracketTag.BANNED, (), (FlaggedCard("Mana Crypt", 1, frozenset({CardFlag.BANNED})),)
    )
    out = io.StringIO()

    print_check(check_bracket(2, None, banned), out)

    assert out.getvalue().splitlines()[-1] == "    -    Banned     not legal in Commander: Mana Crypt"


def test_write_json_indents_keeps_unicode_and_ends_with_a_newline() -> None:
    out = io.StringIO()

    write_json({"deck": "Ellivere \U0001f333", "ids": [1, 2]}, out)

    assert out.getvalue() == '{\n  "deck": "Ellivere \U0001f333",\n  "ids": [\n    1,\n    2\n  ]\n}\n'
