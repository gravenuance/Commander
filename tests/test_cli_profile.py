import json
from pathlib import Path
from typing import Any

import pytest

from commander import cli_meta
from commander.archidekt import parse_deck
from commander.bracket import CACHE_FOLDER as SPELLBOOK_CACHE_FOLDER
from commander.bracket import estimate_cache, estimate_deck
from commander.deckprofile import PROFILE_FILE
from commander.metadata import MetaData
from commander.models import Deck
from commander.net import Fetcher
from commander.spellbook import SpellbookClient
from conftest import FakeSpellbook, Json
from test_cli import NOW, run, suggest, synced

PROFILE = """\
archetype = "Dwarf aggro"
bracket_ceiling = 4
max_card_eur = 20
[targets]
draw = 0
[themes]
types = ["Instant"]
tags = ["no-such-tag"]
[exclude]
cards = ["Chaos Warp"]
[keep]
categories = ["Maybeboard"]
[ideas]
commanders = ["The Gitrog Monster", ["Tevesh Szat, Doom of Fools", "Kodama of the East Tree"]]
tag_search = true
"""


def deck_folder(tmp_path: Path) -> Path:
    return next((tmp_path / "decks").iterdir())


def profile(args: list[str], tmp_path: Path, cache: Path) -> tuple[int, str, str]:
    result = run(["profile", *args, "--workspace", str(tmp_path / "decks")], tmp_path, cache=cache)
    return result.code, result.out, result.err


def without_profile(tmp_path: Path) -> None:
    """Take away the profile sync writes (ADR 0039), as for a deck not synced since it was added."""
    (deck_folder(tmp_path) / PROFILE_FILE).unlink()


def test_init_writes_a_template_once(tmp_path: Path, raw_deck: Json, own_cache: Path) -> None:
    synced(tmp_path, raw_deck)
    without_profile(tmp_path)
    code, out, _ = profile(["magda", "--init"], tmp_path, own_cache)
    assert code == 0
    assert (deck_folder(tmp_path) / PROFILE_FILE).is_file()
    assert out.startswith("wrote ")
    code, _, err = profile(["magda", "--init"], tmp_path, own_cache)
    assert code == 2
    assert "already exists" in err


def test_without_a_profile_says_how_to_start_one(tmp_path: Path, raw_deck: Json, own_cache: Path) -> None:
    synced(tmp_path, raw_deck)
    without_profile(tmp_path)
    code, out, _ = profile(["magda"], tmp_path, own_cache)
    assert code == 0
    assert out.splitlines()[1:] == [
        "no profile; `cmdr profile 10000001 --init` starts one",
        "from Archidekt:",
        "  Dwarves (deck tag): types Dwarf",
        "  Vehicles (deck tag): types Vehicle",
        "  cEDH (deck tag): how the deck plays, not a theme",
    ]


def test_profile_is_shown_and_unknown_tags_are_warned(
    tmp_path: Path, raw_deck: Json, own_cache: Path
) -> None:
    synced(tmp_path, raw_deck)
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(PROFILE, encoding="utf-8")
    code, out, err = profile(["magda"], tmp_path, own_cache)
    assert code == 0
    assert out.splitlines()[1:] == [
        "archetype: Dwarf aggro",
        "bracket ceiling: 4",
        "price limit: €20.00",
        "targets: draw 0",
        "themes: types Instant; tags no-such-tag",
        "exclude: Chaos Warp",
        "keep: categories Maybeboard",
        "ideas also from: The Gitrog Monster; Tevesh Szat, Doom of Fools + Kodama of the East Tree",
        "search decks by tag: on",
        "grace cards: -",
        "isolate lists holding: -",
        "from Archidekt:",
        "  Dwarves (deck tag): types Dwarf",
        "  Vehicles (deck tag): types Vehicle",
        "  cEDH (deck tag): how the deck plays, not a theme",
    ]
    assert "tag 'no-such-tag' is not a Tagger tag" in err


GRACE = '[grace]\n"Basalt Monolith" = 3\n"Rings of Brighthearth" = 2.5\n'


def test_profile_lists_its_grace_cards_with_their_factors(
    tmp_path: Path, raw_deck: Json, own_cache: Path
) -> None:
    synced(tmp_path, raw_deck)
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(PROFILE + GRACE, encoding="utf-8")
    code, out, _ = profile(["magda"], tmp_path, own_cache)
    assert code == 0
    assert "grace cards: Basalt Monolith \u00d73, Rings of Brighthearth \u00d72.5" in out.splitlines()
    data = json.loads(profile(["magda", "--json"], tmp_path, own_cache)[1])
    assert data["grace"] == {"Basalt Monolith": 3.0, "Rings of Brighthearth": 2.5}
    assert data["isolate"] is None


