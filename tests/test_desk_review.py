"""Review for an account other than TESTER: when the deck on Archidekt already holds the queued card, and
for a second swap after a saved one."""

import logging
from pathlib import Path
from typing import cast

import pytest

from commander.desk import Desk
from conftest import PASSWORD, FakeArchidekt, Json, card_entry, deck_page
from test_desk_account import Env

DECK = 10000001
USER = "arxitektonas"
BOARDSAVE_LOG = "commander.boardsave"


@pytest.fixture
def env(tmp_path: Path, raw_deck: Json, card_db_file: Path) -> Env:
    raw_deck["owner"] = {"id": 7, "username": USER}
    env = Env(tmp_path, raw_deck, card_db_file)
    env.fake = FakeArchidekt(USER)
    env.fake.put(raw_deck)
    return env


def signed_in(env: Env) -> Desk:
    """The tester's start: no account, then a sign-in whose first sync fills the account's folder."""
    desk = env.desk()
    assert str(desk.sign_in(USER, PASSWORD)["sync"]).count("Synced 1 deck") == 1
    return desk


def card_id(desk: Desk, name: str) -> str:
    cards = cast("list[Json]", desk.deck(DECK)["cards"])
    return str(next(c for c in cards if c["name"] == name)["id"])


def add_on_archidekt(fake: FakeArchidekt, name: str) -> None:
    fake.decks[DECK]["cards"].append(card_entry(7_000_000_001, name, ["Ramp"]))


def test_a_swap_whose_card_is_already_in_the_deck_on_archidekt_says_so_and_offers_to_mark_it(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    desk = signed_in(env)
    desk.propose(DECK, "Arcane Signet")
    add_on_archidekt(env.fake, "Arcane Signet")
    desk.decide(DECK, card_id(desk, "Arcane Signet"), "add", "Disruptor Flute", "")
    caplog.set_level(logging.INFO, logger=BOARDSAVE_LOG)

    preview = desk.preview(DECK)

    assert (preview["changes"], preview["problems"]) == ([], [])
    already = (
        "Arcane Signet: already in the deck on Archidekt, so its cut Disruptor Flute stays;"
        " saving marks it applied"
    )
    assert preview["skipped"] == [already]
    assert preview["done"] == ["Arcane Signet"]
    assert preview["nothingToSend"] == (
        "Nothing to send to Archidekt: the deck there already has Arcane Signet."
    )
    [record] = [r for r in caplog.records if r.name == BOARDSAVE_LOG]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == f"deck {DECK}: the preview sends nothing to Archidekt: {already}"

    saved = desk.commit(DECK, str(preview["stamp"]))
    assert (saved["saved"], saved["applied"]) == (False, ["Arcane Signet"])
    assert env.fake.card_writes() == []


def test_a_preview_with_changes_has_nothing_done_and_no_empty_reason(env: Env) -> None:
    desk = signed_in(env)
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, card_id(desk, "Arcane Signet"), "add", "Disruptor Flute", "")

    preview = desk.preview(DECK)

    assert [c["name"] for c in cast("list[Json]", preview["changes"])] == ["Disruptor Flute", "Arcane Signet"]
    assert (preview["done"], preview["nothingToSend"]) == ([], None)


def on_archidekt(fake: FakeArchidekt) -> set[str]:
    return {entry["card"]["oracleCard"]["name"] for entry in fake.decks[DECK]["cards"]}


# The tester's sequence: a swap saved, then a second swap; the second may cut the card the first added.
@pytest.mark.parametrize("cut", ["Battered Golem", "Arcane Signet"])
def test_a_second_swap_after_a_saved_one_is_reviewed_and_saved(env: Env, cut: str) -> None:
    desk = signed_in(env)
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, card_id(desk, "Arcane Signet"), "add", "Disruptor Flute", "")
    first = desk.commit(DECK, str(desk.preview(DECK)["stamp"]))
    assert (first["saved"], first["applied"]) == (True, ["Arcane Signet"])
    view = desk.deck(DECK)
    assert view["pending"] == 0
    assert "Arcane Signet" in cast("list[str]", view["deckCards"])
    assert "Disruptor Flute" not in cast("list[str]", view["deckCards"])
    desk.propose(DECK, "Lightning Bolt")
    desk.decide(DECK, card_id(desk, "Lightning Bolt"), "add", cut, "")
    assert desk.deck(DECK)["pending"] == 1

    preview = desk.preview(DECK)

    assert [(c["mark"], c["name"]) for c in cast("list[Json]", preview["changes"])] == [
        ("-", cut),
        ("+", "Lightning Bolt"),
    ]
    assert (preview["problems"], preview["skipped"], preview["done"]) == ([], [], [])
    assert preview["nothingToSend"] is None
    second = desk.commit(DECK, str(preview["stamp"]))
    assert (second["saved"], second["applied"]) == (True, ["Lightning Bolt"])
    assert "Lightning Bolt" in on_archidekt(env.fake)
    assert not {"Disruptor Flute", cut} & on_archidekt(env.fake)
    assert desk.deck(DECK)["pending"] == 0


