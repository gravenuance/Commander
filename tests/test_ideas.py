"""Compiling Considering from the meta and recent Archidekt decks (ADR 0028)."""

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date, timedelta
from functools import partial
from pathlib import Path

import pytest

from commander import ideas as ideas_module
from commander.answers import card_key
from commander.board import (
    Actor,
    BoardService,
    Origin,
    OriginPool,
    Relabel,
    Status,
    read_activity,
    read_board,
)
from commander.carddb import CardDb
from commander.deckcache import Answer, AnswerSource, request_key
from commander.deckprofile import Profile
from commander.ideas import (
    Idea,
    adjacent_ideas,
    compile_ideas,
    deck_shares,
    idea_labels,
    ideas_summary,
    rejudge_ideas,
    relabel_legacy_ideas,
    search_tags,
    staple_ideas,
    tagged_ideas,
)
from commander.meta import Basis, CardShare, Staples
from commander.metadata import MetaData, PeerList, PeerLists, TaggedDecks
from commander.models import Deck
from commander.peersearch import PeerDeck, Site
from commander.spellbook import BracketTag, ComboMatches, deck_request, parse_matches
from commander.store import StoredDeck
from commander.suggest import combos_cache, fresh_saved_combos
from commander.tournaments import Entry
from commander.weightedshare import ShareTable, SourceShare, WeightedShare, weighted_shares
from conftest import BATTERED_GOLEM, build_card_db, extra_tag_line, load_fixture
from test_meta import NOW, SINCE, db, deck, entry, meta_data, peer

__all__ = ["db", "deck"]  # fixtures shared with test_meta


def share(name: str, lists: int, of_lists: int, peers: int, of_peers: int) -> CardShare:
    return CardShare(
        name, lists, lists / of_lists if of_lists else 0.0, peers, peers / of_peers, flagged=False
    )


def test_a_source_caps_its_ideas_by_weighted_share_not_plain_share(
    deck: Deck, db: CardDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ideas_module, "MAX_PER_SOURCE", 1)
    old, recent = date(2026, 8, 20), date(2026, 10, 10)
    # Mind Stone is in 8 of 10 lists but 3 of them are old; Jeska's Will is in 7, all recent: plain 0.8 > 0.7,
    # weighted the other way round.
    lists = [
        entry(
            2,
            40,
            8,
            [*(["Mind Stone"] if i <= 8 else []), *(["Jeska's Will"] if i >= 4 else [])],
            old if i <= 3 else recent,
        )
        for i in range(1, 11)
    ]
    added = compile_ideas(StoredDeck(tmp_path, deck), meta_data(lists), db, now=lambda: NOW)
    assert [c.name for c in added[Origin.META]] == ["Jeska's Will"]


def test_staples_become_ideas_of_the_source_playing_them_more_most_played_first(deck: Deck) -> None:
    rows = (
        share("Mind Stone", 4, 5, 1, 4),
        share("Lotus Petal", 1, 5, 3, 4),
        share("Jeska's Will", 5, 5, 4, 4),
    )
    found = staple_ideas(deck, Staples(rows, 5, Basis.TOP_CUT, 4), SINCE)
    assert [(i.name, i.origin) for i in found] == [
        ("Jeska's Will", Origin.META),
        ("Mind Stone", Origin.META),
        ("Lotus Petal", Origin.DECKS),
    ]
    assert found[2].reason == (
        "in 1 of 5 top-cut Magda lists on TopDeck since 2026-08-16;"
        " in 3 of 4 most-viewed recent Archidekt decks"
    )


def test_an_idea_goes_to_the_source_with_the_larger_weighted_share_not_plain_share(deck: Deck) -> None:
    # Plain: 4 of 5 lists against 3 of 4 decks favours the meta; weighted, the decks play it more.
    row = share("Mind Stone", 4, 5, 3, 4)
    weighted = WeightedShare(0.7, 7, 9, SourceShare(0.6, 4, 5), SourceShare(0.9, 3, 4))
    table = ShareTable({card_key("Mind Stone"): weighted}, WeightedShare(0.0, 0, 9, None, None))
    found = staple_ideas(deck, Staples((row,), 5, Basis.TOP_CUT, 4), SINCE, table)
    assert [(i.name, i.origin, i.share) for i in found] == [("Mind Stone", Origin.DECKS, 0.9)]


def test_below_bracket_5_only_archidekt_decks_speak(deck: Deck) -> None:
    found = staple_ideas(deck, Staples((share("Lotus Petal", 0, 0, 3, 4),), 0, Basis.ALL, 4), SINCE)
    assert found == [Idea("Lotus Petal", Origin.DECKS, "in 3 of 4 most-viewed recent Archidekt decks", 0.75)]


def test_each_source_keeps_its_top_ideas_and_settles(
    deck: Deck, db: CardDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ideas_module, "MAX_PER_SOURCE", 1)
    stored = StoredDeck(tmp_path, deck)
    lists = [
        entry(i, 40, 8, ["Mind Stone", "Jeska's Will", *(["Arcane Signet"] if i <= 4 else [])])
        for i in range(1, 11)
    ]
    # Mana Crypt is as played as any, but banned: the board refuses it, so it takes no place.
    peers = [peer(i, ["Mana Crypt", "Arcane Signet", "Mind Stone", "Jeska's Will"]) for i in range(1, 11)]
    data = meta_data(lists, peers)

    first = compile_ideas(stored, data, db, now=lambda: NOW)
    [meta] = first[Origin.META]
    assert (meta.source, meta.origin, meta.status) == (Actor.CMDR, Origin.META, Status.OPEN)
    assert [c.name for c in first[Origin.DECKS]] == ["Arcane Signet"]
    assert ideas_summary(first) == "+1 from meta, +1 from archidekt decks"

    # The ideas on the board fill each source's place: nothing new on the next sync.
    assert ideas_summary(compile_ideas(stored, data, db, now=lambda: NOW)) == "no new ideas"

    # Turned down, an idea frees its place for the next one.
    BoardService(tmp_path, deck, db, now=lambda: NOW).decide(meta.name, Status.REJECTED, Actor.YOU)
    [following] = compile_ideas(stored, data, db, now=lambda: NOW)[Origin.META]
    assert following.name != meta.name
    turned_down = read_board(tmp_path).find(meta.name)
    assert turned_down is not None
    assert turned_down.status is Status.REJECTED