def test_profile_shows_the_isolate_setting(tmp_path: Path, raw_deck: Json, own_cache: Path) -> None:
    synced(tmp_path, raw_deck)
    isolating = PROFILE + GRACE + "\n[isolate]\ngrace_cards = 2\n"
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(isolating, encoding="utf-8")
    code, out, _ = profile(["magda"], tmp_path, own_cache)
    assert code == 0
    lines = out.splitlines()
    assert lines[lines.index("grace cards: Basalt Monolith ×3, Rings of Brighthearth ×2.5") + 1] == (
        "isolate lists holding: at least 2 grace cards"
    )
    assert json.loads(profile(["magda", "--json"], tmp_path, own_cache)[1])["isolate"] == 2


def test_profile_says_the_tag_search_is_off_by_default(
    tmp_path: Path, raw_deck: Json, own_cache: Path
) -> None:
    synced(tmp_path, raw_deck)
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(
        PROFILE.replace("tag_search = true", ""), encoding="utf-8"
    )
    assert "search decks by tag: off" in profile(["magda"], tmp_path, own_cache)[1].splitlines()
    data = json.loads(profile(["magda", "--json"], tmp_path, own_cache)[1])
    assert data["ideas"]["tagSearch"] is False


def test_profile_flags_grace_names_that_match_no_card(
    tmp_path: Path, raw_deck: Json, own_cache: Path
) -> None:
    synced(tmp_path, raw_deck)
    grace = '[grace]\n"Battered Golem" = 3\n"Nonesuch Relic" = 4\n'
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(grace, encoding="utf-8")
    code, out, err = profile(["magda"], tmp_path, own_cache)
    assert code == 0
    assert "grace cards: Battered Golem \u00d73, Nonesuch Relic \u00d74" in out.splitlines()
    assert "cmdr: grace card 'Nonesuch Relic' is no card in the card data" in err
    assert "'Battered Golem'" not in err
    data = json.loads(profile(["magda", "--json"], tmp_path, own_cache)[1])
    assert data["unknownGrace"] == ["Nonesuch Relic"]


def test_profile_shows_the_derived_themes_it_leaves_out(
    tmp_path: Path, raw_deck: Json, own_cache: Path
) -> None:
    synced(tmp_path, raw_deck)
    ignoring = PROFILE.replace("[exclude]", 'ignore = ["Vehicles", "Spaghetti", "ramp"]\n[exclude]')
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(ignoring, encoding="utf-8")
    code, out, err = profile(["magda"], tmp_path, own_cache)
    assert code == 0
    lines = out.splitlines()
    assert "themes: types Instant; tags no-such-tag; ignore Vehicles, Spaghetti, ramp" in lines
    assert "  Vehicles (deck tag): left out by the profile" in lines
    assert "the profile ignores 'Spaghetti', which is no deck tag, category or Tagger tag" in err
    # A Tagger tag can be ignored as a leaning (ADR 0016), so it is no unknown name.
    assert "'ramp'" not in err


def test_profile_names_its_themes_a_deck_tag_already_names(
    tmp_path: Path, raw_deck: Json, own_cache: Path
) -> None:
    synced(tmp_path, raw_deck)
    dwarves = PROFILE.replace('types = ["Instant"]', 'types = ["Instant", "Dwarf"]')
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(dwarves, encoding="utf-8")
    lines = profile(["magda"], tmp_path, own_cache)[1].splitlines()
    # The fixture deck's Dwarves deck tag names Dwarf; Instant is the profile's own.
    assert "  profile themes these already name: types Dwarf" in lines


def test_profile_json(tmp_path: Path, raw_deck: Json, own_cache: Path) -> None:
    synced(tmp_path, raw_deck)
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(PROFILE, encoding="utf-8")
    code, out, _ = profile(["magda", "--json"], tmp_path, own_cache)
    assert code == 0
    data = json.loads(out)
    assert (data["maxCardCents"], data["targets"], data["unknownTags"]) == (
        2000,
        {"draw": 0},
        ["no-such-tag"],
    )
    assert data["derived"][1] == {
        "source": "deck tag",
        "name": "Vehicles",
        "types": ["Vehicle"],
        "keywords": [],
        "tags": [],
        "covered": None,
        "size": None,
        "used": True,
    }
    assert (data["broadTags"], data["unmatchedDeckTags"], data["vagueCategories"]) == (["cEDH"], [], [])
    assert (data["themes"]["ignore"], data["unknownIgnores"]) == ([], [])
    assert data["ideas"]["tagSearch"] is True