def test_an_idea_the_synced_deck_holds_is_closed_and_cannot_be_queued(env: Env) -> None:
    desk = signed_in(env)
    desk.propose(DECK, "Arcane Signet")
    add_on_archidekt(env.fake, "Arcane Signet")
    env.fake.decks[DECK]["updatedAt"] = "2026-10-16T12:00:00.000000Z"
    desk.sync()

    signet = next(c for c in cast("list[Json]", desk.deck(DECK)["cards"]) if c["name"] == "Arcane Signet")
    answer = desk.decide(DECK, str(signet["id"]), "add", "Disruptor Flute", "")

    assert (signet["status"], signet["note"], signet["held"]) == ("applied", "already in the deck", True)
    assert answer == {"error": "Arcane Signet is already in the deck"}


def test_saving_a_deck_refreshes_considering_from_cached_peers(env: Env, raw_deck: Json) -> None:
    # Three peer decks of the same commander play Disruptor Flute; once the save cuts it, Considering picks
    # it up without needing a sync, and an open idea the live deck already holds is closed.
    peers: list[Json] = []
    for peer_id in (20001, 20002, 20003):
        peer = {
            **raw_deck,
            "id": peer_id,
            "owner": {"id": peer_id, "username": f"other{peer_id}"},
            "name": f"Peer {peer_id}",
            "cards": list(raw_deck["cards"]),
        }
        env.fake.put(peer)
        peers.append(
            {
                "id": peer_id,
                "name": peer["name"],
                "owner": peer["owner"],
                "updatedAt": "2026-10-14T12:00:00.000000Z",
                "viewCount": 500,
                "edhBracket": raw_deck["edhBracket"],
                "deckFormat": 3,
                "size": 100,
                "private": False,
                "unlisted": False,
                "theorycrafted": False,
            }
        )
    env.fake.peer_page = deck_page(peers)
    desk = signed_in(env)
    desk.propose(DECK, "Arcane Signet")
    desk.propose(DECK, "Lightning Bolt")
    add_on_archidekt(env.fake, "Lightning Bolt")
    desk.decide(DECK, card_id(desk, "Arcane Signet"), "add", "Disruptor Flute", "")

    saved = desk.commit(DECK, str(desk.preview(DECK)["stamp"]))

    assert (saved["saved"], saved["applied"]) == (True, ["Arcane Signet"])
    cards = {str(c["name"]): c for c in cast("list[Json]", desk.deck(DECK)["cards"])}
    assert cards["Disruptor Flute"]["status"] == "open"
    assert cards["Disruptor Flute"]["origin"] == "archidekt decks"
    assert (cards["Lightning Bolt"]["status"], cards["Lightning Bolt"]["note"]) == (
        "applied",
        "already in the deck",
    )


def test_saving_a_deck_preserves_estimated_bracket_for_cached_peers(env: Env, raw_deck: Json) -> None:
    # When Archidekt has no manual bracket, sync caches peer pools under the Spellbook estimate; saving
    # changes the card list (invalidating the estimate cache key) and must still reuse that bracket.
    raw_deck["edhBracket"] = None
    env.fake.put(raw_deck)
    peers: list[Json] = []
    for peer_id in (20011, 20012, 20013):
        peer = {
            **raw_deck,
            "id": peer_id,
            "owner": {"id": peer_id, "username": f"other{peer_id}"},
            "name": f"Peer {peer_id}",
            "edhBracket": 5,
            "cards": list(raw_deck["cards"]),
        }
        env.fake.put(peer)
        peers.append(
            {
                "id": peer_id,
                "name": peer["name"],
                "owner": peer["owner"],
                "updatedAt": "2026-10-14T12:00:00.000000Z",
                "viewCount": 500,
                "edhBracket": 5,
                "deckFormat": 3,
                "size": 100,
                "private": False,
                "unlisted": False,
                "theorycrafted": False,
            }
        )
    env.fake.peer_page = deck_page(peers)
    desk = signed_in(env)
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, card_id(desk, "Arcane Signet"), "add", "Disruptor Flute", "")

    saved = desk.commit(DECK, str(desk.preview(DECK)["stamp"]))

    assert (saved["saved"], saved["applied"]) == (True, ["Arcane Signet"])
    cards = {str(c["name"]): c for c in cast("list[Json]", desk.deck(DECK)["cards"])}
    assert cards["Disruptor Flute"]["status"] == "open"
    assert cards["Disruptor Flute"]["origin"] == "archidekt decks"