def test_an_idea_with_no_deck_card_to_replace_still_goes_on_the_board_and_takes_a_place(
    deck: Deck, db: CardDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ancient Tomb is ramp, and the deck's only ramp is its commander, who is never offered as a cut.
    peers = [peer(i, ["Ancient Tomb", "Arcane Signet"]) for i in range(1, 4)]
    stored = StoredDeck(tmp_path, deck)
    added = compile_ideas(stored, meta_data([], peers), db, now=lambda: NOW)
    assert sorted(c.name for c in added[Origin.DECKS]) == ["Ancient Tomb", "Arcane Signet"]
    tomb = read_board(tmp_path).find("Ancient Tomb")
    assert tomb is not None
    assert (tomb.status, tomb.origin, tomb.replace) == (Status.OPEN, Origin.DECKS, ())

    # Both are in 3 of 3 decks, so the one place goes to the first by name: the idea with no target.
    monkeypatch.setattr(ideas_module, "MAX_PER_SOURCE", 1)
    other = tmp_path / "limited"
    other.mkdir()
    [only] = compile_ideas(StoredDeck(other, deck), meta_data([], peers), db, now=lambda: NOW)[Origin.DECKS]
    assert only.name == "Ancient Tomb"


def test_below_bracket_5_a_turned_down_idea_comes_back_when_recent_decks_take_to_it(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    stored = StoredDeck(tmp_path, deck)
    service = BoardService(tmp_path, deck, db, now=lambda: NOW)

    [signet] = compile_ideas(stored, meta_data([], decks_playing(7, 10)), db, now=lambda: NOW)[Origin.DECKS]
    # Turned down at 7 of 10 decks, so it only returns at 90%.
    service.decide(signet.id, Status.REJECTED, Actor.YOU, share=0.7)
    assert compile_ideas(stored, meta_data([], decks_playing(8, 10)), db, now=lambda: NOW)[Origin.DECKS] == []
    [back] = compile_ideas(stored, meta_data([], decks_playing(10, 10)), db, now=lambda: NOW)[Origin.DECKS]
    assert (back.name, back.status) == ("Arcane Signet", Status.OPEN)
    assert back.reason.startswith("back: in 100% of the lists read, up from 70% when turned down")


def test_a_turned_down_idea_with_no_share_noted_gets_the_decks_as_its_baseline(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    stored = StoredDeck(tmp_path, deck)
    peers = [peer(i, ["Arcane Signet"]) for i in range(1, 4)]
    [signet] = compile_ideas(stored, meta_data([], peers), db, now=lambda: NOW)[Origin.DECKS]
    BoardService(tmp_path, deck, db, now=lambda: NOW).decide(signet.id, Status.REJECTED, Actor.YOU)
    assert compile_ideas(stored, meta_data([], peers), db, now=lambda: NOW)[Origin.DECKS] == []
    turned_down = read_board(tmp_path).find("Arcane Signet")
    assert turned_down is not None
    assert turned_down.rejected_share == pytest.approx(1.0)


def test_an_applied_card_the_deck_no_longer_holds_is_an_idea_again_like_any_other(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    stored = StoredDeck(tmp_path, deck)
    service = BoardService(tmp_path, deck, db, now=lambda: NOW)
    peers = [peer(i, ["Arcane Signet"]) for i in range(1, 4)]
    [signet] = compile_ideas(stored, meta_data([], peers), db, now=lambda: NOW)[Origin.DECKS]
    service.decide(signet.id, Status.ADD, Actor.YOU)
    service.mark_applied([signet.id], Actor.YOU, "snapshot")

    # The deck of the sync lacks the card: it was cut since, and the peers still play it.
    [back] = compile_ideas(stored, meta_data([], peers), db, now=lambda: NOW)[Origin.DECKS]

    assert (back.id, back.status) == (signet.id, Status.OPEN)
    assert back.reason.startswith("back: no longer in the deck")


def compiled_names(folder: Path, deck: Deck, db: CardDb, profile: str) -> dict[Origin, list[str]]:
    """What one compile adds with this profile.toml, from ten lists playing Mind Stone and Jeska's Will (four
    also Arcane Signet) and ten Archidekt decks playing all three, so Arcane Signet is the decks' idea."""
    folder.mkdir()
    (folder / "profile.toml").write_text(profile, encoding="utf-8")
    lists = [
        entry(i, 40, 8, ["Mind Stone", "Jeska's Will", *(["Arcane Signet"] if i <= 4 else [])])
        for i in range(1, 11)
    ]
    peers = [peer(i, ["Arcane Signet", "Mind Stone", "Jeska's Will"]) for i in range(1, 11)]
    added = compile_ideas(StoredDeck(folder, deck), meta_data(lists, peers), db, now=lambda: NOW)
    return {origin: sorted(card.name for card in cards) for origin, cards in added.items()}


def test_cards_the_profile_excludes_by_name_or_tag_are_no_ideas(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    by_name = compiled_names(
        tmp_path / "name", deck, db, 'version = 1\n[exclude]\ncards = ["Jeska\'s Will"]\n'
    )
    assert by_name == {
        Origin.META: ["Mind Stone"],
        Origin.DECKS: ["Arcane Signet"],
        Origin.ADJACENT: [],
        Origin.TAGGED: [],
    }
    by_tag = compiled_names(tmp_path / "tag", deck, db, 'version = 1\n[exclude]\ntags = ["ramp"]\n')
    assert by_tag == {Origin.META: [], Origin.DECKS: [], Origin.ADJACENT: [], Origin.TAGGED: []}


def test_ideas_over_the_profiles_ceiling_or_price_cap_are_left_out(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    # Jeska's Will is a game changer, which lifts a bracket 2 deck to 3.
    capped = compiled_names(
        tmp_path / "ceiling", replace(deck, bracket=2), db, "version = 1\nbracket_ceiling = 2\n"
    )
    # Below bracket 5 the deck's budget (ADR 0025) also leaves out Mind Stone, which has no price.
    assert capped == {
        Origin.META: [],
        Origin.DECKS: ["Arcane Signet"],
        Origin.ADJACENT: [],
        Origin.TAGGED: [],
    }
    # Jeska's Will costs EUR 33.80 and Mind Stone has no price; Arcane Signet costs EUR 0.30.
    cheap = compiled_names(tmp_path / "price", deck, db, "version = 1\nmax_card_eur = 1\n")
    assert cheap == {Origin.META: [], Origin.DECKS: ["Arcane Signet"], Origin.ADJACENT: [], Origin.TAGGED: []}


TAG_SEARCH = "version = 1\n[ideas]\ntag_search = true\n"
ALIKE = (
    "version = 1\n[ideas]\n"
    'commanders = ["The Gitrog Monster", ["Tevesh Szat, Doom of Fools", "Kodama of the East Tree"]]\n'
)


def test_the_adjacent_commanders_pooled_decks_give_ideas_named_after_them(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    # Arcane Signet is in half the pool, the least a staple needs; Lightning Bolt in a quarter.
    pool = [
        peer(1, ["Arcane Signet"]),
        peer(2, ["Arcane Signet", "Lightning Bolt"]),
        peer(3, []),
        peer(4, []),
    ]
    added = compile_ideas(StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, adjacent=pool)
    [signet] = added[Origin.ADJACENT]
    assert (signet.name, signet.origin) == ("Arcane Signet", Origin.ADJACENT)
    assert signet.reason == "in 2 of 4 recent Gitrog and Tevesh + Kodama decks"
    assert ideas_summary(added) == "+1 from adjacent decks"


def test_a_turbo_deck_gets_no_off_plan_adjacent_ideas(deck: Deck, db: CardDb, tmp_path: Path) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    # Both in every pooled deck; Lightning Bolt is removal, off a Turbo deck's plan.
    pool = [peer(i, ["Arcane Signet", "Lightning Bolt"]) for i in range(1, 5)]
    turbo = replace(deck, tags=("Turbo",))
    added = compile_ideas(StoredDeck(tmp_path, turbo), meta_data([], []), db, now=lambda: NOW, adjacent=pool)
    assert [card.name for card in added[Origin.ADJACENT]] == ["Arcane Signet"]


def test_a_pool_under_three_decks_or_a_profile_naming_none_gives_no_adjacent_ideas(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    small = tmp_path / "small"
    small.mkdir()
    (small / "profile.toml").write_text(ALIKE, encoding="utf-8")
    pool = [peer(1, ["Arcane Signet"]), peer(2, ["Arcane Signet"])]
    added = compile_ideas(StoredDeck(small, deck), meta_data([], []), db, now=lambda: NOW, adjacent=pool)
    assert added[Origin.ADJACENT] == []
    unnamed = tmp_path / "unnamed"
    unnamed.mkdir()
    pool.append(peer(3, ["Arcane Signet"]))
    added = compile_ideas(StoredDeck(unnamed, deck), meta_data([], []), db, now=lambda: NOW, adjacent=pool)
    assert added[Origin.ADJACENT] == []


def decks_playing(playing: int, total: int) -> list[PeerList]:
    return [peer(i, ["Arcane Signet"] if i <= playing else ["Unknown Card"]) for i in range(1, total + 1)]


def test_a_card_is_an_idea_when_the_wilson_lower_bound_of_its_share_reaches_30_percent(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    # Ten equal decks: 6 playing it have a lower bound of 0.313, 5 of 0.237.
    for playing, expected in ((6, ["Arcane Signet"]), (5, [])):
        folder = tmp_path / f"playing-{playing}"
        folder.mkdir()
        added = compile_ideas(
            StoredDeck(folder, deck), meta_data([], decks_playing(playing, 10)), db, now=lambda: NOW
        )
        assert [c.name for c in added[Origin.DECKS]] == expected


def test_one_deck_is_too_little_to_judge_but_two_agreeing_ones_are_enough(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    # One deck playing it: lower bound 0.2065. Two of two: 0.3424.
    for total, expected in ((1, []), (2, ["Arcane Signet"])):
        folder = tmp_path / f"decks-{total}"
        folder.mkdir()
        added = compile_ideas(
            StoredDeck(folder, deck), meta_data([], decks_playing(total, total)), db, now=lambda: NOW
        )
        assert [c.name for c in added[Origin.DECKS]] == expected


def themed_deck(deck: Deck, tags: tuple[str, ...]) -> Deck:
    """Magda (a Dwarf), Disruptor Flute and High-Speed Hoverbike (both Flash), Battered Golem (a Golem); the
    Hoverbike is also a Vehicle. So Flash matches two cards and Golems, Dwarves and Vehicles one each."""
    names = ("Magda, Brazen Outlaw", "Disruptor Flute", "High-Speed Hoverbike", "Battered Golem")
    cards = tuple(replace(card, in_deck=True) for card in deck.cards if card.name in names)
    return replace(deck, cards=cards, tags=tags)


def test_only_the_three_theme_tags_most_of_the_decks_cards_match_are_searched(deck: Deck, db: CardDb) -> None:
    themed = themed_deck(deck, ("Golems", "Dwarves", "Flash", "Vehicles"))
    # Flash matches two cards; the three matching one each keep Archidekt's order, so Vehicles falls out.
    assert search_tags(themed, Profile(tag_search=True), db) == ["Flash", "Golems", "Dwarves"]


def test_a_deck_with_fewer_than_four_theme_tags_searches_all_of_them_by_prevalence(
    deck: Deck, db: CardDb
) -> None:
    themed = themed_deck(deck, ("Dwarves", "Flash"))
    assert search_tags(themed, Profile(tag_search=True), db) == ["Flash", "Dwarves"]


def test_an_ignored_theme_tag_is_not_searched_and_makes_room_for_the_next(deck: Deck, db: CardDb) -> None:
    themed = themed_deck(deck, ("Golems", "Dwarves", "Flash", "Vehicles"))
    profile = Profile(tag_search=True, ignore_themes=("Flash",))
    assert search_tags(themed, profile, db) == ["Golems", "Dwarves", "Vehicles"]


def test_no_theme_tag_is_searched_while_the_tag_search_is_off(deck: Deck, db: CardDb) -> None:
    assert search_tags(themed_deck(deck, ("Flash",)), Profile(), db) == []


def test_the_searched_tags_are_the_decks_dominant_themes_in_order(deck: Deck, db: CardDb) -> None:
    themed = themed_deck(deck, ("Golems", "Dwarves", "Flash", "Vehicles"))
    assert search_tags(themed, Profile(tag_search=True), db) == ["Flash", "Golems", "Dwarves"]


@pytest.fixture(scope="module")
def power_db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[CardDb]:
    """The card data with a made-up power-matters tag on Battered Golem."""
    tag = extra_tag_line("power-matters", BATTERED_GOLEM)
    path = build_card_db(tmp_path_factory.mktemp("powerdb"), [tag])
    with CardDb(path) as opened:
        yield opened


def test_a_deck_tag_none_of_the_decks_cards_match_is_not_a_dominant_tag(deck: Deck, db: CardDb) -> None:
    # The fixture deck holds no Elemental.
    on = Profile(tag_search=True)
    assert search_tags(themed_deck(deck, ("Flash", "Elementals")), on, db) == ["Flash"]
    assert search_tags(themed_deck(deck, ("Elementals",)), on, db) == []


def test_deck_tags_with_the_same_meaning_take_one_place_among_the_dominant_tags(
    deck: Deck, power_db: CardDb
) -> None:
    # Stompy and Power Matters both ask for the power-matters tag; Flash matches two cards, the rest one.
    themed = themed_deck(deck, ("Flash", "Stompy", "Power Matters", "Dwarves"))
    assert search_tags(themed, Profile(tag_search=True), power_db) == ["Flash", "Stompy", "Dwarves"]


def tag_pool(tag: str, *decks: list[str]) -> TaggedDecks:
    return TaggedDecks(tag, tuple(peer(i, cards) for i, cards in enumerate(decks, 1)))


def test_decks_carrying_a_theme_tag_give_ideas_named_after_the_tag(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    pool = tag_pool("Landfall", ["Arcane Signet"], ["Arcane Signet", "Lightning Bolt"], [], [])
    added = compile_ideas(StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, tagged=[pool])
    [signet] = added[Origin.TAGGED]
    assert (signet.name, signet.origin, signet.origin_tag) == ("Arcane Signet", Origin.TAGGED, "Landfall")
    assert signet.reason == "in 2 of 4 recent decks tagged Landfall"
    assert added[Origin.ADJACENT] == []
    assert ideas_summary(added) == "+1 from tagged decks"
    assert read_board(tmp_path).find("Arcane Signet") == signet


def test_a_card_several_tags_decks_play_belongs_to_the_tag_playing_it_most(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    half = tag_pool("Tokens", ["Arcane Signet"], ["Arcane Signet"], [], [])
    most = tag_pool("Landfall", ["Arcane Signet"], ["Arcane Signet"], ["Arcane Signet"], [])
    added = compile_ideas(
        StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, tagged=[half, most]
    )
    [signet] = added[Origin.TAGGED]
    assert (signet.origin_tag, signet.reason) == ("Landfall", "in 3 of 4 recent decks tagged Landfall")


def test_a_tag_with_under_three_decks_gives_no_ideas(deck: Deck, db: CardDb, tmp_path: Path) -> None:
    pool = tag_pool("Landfall", ["Arcane Signet"], ["Arcane Signet"])
    added = compile_ideas(StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, tagged=[pool])
    assert added[Origin.TAGGED] == []


def test_a_turbo_deck_gets_no_off_plan_tagged_ideas(deck: Deck, db: CardDb, tmp_path: Path) -> None:
    pool = tag_pool("Landfall", *([["Arcane Signet", "Lightning Bolt"]] * 4))
    turbo = replace(deck, tags=("Turbo",))
    added = compile_ideas(StoredDeck(tmp_path, turbo), meta_data([], []), db, now=lambda: NOW, tagged=[pool])
    assert [card.name for card in added[Origin.TAGGED]] == ["Arcane Signet"]


def test_tagged_ideas_have_a_cap_of_their_own(
    deck: Deck, db: CardDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ideas_module, "MAX_PER_SOURCE", 1)
    pool = tag_pool("Landfall", *([["Arcane Signet", "Lightning Bolt"]] * 4))
    adjacent = [peer(i, ["Arcane Signet", "Lightning Bolt"]) for i in range(1, 5)]
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "profile.toml").write_text(ALIKE, encoding="utf-8")
    added = compile_ideas(
        StoredDeck(folder, deck), meta_data([], []), db, now=lambda: NOW, adjacent=adjacent, tagged=[pool]
    )
    assert (len(added[Origin.ADJACENT]), len(added[Origin.TAGGED])) == (1, 1)


def test_staples_are_ideas_in_score_order_a_favoured_one_beating_a_slightly_more_played_neutral_one(
    deck: Deck,
) -> None:
    rows = (
        share("Mind Stone", 3, 5, 0, 4),
        replace(share("Jeska's Will", 5, 10, 0, 4), multiplier=1.25),
        replace(share("Chaos Warp", 5, 5, 0, 4), multiplier=0.8),
    )
    found = staple_ideas(deck, Staples(rows, 5, Basis.TOP_CUT, 4), SINCE)
    # 0.6, 0.5 x 1.25 = 0.625 and 1.0 x 0.8 = 0.8.
    assert [(i.name, round(i.score, 3)) for i in found] == [
        ("Chaos Warp", 0.8),
        ("Jeska's Will", 0.625),
        ("Mind Stone", 0.6),
    ]


def test_the_cap_takes_a_favoured_idea_before_a_more_played_neutral_one(
    deck: Deck, db: CardDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ideas_module, "MAX_PER_SOURCE", 1)
    # Arcane Signet (ramp, favoured by Turbo) is in 12 of 20 recent decks, the neutral Hoverbike in 13.
    peers = [
        peer(i, [*(["High-Speed Hoverbike"] if i <= 13 else []), *(["Arcane Signet"] if i <= 12 else [])])
        for i in range(1, 21)
    ]
    added = compile_ideas(
        StoredDeck(tmp_path, replace(deck, tags=("Turbo",))), meta_data([], peers), db, now=lambda: NOW
    )
    assert [card.name for card in added[Origin.DECKS]] == ["Arcane Signet"]

    neutral = tmp_path / "neutral"
    neutral.mkdir()
    added = compile_ideas(StoredDeck(neutral, deck), meta_data([], peers), db, now=lambda: NOW)
    assert [card.name for card in added[Origin.DECKS]] == ["High-Speed Hoverbike"]


def test_adjacent_and_tagged_ideas_are_in_score_order_too(deck: Deck, db: CardDb) -> None:
    turbo = replace(deck, tags=("Turbo",))
    decks = [peer(i, ["Arcane Signet", "High-Speed Hoverbike"]) for i in range(1, 7)]
    decks += [peer(7, ["High-Speed Hoverbike"]), peer(8, [])]
    # Signet 6 of 8, 0.75 x 1.25; Hoverbike 7 of 8, 0.875.
    groups = [("Gitrog",)]
    favoured_first = ["Arcane Signet", "High-Speed Hoverbike"]
    assert [i.name for i in adjacent_ideas(turbo, decks, groups, db, now=lambda: NOW)] == favoured_first
    assert [
        i.name for i in tagged_ideas(turbo, [TaggedDecks("Landfall", tuple(decks))], db, now=lambda: NOW)
    ] == favoured_first
    most_played_first = ["High-Speed Hoverbike", "Arcane Signet"]
    assert [i.name for i in adjacent_ideas(deck, decks, groups, db, now=lambda: NOW)] == most_played_first


def pool_on_board(folder: Path, name: str) -> OriginPool | None:
    card = read_board(folder).find(name)
    assert card is not None
    return card.origin_pool


def test_an_adjacent_idea_stores_how_many_of_its_pools_decks_play_it(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    pool = [peer(1, ["Arcane Signet"]), peer(2, ["Arcane Signet"]), peer(3, []), peer(4, [])]
    [idea] = adjacent_ideas(deck, pool, [("The Gitrog Monster",)], db, now=lambda: NOW)
    assert idea.pool == OriginPool(2, 4, 0.5)
    compile_ideas(StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, adjacent=pool)
    assert pool_on_board(tmp_path, "Arcane Signet") == OriginPool(2, 4, 0.5)


def test_a_tagged_idea_stores_the_pool_of_the_tag_that_found_it(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    half = tag_pool("Tokens", ["Arcane Signet"], ["Arcane Signet"], [], [])
    most = tag_pool("Landfall", ["Arcane Signet"], ["Arcane Signet"], ["Arcane Signet"], [])
    [idea] = tagged_ideas(deck, [half, most], db, now=lambda: NOW)
    assert (idea.tag, idea.pool) == ("Landfall", OriginPool(3, 4, 0.75))
    compile_ideas(StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, tagged=[half, most])
    assert pool_on_board(tmp_path, "Arcane Signet") == OriginPool(3, 4, 0.75)


def aged_peer(deck_id: int, cards: list[str], days: int) -> PeerList:
    return PeerList(
        PeerDeck(deck_id, f"deck {deck_id}", "someone", 10, NOW - timedelta(days=days), 5), tuple(cards)
    )


# Two decks from today play the Signet and three from 90 days ago the Hoverbike. A deck of 90 days weighs
# 0.125, so the Signet holds 2 of 2.375 of the weight (16/19) and the Hoverbike 0.375 of it (3/19).
def recency_pool() -> list[PeerList]:
    return [
        *(aged_peer(i, ["Arcane Signet"], 0) for i in (1, 2)),
        *(aged_peer(i, ["High-Speed Hoverbike"], 90) for i in (3, 4, 5)),
    ]


def test_a_newer_minority_of_the_alike_decks_makes_an_idea_and_an_older_majority_does_not(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    added = compile_ideas(
        StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, adjacent=recency_pool()
    )
    [signet] = added[Origin.ADJACENT]
    assert signet.name == "Arcane Signet"
    assert signet.reason == "in 2 of 5 recent Gitrog and Tevesh + Kodama decks, newer ones counting more"
    # The pill shows the weighted share the card passed by, not its plain 2 of 5 (stored to 4 places).
    assert pool_on_board(tmp_path, "Arcane Signet") == OriginPool(2, 5, 0.8421)


def test_a_newer_minority_of_a_tags_decks_makes_an_idea_and_an_older_majority_does_not(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    pool = TaggedDecks("Landfall", tuple(recency_pool()))
    added = compile_ideas(StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, tagged=[pool])
    [signet] = added[Origin.TAGGED]
    assert signet.name == "Arcane Signet"
    assert signet.reason == "in 2 of 5 recent decks tagged Landfall, newer ones counting more"


def test_a_pooled_idea_is_scored_by_its_recency_weighted_share(deck: Deck, db: CardDb) -> None:
    [signet] = adjacent_ideas(deck, recency_pool(), [("Gitrog",)], db, now=lambda: NOW)
    assert signet.score == pytest.approx(16 / 19)
    assert signet.pool is not None
    assert (signet.pool.count, signet.pool.total, signet.pool.share) == (2, 5, pytest.approx(16 / 19))
    [tagged] = tagged_ideas(deck, [TaggedDecks("Landfall", tuple(recency_pool()))], db, now=lambda: NOW)
    assert tagged.score == pytest.approx(16 / 19)


def test_a_reason_names_the_recency_only_when_the_plain_count_is_under_half(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    pool = [
        *(aged_peer(i, ["Arcane Signet"], 0) for i in (1, 2, 3)),
        *(aged_peer(i, [], 90) for i in (4, 5)),
    ]
    added = compile_ideas(StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, adjacent=pool)
    [signet] = added[Origin.ADJACENT]
    assert signet.reason == "in 3 of 5 recent Gitrog and Tevesh + Kodama decks"


def test_a_rejudge_keeps_an_alike_idea_the_newer_decks_play_and_turns_down_one_the_older_decks_play(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    kept = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.ADJACENT)
    dropped = seed(tmp_path, deck, db, "High-Speed Hoverbike", Actor.CMDR, origin=Origin.ADJACENT)
    data = meta_data([], [peer(1, ["Mind Stone"])])

    assert judge(tmp_path, deck, db, data, adjacent=recency_pool()) == ["High-Speed Hoverbike"]

    assert card_state(tmp_path, kept)[0] is Status.OPEN
    assert card_state(tmp_path, dropped) == (Status.REJECTED, "no longer makes the cut")


def test_a_rejudge_keeps_a_tagged_idea_the_newer_decks_play_and_turns_down_one_the_older_decks_play(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(TAG_SEARCH, encoding="utf-8")
    deck = replace(deck, tags=("Dwarves", "Flash"))
    seed_tagged = partial(seed, tmp_path, deck, db, source=Actor.CMDR, origin=Origin.TAGGED, tag="Dwarves")
    kept = seed_tagged("Arcane Signet")
    dropped = seed_tagged("High-Speed Hoverbike")
    data = meta_data([], [peer(1, ["Mind Stone"])])
    pool = TaggedDecks("Dwarves", tuple(recency_pool()))

    assert judge(tmp_path, deck, db, data, tagged=[pool]) == ["High-Speed Hoverbike"]

    assert card_state(tmp_path, kept)[0] is Status.OPEN
    assert card_state(tmp_path, dropped) == (Status.REJECTED, "no longer makes the cut")


def test_meta_and_deck_ideas_have_no_pool(deck: Deck, db: CardDb, tmp_path: Path) -> None:
    compile_ideas(StoredDeck(tmp_path, deck), meta_data([], decks_playing(4, 4)), db, now=lambda: NOW)
    cards = read_board(tmp_path).cards
    assert cards
    assert all(card.origin_pool is None for card in cards)


def test_a_sync_gives_an_idea_already_on_the_board_without_a_pool_its_pool(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    pool = [peer(1, ["Arcane Signet"]), peer(2, ["Arcane Signet"]), peer(3, []), peer(4, [])]
    service = BoardService(tmp_path, deck, db, now=lambda: NOW)
    service.propose("Arcane Signet", Actor.CMDR, reason="in 2 of 4 recent decks", origin=Origin.ADJACENT)
    assert read_board(tmp_path).cards[0].origin_pool is None
    compile_ideas(StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, adjacent=pool)
    [card] = read_board(tmp_path).cards
    assert (card.reason, card.origin_pool) == ("in 2 of 4 recent decks", OriginPool(2, 4, 0.5))


def same_weight_lists(card: str, playing: int, of: int = 10) -> list[Entry]:
    """`of` equally weighted lists, `playing` of which run `card`; all run a Mind Stone."""
    return [entry(1, 40, 16, ["Mind Stone", *([card] if i < playing else [])]) for i in range(of)]


def seed(
    folder: Path,
    deck: Deck,
    db: CardDb,
    name: str,
    source: Actor,
    *,
    origin: Origin | None = None,
    tag: str | None = None,
    pool: OriginPool | None = None,
    status: Status = Status.OPEN,
    reason: str = "seeded",
) -> str:
    service = BoardService(folder, deck, db, now=lambda: NOW)
    card = service.propose(name, source, reason=reason, origin=origin, origin_tag=tag, origin_pool=pool)
    if status is Status.ADD:
        service.decide(card.id, Status.ADD, Actor.YOU, choice="Disruptor Flute")
    if status is Status.REJECTED:
        service.decide(card.id, Status.REJECTED, Actor.YOU, note="no thanks")
    return card.id


def card_state(folder: Path, card_id: str) -> tuple[Status, str]:
    card = read_board(folder).find(card_id)
    assert card is not None
    return card.status, card.note


def judge(
    folder: Path,
    deck: Deck,
    db: CardDb,
    data: MetaData,
    *,
    adjacent: list[PeerList] | None = None,
    tagged: list[TaggedDecks] | None = None,
    combos: Callable[[], ComboMatches | None] | None = None,
) -> list[str]:
    turned_down = rejudge_ideas(
        StoredDeck(folder, deck),
        data,
        db,
        now=lambda: NOW,
        adjacent=adjacent,
        tagged=tagged or (),
        saved_combos=combos,
    )
    return [card.name for card in turned_down]


def unavailable_lists(data: MetaData) -> MetaData:
    """The data with the tournament lists not read."""
    return replace(data, lists=Answer(None, AnswerSource.UNAVAILABLE, None, "offline"))


@pytest.mark.parametrize("origin", [Origin.META, Origin.DECKS])
def test_a_compiled_idea_that_fails_the_idea_test_is_turned_down_and_a_passing_one_stays(
    deck: Deck, db: CardDb, tmp_path: Path, origin: Origin
) -> None:
    weak = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=origin)
    strong = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=origin)
    # Of ten equally weighted lists, one plays the Jeska's Will and nine the Signet.
    lists = [entry(1, 40, 16, ["Jeska's Will" if i < 1 else "Arcane Signet"]) for i in range(10)]
    peers = [peer(i, ["Jeska's Will" if i < 1 else "Arcane Signet"]) for i in range(10)]
    data = meta_data(lists) if origin is Origin.META else meta_data([], peers)

    assert judge(tmp_path, deck, db, data) == ["Jeska's Will"]

    assert card_state(tmp_path, weak) == (Status.REJECTED, "no longer makes the cut")
    assert card_state(tmp_path, strong)[0] is Status.OPEN
    turned = read_board(tmp_path).find(weak)
    assert turned is not None
    # Its share now is what it has to rise 20 points above to come back (ADR 0028).
    assert turned.rejected_share == pytest.approx(0.1)
    [activity] = [a for a in read_activity(tmp_path) if a.action == "turned down"]
    assert (activity.actor, activity.card, activity.detail) == (
        Actor.CMDR,
        "Jeska's Will",
        "no longer makes the cut",
    )


@pytest.mark.parametrize("unread", [Site.MOXFIELD, Site.ARCHIDEKT])
def test_a_deck_idea_is_judged_by_the_decks_gathered_whichever_site_could_not_be_read(
    deck: Deck, db: CardDb, tmp_path: Path, unread: Site
) -> None:
    weak = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.DECKS)
    strong = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.DECKS)
    peers = [peer(i, ["Jeska's Will" if i < 1 else "Arcane Signet"]) for i in range(10)]
    data = meta_data([], peers)
    assert data.peers.data is not None
    half = PeerLists(data.peers.data.decks, 0, ((unread, "refused"),))

    # The pool is whatever was gathered, as if it were the whole: the same verdicts as with both sites read
    # (ADR 0066).
    assert judge(tmp_path, deck, db, replace(data, peers=replace(data.peers, data=half))) == ["Jeska's Will"]
    assert card_state(tmp_path, weak) == (Status.REJECTED, "no longer makes the cut")
    assert card_state(tmp_path, strong)[0] is Status.OPEN


def test_a_deck_idea_is_judged_by_nothing_when_no_peer_decks_could_be_gathered(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    weak = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.DECKS)
    data = meta_data([], [peer(i, ["Arcane Signet"]) for i in range(10)])
    nothing = Answer[PeerLists](None, AnswerSource.UNAVAILABLE, None, "Archidekt: down; Moxfield: refused")

    assert judge(tmp_path, deck, db, replace(data, peers=nothing)) == []
    assert card_state(tmp_path, weak)[0] is Status.OPEN


def test_cards_by_you_or_claude_and_cards_in_other_states_are_never_judged(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    ids = {
        "you": seed(tmp_path, deck, db, "Lightning Bolt", Actor.YOU, origin=Origin.META),
        "claude": seed(tmp_path, deck, db, "Chaos Warp", Actor.CLAUDE, origin=Origin.DECKS),
        "queued": seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.META, status=Status.ADD),
        "rejected": seed(
            tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.META, status=Status.REJECTED
        ),
    }
    before = (tmp_path / "board.json").read_text(encoding="utf-8")

    # A Mind Stone is all the lists play, so every seeded card fails the test.
    data = meta_data(same_weight_lists("Mind Stone", 10), [peer(1, ["Mind Stone"])])
    assert judge(tmp_path, deck, db, data) == []

    assert (tmp_path / "board.json").read_text(encoding="utf-8") == before
    assert card_state(tmp_path, ids["rejected"]) == (Status.REJECTED, "no thanks")


def test_an_origin_less_card_of_the_old_pick_up_is_judged_and_one_of_cmdr_is_not(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    old = seed(tmp_path, deck, db, "Jeska's Will", Actor.ARCHIDEKT)
    unknown = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR)

    assert judge(tmp_path, deck, db, meta_data(same_weight_lists("Mind Stone", 10))) == ["Jeska's Will"]

    assert card_state(tmp_path, old) == (Status.REJECTED, "no longer makes the cut")
    assert card_state(tmp_path, unknown)[0] is Status.OPEN


def test_a_suggest_idea_for_a_short_role_is_turned_down_once_the_deck_holds_the_target(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    # The deck holds Mind Stone, its one ramp card: a target of one is met, a target of 99 is not.
    met = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, reason="ramp is short: 0 of 1")
    short = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, reason="ramp is short: 0 of 99")
    other = seed(tmp_path, deck, db, "Chaos Warp", Actor.CMDR, reason="a reason that claims nothing")
    data = meta_data(same_weight_lists("Mind Stone", 10))

    assert judge(tmp_path, deck, db, data) == ["Jeska's Will"]

    assert card_state(tmp_path, met) == (Status.REJECTED, "no longer makes the cut")
    assert card_state(tmp_path, short)[0] is Status.OPEN
    assert card_state(tmp_path, other)[0] is Status.OPEN


def saved_combos(*, without: str = "") -> ComboMatches:
    """The fixture's combo answer, less the near-miss combos that use the card `without`."""
    matches = parse_matches(load_fixture("spellbook_combos.json"))
    near = tuple(v for v in matches.almost_included if without not in {c.name for c in v.cards})
    return replace(matches, almost_included=near)


def seed_combo_idea(folder: Path, deck: Deck, db: CardDb, name: str = "Splinter Twin") -> str:
    return seed(folder, deck, db, name, Actor.CMDR, reason="completes 1 combo (Spicy)")


def test_a_combo_idea_stands_while_the_saved_answer_has_it_as_the_one_missing_piece(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    twin = seed_combo_idea(tmp_path, deck, db)
    data = meta_data(same_weight_lists("Mind Stone", 10))

    assert judge(tmp_path, deck, db, data, combos=saved_combos) == []

    assert card_state(tmp_path, twin)[0] is Status.OPEN


def test_a_combo_idea_is_turned_down_once_no_combo_is_left_for_it_to_complete(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    gone = seed_combo_idea(tmp_path, deck, db)
    kept = seed_combo_idea(tmp_path, deck, db, "Aggravated Assault")
    data = meta_data(same_weight_lists("Mind Stone", 10))

    assert judge(tmp_path, deck, db, data, combos=lambda: saved_combos(without="Splinter Twin")) == [
        "Splinter Twin"
    ]

    assert card_state(tmp_path, gone) == (Status.REJECTED, "no longer makes the cut")
    assert card_state(tmp_path, kept)[0] is Status.OPEN


def test_a_combo_idea_is_turned_down_when_the_card_is_no_longer_the_only_missing_piece(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    # Reiterate and Jeska's Will both lack from the deck, so neither is the single missing piece.
    twin = seed_combo_idea(tmp_path, deck, db, "Jeska's Will")
    data = meta_data(same_weight_lists("Mind Stone", 10))

    assert judge(tmp_path, deck, db, data, combos=saved_combos) == ["Jeska's Will"]

    assert card_state(tmp_path, twin) == (Status.REJECTED, "no longer makes the cut")


def test_a_combo_idea_is_turned_down_when_only_a_banned_combo_is_left(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    twin = seed_combo_idea(tmp_path, deck, db)
    matches = saved_combos()
    near = tuple(
        replace(v, tag=BracketTag.BANNED) if "Splinter Twin" in {c.name for c in v.cards} else v
        for v in matches.almost_included
    )
    data = meta_data(same_weight_lists("Mind Stone", 10))

    assert judge(tmp_path, deck, db, data, combos=lambda: replace(matches, almost_included=near)) == [
        "Splinter Twin"
    ]

    assert card_state(tmp_path, twin)[0] is Status.REJECTED


def test_a_combo_idea_is_left_alone_without_a_saved_answer(deck: Deck, db: CardDb, tmp_path: Path) -> None:
    twin = seed_combo_idea(tmp_path, deck, db)
    data = meta_data(same_weight_lists("Mind Stone", 10))

    assert judge(tmp_path, deck, db, data, combos=lambda: None) == []
    assert judge(tmp_path, deck, db, data) == []

    assert card_state(tmp_path, twin)[0] is Status.OPEN


@pytest.mark.parametrize(("age", "judged"), [(timedelta(days=6), True), (timedelta(days=8), False)])
def test_a_combo_idea_is_judged_by_a_saved_answer_only_while_it_is_a_week_old_at_most(
    deck: Deck,
    db: CardDb,
    tmp_path: Path,
    age: timedelta,
    judged: bool,  # noqa: FBT001 — a parametrized expectation
) -> None:
    twin = seed_combo_idea(tmp_path, deck, db)
    cache = combos_cache(tmp_path / "combos")
    cache.save(deck.id, request_key(deck_request(deck)), saved_combos(without="Splinter Twin"), NOW - age)
    data = meta_data(same_weight_lists("Mind Stone", 10))

    turned_down = judge(
        tmp_path, deck, db, data, combos=partial(fresh_saved_combos, deck, cache, now=lambda: NOW)
    )

    assert turned_down == (["Splinter Twin"] if judged else [])
    assert card_state(tmp_path, twin)[0] is (Status.REJECTED if judged else Status.OPEN)


INSTANTS = 'version = 1\n[themes]\ntypes = ["Instant"]\n'


@pytest.mark.parametrize("reason", ["fits the deck's themes: profile", "fits the deck's themes"])
def test_a_themed_idea_stands_while_it_matches_a_current_theme_and_is_turned_down_when_it_does_not(
    deck: Deck, db: CardDb, tmp_path: Path, reason: str
) -> None:
    (tmp_path / "profile.toml").write_text(INSTANTS, encoding="utf-8")
    fits = seed(tmp_path, deck, db, "Lightning Bolt", Actor.CMDR, reason=reason)
    strays = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, reason=reason)
    data = meta_data(same_weight_lists("Mind Stone", 10))

    assert judge(tmp_path, deck, db, data) == ["Arcane Signet"]

    assert card_state(tmp_path, fits)[0] is Status.OPEN
    assert card_state(tmp_path, strays) == (Status.REJECTED, "no longer makes the cut")


def test_a_themed_idea_is_left_alone_when_the_deck_has_no_themes(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    bare = replace(deck, tags=())
    card = seed(tmp_path, bare, db, "Arcane Signet", Actor.CMDR, reason="fits the deck's themes: profile")
    data = meta_data(same_weight_lists("Mind Stone", 10))

    assert judge(tmp_path, bare, db, data) == []

    assert card_state(tmp_path, card)[0] is Status.OPEN


def test_a_card_the_user_reconsidered_is_not_turned_down_again_until_decided(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    old = seed(tmp_path, deck, db, "Jeska's Will", Actor.ARCHIDEKT, status=Status.REJECTED)
    cmdr = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.META, status=Status.REJECTED)
    service = BoardService(tmp_path, deck, db, now=lambda: NOW)
    for card_id in (old, cmdr):
        service.decide(card_id, Status.OPEN, Actor.YOU)
    # A Mind Stone is all the lists play, so both cards fail the test.
    data = meta_data(same_weight_lists("Mind Stone", 10))

    assert judge(tmp_path, deck, db, data) == []
    assert [card_state(tmp_path, card_id)[0] for card_id in (old, cmdr)] == [Status.OPEN, Status.OPEN]

    # Once the user decides a card, a later reopen by Claude leaves it as any other card.
    service.decide(cmdr, Status.REJECTED, Actor.YOU, note="no")
    service.decide(cmdr, Status.OPEN, Actor.CLAUDE)
    assert judge(tmp_path, deck, db, data) == ["Arcane Signet"]
    assert card_state(tmp_path, old)[0] is Status.OPEN


def labels_of(
    folder: Path, deck: Deck, db: CardDb, data: MetaData | None, *cards: tuple[str, Actor, Origin | None]
) -> dict[str, Relabel]:
    """The labels `idea_labels` gives the seeded cards, by card name; cards without one are left out."""
    for name, source, origin in cards:
        seed(folder, deck, db, name, source, origin=origin)
    board = read_board(folder)
    labels = idea_labels(deck, data, db, weighted_shares(data, now=lambda: NOW), board.cards)
    return {c.name: labels[c.id] for c in board.cards if c.id in labels}


LISTS_AND_DECKS = (
    "in {lists} of 10 top-cut Magda lists on TopDeck since 2026-08-16;"
    " in {decks} of 10 most-viewed recent Archidekt decks"
)


@pytest.mark.parametrize(
    ("split", "origin"),
    [((2, 8), Origin.DECKS), ((8, 2), Origin.META), ((5, 5), Origin.META)],
    ids=["decks play it more", "lists play it more", "a tie goes to the meta"],
)
def test_an_old_pick_up_is_labelled_by_the_source_that_plays_it_more_in_the_compiled_words(
    deck: Deck, db: CardDb, tmp_path: Path, split: tuple[int, int], origin: Origin
) -> None:
    in_lists, in_decks = split
    data = meta_data(same_weight_lists("Arcane Signet", in_lists), decks_playing(in_decks, 10))

    labels = labels_of(tmp_path, deck, db, data, ("Arcane Signet", Actor.ARCHIDEKT, None))

    assert labels == {
        "Arcane Signet": Relabel(origin, LISTS_AND_DECKS.format(lists=in_lists, decks=in_decks))
    }


def test_a_compiled_idea_is_labelled_again_from_todays_lists(deck: Deck, db: CardDb, tmp_path: Path) -> None:
    data = meta_data(same_weight_lists("Arcane Signet", 1), decks_playing(9, 10))

    labels = labels_of(tmp_path, deck, db, data, ("Arcane Signet", Actor.CMDR, Origin.META))

    assert labels == {"Arcane Signet": Relabel(Origin.DECKS, LISTS_AND_DECKS.format(lists=1, decks=9))}


@pytest.mark.parametrize(
    "data", [meta_data(same_weight_lists("Mind Stone", 10)), None], ids=["lists", "none"]
)
def test_a_card_no_list_plays_or_no_data_gives_the_plain_reason_and_no_source(
    deck: Deck, db: CardDb, tmp_path: Path, data: MetaData | None
) -> None:
    labels = labels_of(tmp_path, deck, db, data, ("Arcane Signet", Actor.ARCHIDEKT, None))

    assert labels == {"Arcane Signet": Relabel(None, "reconsidered; no list plays it")}


def test_alike_and_tagged_ideas_and_cards_by_you_or_claude_are_not_relabelled(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    data = meta_data(same_weight_lists("Arcane Signet", 9))

    labels = labels_of(
        tmp_path,
        deck,
        db,
        data,
        ("Arcane Signet", Actor.CMDR, Origin.ADJACENT),
        ("Jeska's Will", Actor.CMDR, Origin.TAGGED),
        ("Lightning Bolt", Actor.YOU, None),
        ("Chaos Warp", Actor.CLAUDE, None),
    )

    assert labels == {}


def test_nothing_is_judged_without_share_data_or_when_the_ideas_source_was_not_read(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    old = seed(tmp_path, deck, db, "Jeska's Will", Actor.ARCHIDEKT)
    meta = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.META)
    decks = seed(tmp_path, deck, db, "Chaos Warp", Actor.CMDR, origin=Origin.DECKS)
    before = (tmp_path / "board.json").read_text(encoding="utf-8")

    # No list at all.
    assert judge(tmp_path, deck, db, meta_data([])) == []
    assert (tmp_path / "board.json").read_text(encoding="utf-8") == before
    # Only the Archidekt decks were read: the meta idea waits, the others are judged.
    only_decks = unavailable_lists(meta_data([], [peer(1, ["Mind Stone"])]))
    assert judge(tmp_path, deck, db, only_decks) == ["Jeska's Will", "Chaos Warp"]

    assert [card_state(tmp_path, i)[0] for i in (old, meta, decks)] == [
        Status.REJECTED,
        Status.OPEN,
        Status.REJECTED,
    ]


def test_a_tagged_idea_is_judged_by_its_tags_pool_only_when_that_pool_was_read(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(TAG_SEARCH, encoding="utf-8")
    # Magda is a Dwarf and Disruptor Flute has Flash, so both tags are searched.
    deck = replace(deck, tags=("Dwarves", "Flash"))
    weak = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.TAGGED, tag="Dwarves")
    strong = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.TAGGED, tag="Dwarves")
    other = seed(tmp_path, deck, db, "Chaos Warp", Actor.CMDR, origin=Origin.TAGGED, tag="Flash")
    data = meta_data([], [peer(1, ["Mind Stone"])])
    dwarves = tag_pool("Dwarves", ["Jeska's Will"], ["Jeska's Will", "Arcane Signet"], ["Jeska's Will"], [])

    # Dwarves's pool was read, the Flash pool was not: a card in 1 of 4 decks fails, one in 3 of 4 stays.
    assert judge(tmp_path, deck, db, data, tagged=[dwarves]) == ["Arcane Signet"]

    assert card_state(tmp_path, weak) == (Status.REJECTED, "no longer makes the cut")
    assert card_state(tmp_path, strong)[0] is Status.OPEN
    assert card_state(tmp_path, other)[0] is Status.OPEN


def test_a_tagged_idea_waits_when_its_pool_is_missing_or_too_small(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(TAG_SEARCH, encoding="utf-8")
    signet = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.TAGGED, tag="Dwarves")
    data = meta_data([], [peer(1, ["Mind Stone"])])

    assert judge(tmp_path, deck, db, data) == []
    assert judge(tmp_path, deck, db, data, tagged=[tag_pool("Dwarves", [], [])]) == []

    assert card_state(tmp_path, signet)[0] is Status.OPEN


def test_an_alike_idea_is_judged_by_the_pooled_decks_only_when_they_were_read(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    weak = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.ADJACENT)
    strong = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.ADJACENT)
    data = meta_data([], [peer(1, ["Mind Stone"])])
    pool = [peer(1, ["Jeska's Will", "Arcane Signet"]), peer(2, ["Jeska's Will"]), peer(3, []), peer(4, [])]

    # Not read, or a pool too small to judge by: nothing is judged.
    assert judge(tmp_path, deck, db, data, adjacent=None) == []
    assert judge(tmp_path, deck, db, data, adjacent=pool[:2]) == []
    # Half of 4 stays, a quarter fails.
    assert judge(tmp_path, deck, db, data, adjacent=pool) == ["Arcane Signet"]

    assert card_state(tmp_path, weak) == (Status.REJECTED, "no longer makes the cut")
    assert card_state(tmp_path, strong)[0] is Status.OPEN


# Ten equal lists: the Signet in 9 and Jeska's Will in 1, so with three of ten Archidekt decks playing the
# Signet it is an idea of the meta and Jeska's Will is none.
def commander_data() -> MetaData:
    lists = [
        entry(
            1,
            40,
            16,
            [
                "Mind Stone",
                *(["Arcane Signet"] if i < 9 else []),
                *(["Jeska's Will"] if i < 1 else []),
            ],
        )
        for i in range(10)
    ]
    return meta_data(lists, decks_playing(3, 10))


@pytest.mark.parametrize(
    ("pooled", "profile"),
    [
        ((Origin.TAGGED, "Enchantments"), "version = 1\n"),
        ((Origin.TAGGED, "Enchantments"), "version = 1\n[ideas]\ntag_search = false\n"),
        ((Origin.ADJACENT, None), TAG_SEARCH),
        ((Origin.TAGGED, "Enchantments"), TAG_SEARCH),
    ],
    ids=[
        "tag search off by default",
        "tag search switched off",
        "no alike commander listed",
        "tag no longer on the deck",
    ],
)
def test_a_pooled_idea_whose_source_is_gone_is_judged_by_the_commanders_test_and_relabelled_when_it_passes(
    deck: Deck, db: CardDb, tmp_path: Path, pooled: tuple[Origin, str | None], profile: str
) -> None:
    origin, tag = pooled
    (tmp_path / "profile.toml").write_text(profile, encoding="utf-8")
    pool = OriginPool(3, 5)
    weak = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=origin, tag=tag, pool=pool)
    strong = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=origin, tag=tag, pool=pool)

    assert judge(tmp_path, deck, db, commander_data()) == ["Jeska's Will"]

    assert card_state(tmp_path, weak) == (Status.REJECTED, "no longer makes the cut")
    turned = read_board(tmp_path).find(weak)
    assert turned is not None
    assert turned.rejected_share is not None
    assert 0.0 < turned.rejected_share < 0.2
    kept = read_board(tmp_path).find(strong)
    assert kept is not None
    assert (kept.status, kept.source, kept.origin, kept.origin_tag, kept.origin_pool) == (
        Status.OPEN,
        Actor.CMDR,
        Origin.META,
        None,
        None,
    )
    assert kept.reason == LISTS_AND_DECKS.format(lists=9, decks=3)
    [activity] = [a for a in read_activity(tmp_path) if a.action == "relabelled"]
    assert (activity.actor, activity.card, activity.detail) == (Actor.CMDR, "Arcane Signet", "from meta")


def test_a_relabelled_pooled_idea_goes_to_the_source_that_plays_it_more(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text("version = 1\n", encoding="utf-8")
    signet = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.TAGGED, tag="Populate")
    data = meta_data(same_weight_lists("Arcane Signet", 3), decks_playing(9, 10))

    assert judge(tmp_path, deck, db, data) == []

    card = read_board(tmp_path).find(signet)
    assert card is not None
    assert (card.status, card.origin) == (Status.OPEN, Origin.DECKS)
    assert card.reason == LISTS_AND_DECKS.format(lists=3, decks=9)


def test_tagged_ideas_stay_with_the_pool_rule_while_the_tag_search_is_on(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(TAG_SEARCH, encoding="utf-8")
    # The pool plays the Will in 3 of 4 decks although few lists do; the Signet only in 1 of 4.
    will = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.TAGGED, tag="Dwarves")
    signet = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.TAGGED, tag="Dwarves")
    dwarves = tag_pool("Dwarves", ["Jeska's Will", "Arcane Signet"], ["Jeska's Will"], ["Jeska's Will"], [])

    assert judge(tmp_path, deck, db, commander_data(), tagged=[dwarves]) == ["Arcane Signet"]

    kept = read_board(tmp_path).find(will)
    assert kept is not None
    assert (kept.status, kept.origin, kept.origin_tag) == (Status.OPEN, Origin.TAGGED, "Dwarves")
    assert card_state(tmp_path, signet)[0] is Status.REJECTED


def test_a_tagged_idea_is_judged_by_its_pool_whatever_the_case_the_tag_is_spelled_in(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(TAG_SEARCH, encoding="utf-8")
    # Seeded under "dwarves"; the deck's tag, and so the pool's, now reads "Dwarves".
    will = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.TAGGED, tag="dwarves")
    signet = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.TAGGED, tag="dwarves")
    dwarves = tag_pool("Dwarves", ["Jeska's Will", "Arcane Signet"], ["Jeska's Will"], ["Jeska's Will"], [])

    assert judge(tmp_path, deck, db, commander_data(), tagged=[dwarves]) == ["Arcane Signet"]

    assert card_state(tmp_path, will)[0] is Status.OPEN
    assert card_state(tmp_path, signet)[0] is Status.REJECTED


def test_alike_ideas_stay_with_the_pool_rule_while_their_group_is_listed(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    will = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.ADJACENT)
    signet = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.ADJACENT)
    pool = [peer(1, ["Jeska's Will", "Arcane Signet"]), peer(2, ["Jeska's Will"]), peer(3, []), peer(4, [])]

    # The commander's lists play the Signet, not the Will; the pool says the opposite and decides.
    assert judge(tmp_path, deck, db, commander_data(), adjacent=pool) == ["Arcane Signet"]

    kept = read_board(tmp_path).find(will)
    assert kept is not None
    assert (kept.status, kept.origin) == (Status.OPEN, Origin.ADJACENT)
    assert card_state(tmp_path, signet)[0] is Status.REJECTED


def test_a_reconsidered_pooled_idea_is_left_alone_when_its_source_is_gone(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text("version = 1\n", encoding="utf-8")
    will = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.TAGGED, tag="Populate")
    signet = seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.TAGGED, tag="Populate")
    service = BoardService(tmp_path, deck, db, now=lambda: NOW)
    for card_id in (will, signet):
        service.decide(card_id, Status.REJECTED, Actor.YOU, note="no")
        service.decide(card_id, Status.OPEN, Actor.YOU)
    before = (tmp_path / "board.json").read_text(encoding="utf-8")

    assert judge(tmp_path, deck, db, commander_data()) == []

    assert (tmp_path / "board.json").read_text(encoding="utf-8") == before


def test_a_pooled_idea_whose_source_is_gone_is_left_alone_without_share_data(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text("version = 1\n", encoding="utf-8")
    seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.TAGGED, tag="Populate")
    seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.ADJACENT)
    before = (tmp_path / "board.json").read_text(encoding="utf-8")

    assert judge(tmp_path, deck, db, meta_data([])) == []

    assert (tmp_path / "board.json").read_text(encoding="utf-8") == before


def test_a_turned_down_compiled_idea_comes_back_once_its_share_rises_20_points(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    stored = StoredDeck(tmp_path, deck)
    jeska = seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.META)
    assert judge(tmp_path, deck, db, meta_data(same_weight_lists("Jeska's Will", 1))) == ["Jeska's Will"]

    # 2 of 10 is up 10 points on the 1 of 10 it was turned down at; 8 of 10 is up 70 and passes the test.
    compile_ideas(stored, meta_data(same_weight_lists("Jeska's Will", 2)), db, now=lambda: NOW)
    assert card_state(tmp_path, jeska)[0] is Status.REJECTED
    compile_ideas(stored, meta_data(same_weight_lists("Jeska's Will", 8)), db, now=lambda: NOW)
    assert card_state(tmp_path, jeska)[0] is Status.OPEN


def test_a_card_only_lower_lists_play_is_an_idea_with_the_counts_of_every_list_read(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    # Two top-cut lists lack Mind Stone, 24 lower ones play it: the idea test counts every list (ADR 0026).
    top = [entry(i, 40, 8, ["Jeska's Will"]) for i in (1, 2)]
    lower = [entry(10 + i, 40, 8, ["Mind Stone"]) for i in range(24)]
    data = meta_data([*top, *lower])
    reason = "in 24 of 26 Magda lists on TopDeck since 2026-08-16"

    [stone] = compile_ideas(StoredDeck(tmp_path, deck), data, db, now=lambda: NOW)[Origin.META]

    assert (stone.name, stone.reason) == ("Mind Stone", reason)
    (tmp_path / "old").mkdir()
    labels = labels_of(tmp_path / "old", deck, db, data, ("Mind Stone", Actor.ARCHIDEKT, None))
    assert labels == {"Mind Stone": Relabel(Origin.META, reason)}


@pytest.mark.parametrize(
    ("source", "origin", "added"),
    [
        (Actor.YOU, None, ["Jeska's Will"]),
        (Actor.CLAUDE, None, ["Jeska's Will"]),
        (Actor.CMDR, Origin.DECKS, ["Jeska's Will"]),
        (Actor.CMDR, Origin.META, []),
    ],
    ids=["yours", "claudes", "another source's", "cmdr's from the same source"],
)
def test_only_the_ideas_cmdr_compiled_from_a_source_fill_its_places(
    deck: Deck,
    db: CardDb,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: Actor,
    origin: Origin | None,
    added: list[str],
) -> None:
    monkeypatch.setattr(ideas_module, "MAX_PER_SOURCE", 1)
    seed(tmp_path, deck, db, "Mind Stone", source, origin=origin)
    data = meta_data(same_weight_lists("Jeska's Will", 8))

    found = compile_ideas(StoredDeck(tmp_path, deck), data, db, now=lambda: NOW)

    assert [c.name for c in found[Origin.META]] == added


GRACE_GOLEM = '[grace]\n"Battered Golem" = 4\n'


def graced_folders(tmp_path: Path, grace: str) -> tuple[Path, Path]:
    """A deck folder with no profile and one whose profile holds `grace`."""
    plain, graced = tmp_path / "plain", tmp_path / "graced"
    for folder in (plain, graced):
        folder.mkdir()
    (graced / "profile.toml").write_text(grace, encoding="utf-8")
    return plain, graced


def test_the_decks_grace_cards_decide_which_idea_a_source_keeps(
    deck: Deck, db: CardDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ideas_module, "MAX_PER_SOURCE", 1)
    # Ten equally weighted lists: Mind Stone in the first eight, Jeska's Will with the deck's Battered Golem
    # in the last seven.
    lists = [
        entry(
            2,
            40,
            8,
            [
                *(["Mind Stone"] if i <= 8 else []),
                *(["Jeska's Will", "Battered Golem"] if i >= 4 else []),
            ],
        )
        for i in range(1, 11)
    ]
    plain, graced = graced_folders(tmp_path, GRACE_GOLEM)
    # Plain, Mind Stone leads with 8/10 against 7/10. The Golem lists weigh 4: 28 of 31 for Jeska's Will,
    # 23 of 31 for Mind Stone.
    assert [
        c.name
        for c in compile_ideas(StoredDeck(plain, deck), meta_data(lists), db, now=lambda: NOW)[Origin.META]
    ] == ["Mind Stone"]
    added = compile_ideas(StoredDeck(graced, deck), meta_data(lists), db, now=lambda: NOW)
    assert [c.name for c in added[Origin.META]] == ["Jeska's Will"]


def test_ideas_isolate_automatically_and_respect_an_explicit_minimum(deck: Deck, tmp_path: Path) -> None:
    grace = GRACE_GOLEM + '"Sol Ring" = 2\n'
    automatic, explicit = graced_folders(tmp_path, grace + "\n[isolate]\ngrace_cards = 1\n")
    (automatic / "profile.toml").write_text(grace, encoding="utf-8")
    lists = [entry(2, 40, 8, ["Arcane Signet", "Battered Golem"]) for _ in range(5)]
    lists += [entry(2, 40, 8, ["Mind Stone"]) for _ in range(5)]
    data = meta_data(lists)
    warnings: list[str] = []
    build = deck_shares(StoredDeck(automatic, deck), data, now=lambda: NOW, warn=warnings.append)
    soft = build()
    assert build() is soft
    assert soft.isolation is not None
    assert (soft.isolation.minimum, soft.isolation.matched, soft.isolation.applied) == (2, 0, False)
    assert len(warnings) == 1
    assert "2+ grace cards matched only 0 of 10" in warnings[0]
    soft_stone = soft.of("Mind Stone")
    assert soft_stone is not None
    assert (soft_stone.share, soft_stone.count, soft_stone.total) == (pytest.approx(5 / 25), 5, 10)
    only = deck_shares(StoredDeck(explicit, deck), data, now=lambda: NOW)()
    assert only.isolation is not None
    assert (only.isolation.minimum, only.isolation.matched, only.isolation.read) == (1, 5, 10)
    assert only.isolation.applied
    only_stone = only.of("Mind Stone")
    assert only_stone is not None
    assert (only_stone.share, only_stone.count, only_stone.total) == (0.0, 0, 5)


def test_ideas_with_higher_lift_take_the_available_places(
    deck: Deck, db: CardDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ideas_module, "MAX_PER_SOURCE", 1)
    (tmp_path / "profile.toml").write_text(GRACE_GOLEM, encoding="utf-8")
    # Mind Stone is in every list. The Signet is in four of the five matching lists and no other lists.
    lists = [entry(2, 40, 8, ["Mind Stone", "Battered Golem", "Arcane Signet"]) for _ in range(4)]
    lists += [entry(2, 40, 8, ["Mind Stone", "Battered Golem"])]
    lists += [entry(2, 40, 8, ["Mind Stone"]) for _ in range(5)]
    added = compile_ideas(StoredDeck(tmp_path, deck), meta_data(lists), db, now=lambda: NOW)
    assert [card.name for card in added[Origin.META]] == ["Arcane Signet"]


def test_adjacent_and_tagged_pools_cannot_supply_ideas_outside_the_isolated_lists(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE + "tag_search = true\n" + GRACE_GOLEM, encoding="utf-8")
    lists = [entry(2, 40, 8, ["Arcane Signet", "Battered Golem"]) for _ in range(5)]
    adjacent = [peer(i, ["Mind Stone"]) for i in range(3)]
    tagged = tag_pool("Landfall", *([["Jeska's Will"]] * 3))
    added = compile_ideas(
        StoredDeck(tmp_path, deck), meta_data(lists), db, now=lambda: NOW, adjacent=adjacent, tagged=[tagged]
    )
    assert [card.name for card in added[Origin.META]] == ["Arcane Signet"]
    assert added[Origin.ADJACENT] == []
    assert added[Origin.TAGGED] == []


def test_rejudge_and_legacy_use_the_same_isolated_idea_test(deck: Deck, db: CardDb, tmp_path: Path) -> None:
    plain, graced = graced_folders(tmp_path, GRACE_GOLEM)
    lists = [entry(2, 40, 8, ["Arcane Signet", "Battered Golem", "Mind Stone"]) for _ in range(3)]
    lists += [entry(2, 40, 8, ["Arcane Signet", "Battered Golem"]) for _ in range(2)]
    lists += [entry(2, 40, 8, ["Mind Stone"]) for _ in range(10)]
    data = meta_data(lists)
    for folder in (plain, graced):
        seed(folder, deck, db, "Mind Stone", Actor.CMDR, origin=Origin.META)
        seed(folder, deck, db, "Arcane Signet", Actor.ARCHIDEKT)
    assert judge(graced, deck, db, data) == ["Mind Stone"]
    assert judge(plain, deck, db, data) == ["Arcane Signet"]
    relabelled = relabel_legacy_ideas(StoredDeck(graced, deck), data, db, now=lambda: NOW)
    assert [card.name for card in relabelled] == ["Arcane Signet"]


def test_isolation_rechecks_open_ideas_even_when_alike_decks_still_play_them(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE + GRACE_GOLEM, encoding="utf-8")
    seed(tmp_path, deck, db, "Mind Stone", Actor.CMDR, origin=Origin.ADJACENT)
    seed(tmp_path, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.ADJACENT)
    data = meta_data([entry(2, 40, 8, ["Arcane Signet", "Battered Golem"]) for _ in range(5)])
    alike = [peer(i, ["Mind Stone", "Arcane Signet"]) for i in range(5)]
    assert judge(tmp_path, deck, db, data, adjacent=alike) == ["Mind Stone"]
    kept = read_board(tmp_path).find("Arcane Signet")
    assert kept is not None
    assert kept.origin is Origin.META


def test_meta_ideas_stay_open_during_a_topdeck_outage(deck: Deck, db: CardDb, tmp_path: Path) -> None:
    (tmp_path / "profile.toml").write_text(GRACE_GOLEM, encoding="utf-8")
    meta = seed(tmp_path, deck, db, "Mind Stone", Actor.CMDR, origin=Origin.META)
    seed(tmp_path, deck, db, "Jeska's Will", Actor.CMDR, origin=Origin.DECKS)
    data = unavailable_lists(meta_data([], [peer(i, ["Battered Golem"]) for i in range(5)]))
    assert judge(tmp_path, deck, db, data) == ["Jeska's Will"]
    assert card_state(tmp_path, meta)[0] is Status.OPEN


def signet_lists() -> list[Entry]:
    """Ten equally weighted lists: the first three run the Signet with the deck's Battered Golem."""
    return [
        entry(2, 40, 8, ["Arcane Signet", "Battered Golem"] if i < 3 else ["Mind Stone"]) for i in range(10)
    ]


def test_rejudging_weighs_the_lists_by_the_decks_grace_cards(deck: Deck, db: CardDb, tmp_path: Path) -> None:
    plain, graced = graced_folders(tmp_path, '[grace]\n"Battered Golem" = 8\n')
    for folder in (plain, graced):
        seed(folder, deck, db, "Arcane Signet", Actor.CMDR, origin=Origin.META)
    # Plain, 3 of 10 lists is a lower bound of about 0.11. The Golem lists weigh 8: 24 of 31, about 0.35.
    assert judge(plain, deck, db, meta_data(signet_lists())) == ["Arcane Signet"]
    assert judge(graced, deck, db, meta_data(signet_lists())) == []


def test_relabelling_old_pick_ups_weighs_the_lists_by_the_decks_grace_cards(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    plain, graced = graced_folders(tmp_path, '[grace]\n"Battered Golem" = 8\n')
    for folder in (plain, graced):
        seed(folder, deck, db, "Arcane Signet", Actor.ARCHIDEKT)

    def relabelled(folder: Path) -> list[str]:
        found = relabel_legacy_ideas(StoredDeck(folder, deck), meta_data(signet_lists()), db, now=lambda: NOW)
        return [card.name for card in found]

    assert relabelled(plain) == []
    assert relabelled(graced) == ["Arcane Signet"]


def test_a_card_on_the_maybeboard_is_not_in_the_deck_so_it_can_be_an_idea(
    deck: Deck, db: CardDb, tmp_path: Path
) -> None:
    (tmp_path / "profile.toml").write_text(ALIKE, encoding="utf-8")
    # Every pooled deck plays High-Speed Hoverbike, which waits on this deck's Maybeboard, and Battered Golem,
    # which is in it.
    assert {c.name: c.in_deck for c in deck.cards}["High-Speed Hoverbike"] is False
    pool = [peer(i, ["High-Speed Hoverbike", "Battered Golem"]) for i in range(1, 5)]
    added = compile_ideas(StoredDeck(tmp_path, deck), meta_data([], []), db, now=lambda: NOW, adjacent=pool)
    assert [card.name for card in added[Origin.ADJACENT]] == ["High-Speed Hoverbike"]
    assert read_board(tmp_path).find("High-Speed Hoverbike") is not None