def test_profile_reads_the_cached_meta_at_an_unset_decks_estimated_bracket(
    tmp_path: Path, raw_deck: Json, own_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unset = {key: value for key, value in raw_deck.items() if key != "edhBracket"}
    synced(tmp_path, unset)
    with FakeSpellbook().client() as http:
        estimate_deck(
            parse_deck(unset),
            SpellbookClient(Fetcher(http, max_attempts=1)),
            estimate_cache(own_cache / SPELLBOOK_CACHE_FOLDER),
            now=lambda: NOW,
            refresh=False,
        )
    read: list[int | None] = []
    real = cli_meta.gather_for

    def spying(deck: Deck, *args: Any, **kwargs: Any) -> MetaData:  # noqa: ANN401 - passed on as it came
        read.append(deck.bracket)
        return real(deck, *args, **kwargs)

    monkeypatch.setattr(cli_meta, "gather_for", spying)
    code, _, err = profile(["magda"], tmp_path, own_cache)
    assert code == 0, err
    # The fake Spellbook says Ruthless 4+, the deck has no bracket, and no estimate is asked for.
    assert read == [4]


def test_invalid_profile_is_a_usage_error(tmp_path: Path, raw_deck: Json, own_cache: Path) -> None:
    synced(tmp_path, raw_deck)
    (deck_folder(tmp_path) / PROFILE_FILE).write_text("bracket_ceiling = 9\n", encoding="utf-8")
    code, _, err = profile(["magda"], tmp_path, own_cache)
    assert code == 2
    assert "bracket_ceiling must be a whole number from 1 to 5" in err


def test_suggest_follows_the_profile(tmp_path: Path, raw_deck: Json, own_cache: Path) -> None:
    fake = synced(tmp_path, raw_deck)
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(PROFILE, encoding="utf-8")
    result = suggest(["magda", "--json"], tmp_path, fake, own_cache)
    assert result.code == 0, result.err
    [deck] = json.loads(result.out)
    roles = {r["role"]: r for r in deck["roles"]}
    # draw 0 is met; Mind Stone has no price and Jeska's Will (EUR 33.80) is over the EUR 20 limit;
    # Chaos Warp is an Instant but excluded by name.
    assert (roles["draw"]["have"], roles["draw"]["target"], roles["draw"]["short"]) == (0, 0, False)
    assert [i["name"] for i in roles["ramp"]["ideas"]] == ["Arcane Signet"]
    # Lightning Bolt is an Instant, the profile's theme; High-Speed Hoverbike is from the Vehicles deck tag.
    assert [(i["name"], i["fits"]) for i in deck["themed"]] == [
        ("Lightning Bolt", ["profile"]),
        ("High-Speed Hoverbike", ["Vehicles"]),
    ]
    assert deck["ceiling"] == 4
    assert "profile tag 'no-such-tag' is not a Tagger tag" in result.err


def test_suggest_leaves_out_the_derived_themes_the_profile_ignores(
    tmp_path: Path, raw_deck: Json, own_cache: Path
) -> None:
    fake = synced(tmp_path, raw_deck)
    ignoring = PROFILE.replace("[exclude]", 'ignore = ["vehicles", "Spaghetti"]\n[exclude]')
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(ignoring, encoding="utf-8")
    result = suggest(["magda", "--json"], tmp_path, fake, own_cache)
    [deck] = json.loads(result.out)
    assert [i["name"] for i in deck["themed"]] == ["Lightning Bolt"]
    assert "the profile ignores 'Spaghetti', which is no deck tag or category" in result.err


def test_suggest_prints_the_themed_section(tmp_path: Path, raw_deck: Json, own_cache: Path) -> None:
    fake = synced(tmp_path, raw_deck)
    (deck_folder(tmp_path) / PROFILE_FILE).write_text(PROFILE, encoding="utf-8")
    out = suggest(["magda"], tmp_path, fake, own_cache).out
    section = out.split("\ncards that fit the deck's themes (most played first)\n")[1]
    assert section.splitlines()[0].endswith("  Lightning Bolt (fits profile)")


def test_deck_tags_too_broad_for_a_theme_say_which_kind_they_are(
    tmp_path: Path, raw_deck: Json, own_cache: Path
) -> None:
    for position, name in enumerate(("Draw", "Creatures"), start=1):
        raw_deck["deckTags"].append({"id": 1_547_800 + position, "tag": 90 + position, "name": name})
    synced(tmp_path, raw_deck)
    code, out, _ = profile(["magda"], tmp_path, own_cache)
    assert code == 0
    assert out.splitlines()[-3:] == [
        "  cEDH (deck tag): how the deck plays, not a theme",
        "  Draw (deck tag): a role, not a theme",
        "  Creatures (deck tag): a card type, not a theme",
    ]
