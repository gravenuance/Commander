"""The desktop app's bridge, called as the page calls it, against the fake Archidekt."""

import copy
import json
import logging
import os
import re
import shutil
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from commander import apply as apply_module
from commander import desk as desk_module
from commander import syncrun
from commander import targets as targets_module
from commander.app import desk_settings, page_html
from commander.apply import Resolution
from commander.archidekt import parse_deck
from commander.board import (
    ACTIVITY_FILE,
    Activity,
    Actor,
    BoardService,
    Origin,
    OriginPool,
    Status,
    activity_json,
    read_board,
)
from commander.boardsave import BoardSave
from commander.bracket import CACHE_FOLDER as SPELLBOOK_CACHE_FOLDER
from commander.carddb import CARD_DB_FILE, CardDb
from commander.config import MetaSettings
from commander.desk import Desk, DeskSettings
from commander.ideas import compile_ideas
from commander.landswap import ManaGuard
from commander.metadata import CACHE_FOLDER, gather_for, meta_sources
from commander.net import Pacer
from commander.scryfall import CardRefresh
from commander.spellbook import BracketEstimate, BracketTag
from commander.store import StoredDeck, Workspace
from commander.syncrun import CardState, CardStatus, FetchState, SyncOutcome
from commander.topdeck import NO_KEY_MESSAGE
from commander.viewscore import ViewScores
from conftest import (
    PASSWORD,
    REFRESH_TOKEN,
    TOPDECK_SERVICE,
    FakeArchidekt,
    Json,
    MemoryKeyring,
    MemoryTokenStore,
    card_entry,
    deck_page,
    topdeck_event,
    upcoming,
)
from test_cli_apply import run
from test_cli_meta import MAGDA, PEER_ID, kinnan_events, magda_events, peer_row
from test_cli_meta import meta as cli_meta
from test_ideas import ALIKE, tag_pool
from test_manabase import HEATH, ISLAND, LEADER, PLAINS, WRATH, by_name, deck_of
from test_meta import meta_data, peer
from test_syncrun import DOWNLOADED, StubbedReads, stub_meta

NOW = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
DECK = 10000001
# How long a test waits for another thread before it fails rather than hangs.
WAIT_SECONDS = 30


@pytest.fixture
def fake(raw_deck: Json) -> FakeArchidekt:
    archidekt = FakeArchidekt()
    archidekt.put(raw_deck)
    return archidekt


@pytest.fixture
def settings(tmp_path: Path, card_db_file: Path, fake: FakeArchidekt) -> DeskSettings:
    cache = tmp_path / "cache"
    cache.mkdir()
    shutil.copy(card_db_file, cache / CARD_DB_FILE)
    assert (
        run(["sync", "--no-cards", "--no-ideas", "--workspace", str(tmp_path / "decks")], tmp_path, fake).code
        == 0
    )
    fake.requests.clear()
    return DeskSettings(tmp_path / "decks", cache / CARD_DB_FILE, "TESTER")


def make_desk(settings: DeskSettings, fake: FakeArchidekt, *, signed_in: bool = True) -> Desk:
    tokens = MemoryTokenStore({"tester": REFRESH_TOKEN} if signed_in else {})
    return Desk(
        settings,
        client_factory=fake.client,
        token_store=tokens,
        now=lambda: NOW,
        pacer_factory=lambda _: Pacer(0),
    )


@pytest.fixture
def desk(settings: DeskSettings, fake: FakeArchidekt) -> Desk:
    return make_desk(settings, fake)


def counting_desk(settings: DeskSettings, fake: FakeArchidekt) -> tuple[Desk, list[object]]:
    """A desk and the list that gets an item for each HTTP client it builds."""
    builds: list[object] = []

    def counting() -> httpx.Client:
        builds.append(object())
        return fake.client()

    desk = Desk(
        settings,
        client_factory=counting,
        token_store=MemoryTokenStore({"tester": REFRESH_TOKEN}),
        now=lambda: NOW,
        pacer_factory=lambda _: Pacer(0),
    )
    return desk, builds


def fetch_meta(settings: DeskSettings, fake: FakeArchidekt) -> None:
    """Fill the meta cache and the board's ideas as a sync does, which the desk's panel only reads."""
    result = cli_meta(settings.workspace.parent, fake, "magda", "--to-board")
    assert result.code == 0, result.err


def save(
    desk: Desk,
    adjacent: list[list[str]],
    ignore: list[str],
    *,
    tag_search: bool,
    grace: Sequence[tuple[str, object]] = (),
    isolate: object = None,
) -> Json:
    return desk.save_settings(
        DECK,
        adjacent,
        ignore,
        tag_search,
        [{"name": name, "factor": factor} for name, factor in grace],
        isolate,
    )


def items(answer: Json, key: str) -> list[Json]:
    return cast("list[Json]", answer[key])


def names(answer: Json, key: str) -> list[str]:
    return cast("list[str]", answer[key])


def reviewed(desk: Desk) -> str:
    """The board stamp a preview hands back, which a save must present."""
    return str(desk.preview(DECK)["stamp"])


def first_card_id(desk: Desk) -> str:
    return str(items(desk.deck(DECK), "cards")[0]["id"])


WEB = Path(str(resources.files("commander") / "web"))
# What would turn board text into markup.
MARKUP_WRITERS = (".innerHTML", ".outerHTML", "insertAdjacentHTML", "document.write")


def test_page_inlines_its_stylesheet_and_scripts() -> None:
    html = page_html()
    assert "/*APP_CSS*/" not in html
    assert "<script src=" not in html
    assert "--accent:" in html
    assert 'addEventListener("pywebviewready"' in html
    assert "Content-Security-Policy" in html
    # The page builds nodes from text only, so board text can never become markup.
    assert ".innerHTML" not in html


def test_the_page_allows_string_evaluation_only_for_the_backends_that_need_it() -> None:
    strict = page_html()
    qt = page_html("qt")
    assert "default-src 'none'; img-src https://cards.scryfall.io; style-src 'unsafe-inline'; " in strict
    assert "script-src 'unsafe-inline'\"" in strict
    assert "unsafe-eval" not in strict
    assert "script-src 'unsafe-inline' 'unsafe-eval'\"" in qt
    assert qt.replace(" 'unsafe-eval'", "") == strict
    assert page_html("edgechromium") == strict


def test_every_script_file_is_inlined_into_the_page() -> None:
    html = page_html()
    scripts = sorted(WEB.glob("*.js"))
    assert len(scripts) > 1
    for script in scripts:
        assert script.read_text(encoding="utf-8") in html, script.name


def test_every_sync_button_has_a_note_that_says_why_it_is_off_and_the_meta_has_no_refresh() -> None:
    html = page_html()
    for button, note in (("sync-decks", "sync-status"), ("no-decks-sync", "no-decks-note")):
        assert f'id="{button}"' in html
        assert f'aria-describedby="{note}"' in html
        assert f'id="{note}"' in html
    assert "meta-refresh" not in html
    assert "Update from Archidekt" not in html


def test_the_review_dialog_has_an_alert_line_that_a_refusal_fills_as_text() -> None:
    review = page_html().split('<dialog id="review-dialog"', 1)[1].split("</dialog>", 1)[0]
    assert '<p id="review-error" class="field-error" role="alert" hidden></p>' in review
    script = (WEB / "review.js").read_text(encoding="utf-8")
    assert 'const problem = $("review-error");' in script
    assert "problem.textContent = error instanceof Error ? error.message : String(error);" in script
    assert "problem.hidden = false;" in script


def test_the_signed_out_page_has_an_empty_state_with_a_sign_in_button() -> None:
    html = page_html()
    empty = html.split('<div id="signed-out" class="state" hidden>', 1)[1].split("</div>", 1)[0]
    assert 'class="state-icon" aria-hidden="true"' in empty
    assert "<span>Sign in to see your decks</span>" in empty
    assert '<button id="signed-out-sign-in" class="button primary" type="button">Sign in</button>' in empty


def test_the_sign_in_dialog_blurs_and_dims_the_app_behind_it_with_tokens_for_both_themes() -> None:
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert "#signin-dialog::backdrop {" in css
    assert "backdrop-filter: blur(var(--signin-blur));" in css
    assert "@media (prefers-reduced-transparency: reduce)" in css
    light, dark = css.split("@media (prefers-color-scheme: dark)", 1)
    for token in ("--signin-dim:", "--signin-dim-solid:", "--signin-blur:"):
        assert token in light
    for token in ("--signin-dim:", "--signin-dim-solid:"):
        assert token in dark.split("* { box-sizing", 1)[0]


@pytest.mark.parametrize("script", sorted(WEB.glob("*.js")), ids=lambda path: path.name)
def test_no_script_writes_markup(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    assert [writer for writer in MARKUP_WRITERS if writer in text] == []


def test_decks_are_listed_by_commander_short_name(desk: Desk) -> None:
    assert desk.decks() == {
        "decks": [{"id": DECK, "short": "Magda", "name": "Sample, deck..", "queued": 0, "open": 0}]
    }


def count_calls(monkeypatch: pytest.MonkeyPatch, owner: object, *names: str) -> Counter[str]:
    """Count the calls to the owner's functions or methods of these names, which still run."""
    calls = Counter[str]()
    for name in names:
        original = getattr(owner, name)

        def counted(*args: Any, _name: str = name, _original: Any = original, **kwargs: Any) -> Any:  # noqa: ANN401
            calls[_name] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(owner, name, counted)
    return calls


def test_an_unchanged_deck_is_not_read_again_for_the_list(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.propose(DECK, "Lightning Bolt")
    first = desk.decks()
    calls = count_calls(monkeypatch, desk_module, "read_board", "held_keys")

    assert desk.decks() == first
    assert sum(calls.values()) == 0


def test_the_list_follows_a_deck_changed_by_a_proposal_a_save_or_new_card_data(
    desk: Desk, settings: DeskSettings
) -> None:
    assert items(desk.decks(), "decks")[0]["queued"] == 0
    desk.propose(DECK, "Lightning Bolt")
    assert [(r["queued"], r["open"]) for r in items(desk.decks(), "decks")] == [(0, 1)]
    desk.decide(DECK, first_card_id(desk), "add", "Disruptor Flute", "")
    assert [(r["queued"], r["open"]) for r in items(desk.decks(), "decks")] == [(1, 0)]
    # The deck on disk gets the Bolt, as a save puts it there: the card is no idea any more.
    workspace = Workspace(settings.workspace)
    saved = workspace.load(DECK)
    assert saved is not None
    bolt = replace(saved.main_cards[0], name="Lightning Bolt", categories=("Ramp",), entry_id=1)
    workspace.save(replace(saved, name="Renamed", cards=(*saved.cards, bolt)))

    [row] = items(desk.decks(), "decks")

    assert (row["name"], row["queued"]) == ("Renamed", 1)


def test_a_deck_view_asks_the_card_data_the_same_times_for_few_or_many_board_cards(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("Lightning Bolt", "Arcane Signet"):
        desk.propose(DECK, name)
    desk.deck(DECK)  # fills what the desk keeps between views, such as the cut rules
    calls = count_calls(
        monkeypatch, CardDb, "cards", "card_text", "card_texts", "printings_of", "printings_for"
    )
    desk.deck(DECK)
    few = sum(calls.values())
    for name in ("Chaos Warp", "Mind Stone", "Jeska's Will", "Splinter Twin"):
        desk.propose(DECK, name)
    calls.clear()

    desk.deck(DECK)

    assert few > 0
    assert sum(calls.values()) == few


def test_the_cut_rules_are_kept_between_views_until_the_card_data_is_replaced(
    desk: Desk, settings: DeskSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.propose(DECK, "Lightning Bolt")
    desk.deck(DECK)
    calls = count_calls(monkeypatch, desk_module, "deck_cut_rules")

    desk.deck(DECK)
    assert calls["deck_cut_rules"] == 0

    # A sync that rebuilds the card database leaves a new file behind.
    rebuilt = settings.card_db.stat().st_mtime_ns + 1_000_000_000
    os.utime(settings.card_db, ns=(rebuilt, rebuilt))
    desk.deck(DECK)
    assert calls["deck_cut_rules"] == 1

    desk.deck(DECK)
    assert calls["deck_cut_rules"] == 1


def test_the_cut_rules_take_the_decks_share_table_the_view_works_out_instead_of_a_second_one(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk_calls = count_calls(monkeypatch, desk_module, "weighted_shares")
    rules_calls = count_calls(monkeypatch, targets_module, "weighted_shares")

    desk.deck(DECK)

    assert desk_calls["weighted_shares"] == 1
    assert rules_calls["weighted_shares"] == 0


def test_the_cut_rules_get_the_decks_cached_estimate_and_are_rebuilt_when_it_changes(
    desk: Desk, settings: DeskSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    estimate = BracketEstimate(BracketTag.RUTHLESS, ())
    given: list[BracketEstimate | None] = []
    rules_for = desk_module.deck_cut_rules

    def spy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        given.append(kwargs.get("estimate"))
        return rules_for(*args, **kwargs)

    def cached(*_args: Any, **_kwargs: Any) -> BracketEstimate:  # noqa: ANN401
        return estimate

    monkeypatch.setattr(desk_module, "deck_cut_rules", spy)
    monkeypatch.setattr(desk_module, "cached_estimate", cached)
    desk.propose(DECK, "Lightning Bolt")
    desk.deck(DECK)
    assert given == [estimate]

    desk.deck(DECK)
    assert len(given) == 1

    # A sync that estimates the deck again leaves its file behind.
    folder = settings.cache / "spellbook"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{DECK}.json").write_text("{}", encoding="utf-8")
    desk.deck(DECK)
    assert len(given) == 2


def test_a_deck_with_a_damaged_board_lists_with_an_error_and_the_others_still_load(
    desk: Desk, settings: DeskSettings
) -> None:
    first = settings.workspace / "10000001-sample-deck"
    second = settings.workspace / "10004640-second"
    shutil.copytree(first, second)
    snapshot = json.loads((second / "deck.json").read_text(encoding="utf-8"))
    snapshot["id"] = 10004640
    snapshot["name"] = "Zeta"
    (second / "deck.json").write_text(json.dumps(snapshot), encoding="utf-8")
    (first / "board.json").write_text("{not json", encoding="utf-8")
    listed = items(desk.decks(), "decks")
    assert [row["id"] for row in listed] == [10000001, 10004640]
    assert "board.json" in str(listed[0]["error"])
    assert listed[0]["name"] == "Sample, deck.."
    assert "error" not in listed[1]
    assert (listed[1]["name"], listed[1]["queued"]) == ("Zeta", 0)


def test_a_proposed_card_shows_with_its_card_facts(desk: Desk) -> None:
    assert "card" in desk.propose(DECK, "lightning bolt")
    view = desk.deck(DECK)
    [card] = items(view, "cards")
    assert (card["name"], card["manaCost"], card["status"], card["source"]) == (
        "Lightning Bolt",
        "{R}",
        "open",
        "you",
    )
    assert card["text"] == "Lightning Bolt deals 3 damage to any target."
    assert re.fullmatch(
        r"https://cards\.scryfall\.io/normal/front/[0-9a-f]/[0-9a-f]/[0-9a-f-]{36}\.jpg", str(card["image"])
    )
    assert "Magda, Brazen Outlaw" not in names(view, "deckCards")
    assert "Battered Golem" in names(view, "deckCards")
    assert [e["action"] for e in items(view, "activity")] == ["proposed (considering)"]


def test_a_deck_view_reads_only_the_newest_activity_lines_it_shows(
    desk: Desk, settings: DeskSettings, caplog: pytest.LogCaptureFixture
) -> None:
    folder = Workspace(settings.workspace).folder_for(DECK)
    assert folder is not None
    noted = [
        Activity(f"2026-10-15T12:{n // 60:02d}:{n % 60:02d}+00:00", Actor.YOU, "noted", None, f"line {n}")
        for n in range(100)
    ]
    # 140 damaged lines before the 100 good ones: reading the whole log would warn about each of them.
    lines = ["{damaged\n"] * 140 + [json.dumps(activity_json(entry)) + "\n" for entry in noted]
    (folder / ACTIVITY_FILE).write_text("".join(lines), encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="commander.board"):
        shown = items(desk.deck(DECK), "activity")

    assert [e["detail"] for e in shown] == [f"line {n}" for n in range(99, 39, -1)]
    assert caplog.records == []


def test_the_view_flags_the_cards_the_main_deck_holds_and_not_those_in_the_maybeboard(
    desk: Desk, settings: DeskSettings
) -> None:
    workspace = Workspace(settings.workspace)
    saved = workspace.load(DECK)
    folder = workspace.folder_for(DECK)
    assert saved is not None
    assert folder is not None
    # Proposed while the deck lacked the Golem, which a save or Archidekt put in since.
    earlier = replace(saved, cards=tuple(c for c in saved.cards if c.name != "Battered Golem"))
    with CardDb(settings.card_db) as db:
        BoardService(folder, earlier, db, now=lambda: NOW).propose("Battered Golem", Actor.YOU)
    for name in ("Lightning Bolt", "High-Speed Hoverbike"):
        desk.propose(DECK, name)

    held = {str(c["name"]): c["held"] for c in items(desk.deck(DECK), "cards")}

    assert held == {"Battered Golem": True, "Lightning Bolt": False, "High-Speed Hoverbike": False}


def test_a_card_a_save_just_put_in_the_deck_is_flagged_held_before_any_sync(
    desk: Desk, settings: DeskSettings
) -> None:
    desk.propose(DECK, "Lightning Bolt")
    assert [c["held"] for c in items(desk.deck(DECK), "cards")] == [False]
    workspace = Workspace(settings.workspace)
    saved = workspace.load(DECK)
    assert saved is not None
    bolt = replace(saved.main_cards[0], name="Lightning Bolt", categories=("Ramp",), entry_id=1)
    workspace.save(replace(saved, cards=(*saved.cards, bolt)))

    [card] = items(desk.deck(DECK), "cards")

    assert card["held"] is True
    assert items(desk.decks(), "decks")[0]["open"] == 0


def test_decisions_and_removal_round_trip(desk: Desk) -> None:
    desk.propose(DECK, "Arcane Signet")
    card_id = first_card_id(desk)
    decided = desk.decide(DECK, card_id, "add", "Disruptor Flute", "")
    assert cast("Json", decided["card"])["choice"] == "Disruptor Flute"
    assert items(desk.decks(), "decks")[0]["queued"] == 1
    assert desk.decide(DECK, card_id, "maybe") == {"error": "unknown decision 'maybe'"}
    assert desk.remove(DECK, card_id) == {"ok": True}
    assert desk.deck(DECK)["cards"] == []


def test_a_card_turned_down_keeps_its_reason_for_the_rejected_list(desk: Desk) -> None:
    desk.propose(DECK, "Arcane Signet")
    card_id = first_card_id(desk)
    desk.decide(DECK, card_id, "reject", None, "rejected in design: no rocks")
    card = items(desk.deck(DECK), "cards")[0]
    assert (card["status"], card["note"]) == ("rejected", "rejected in design: no rocks")
    desk.decide(DECK, card_id, "reopen", None, "")
    assert items(desk.deck(DECK), "cards")[0]["status"] == "open"


def reject_signet(desk: Desk, deck_id: int = DECK) -> None:
    """Arcane Signet turned down for a reason, and Chaos Warp left open, on the deck's board."""
    desk.propose(deck_id, "Arcane Signet")
    desk.propose(deck_id, "Chaos Warp")
    desk.decide(deck_id, str(items(desk.deck(deck_id), "cards")[0]["id"]), "reject", None, "no rocks")


def stub_card_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sync's card data check answers with a fresh download instead of asking Scryfall."""

    def download(*_: object, **__: object) -> CardRefresh:
        return DOWNLOADED

    monkeypatch.setattr(syncrun, "refresh_card_db", download)


def test_clearing_the_turned_down_list_removes_those_cards_alone_logs_it_and_starts_a_sync_of_the_deck(
    settings: DeskSettings, fake: FakeArchidekt, caplog: pytest.LogCaptureFixture
) -> None:
    desk, pending = deferred_desk(settings, fake)
    reject_signet(desk)
    caplog.set_level(logging.INFO, logger="commander.desk")

    assert desk.clear_rejected(DECK) == {"cleared": 1, "sync": "started"}

    assert [c["name"] for c in items(desk.deck(DECK), "cards")] == ["Chaos Warp"]
    assert any("cleared 1 turned-down cards from deck" in r.getMessage() for r in caplog.records)
    assert any("sync started for TESTER (clear of deck 10000001)" in r.getMessage() for r in caplog.records)
    assert len(pending) == 1
    status = desk.sync_status()
    assert (status["running"], status["progress"]) == (True, "Syncing Magda")


def test_clearing_a_list_with_no_turned_down_cards_starts_no_sync(
    settings: DeskSettings, fake: FakeArchidekt
) -> None:
    desk, pending = deferred_desk(settings, fake)
    desk.propose(DECK, "Chaos Warp")

    assert desk.clear_rejected(DECK) == {"cleared": 0, "sync": "none"}

    assert pending == []
    assert desk.sync_status()["running"] is False


def test_clearing_the_list_without_an_account_clears_it_and_starts_no_sync(
    settings: DeskSettings, fake: FakeArchidekt
) -> None:
    desk, pending = deferred_desk(replace(settings, user=None), fake)
    reject_signet(desk)

    assert desk.clear_rejected(DECK) == {"cleared": 1, "sync": "none"}

    assert pending == []


def test_the_sync_after_a_clear_reads_and_reports_that_deck_alone(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    reject_signet(desk)
    fetching: list[object] = []
    reads = stub_meta(monkeypatch, lambda _: fetching.append(desk.sync_status()["decks"]))
    stub_card_download(monkeypatch)

    assert desk.clear_rejected(DECK) == {"cleared": 1, "sync": "started"}
    [start] = pending
    start()

    assert reads.gathered == [DECK]
    assert fetching == [{str(DECK): "fetching"}]
    status = desk.sync_status()
    assert (status["failed"], status["summary"], status["decks"]) == (False, "Synced 1 deck, 0 changed.", {})


def clear_while_reading(
    desk: Desk, answers: list[Json], clears: dict[int, Sequence[int]]
) -> Callable[[int], None]:
    """Clears the listed decks' turned-down cards, once, as the read of the first deck begins. A deck's read
    is under way only once the pull is over, so the decks take writes again."""

    def clear(read_deck: int) -> None:
        answers.extend(desk.clear_rejected(deck_id) for deck_id in clears.pop(read_deck, ()))

    return clear


def test_clearing_the_list_during_a_full_sync_queues_the_deck_for_a_sync_of_it_alone_when_that_ends(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, pending = deferred_desk(settings, fake)
    reject_signet(desk)
    answers: list[Json] = []
    reads = stub_meta(monkeypatch, clear_while_reading(desk, answers, {DECK: [DECK]}))
    stub_card_download(monkeypatch)

    desk.sync()
    pending[0]()

    assert answers == [{"cleared": 1, "sync": "queued"}]
    assert len(pending) == 2
    status = desk.sync_status()
    assert (status["running"], status["progress"], status["summary"]) == (True, "Syncing Magda", None)
    pending[1]()
    assert reads.gathered == [DECK, DECK]
    status = desk.sync_status()
    # The full sync went well, so its summary gives way to the one it handed over to.
    assert (status["failed"], status["summary"]) == (False, "Synced 1 deck, 0 changed.")
    assert status["running"] is False
    assert len(pending) == 2


def test_clearing_another_deck_during_a_one_deck_sync_syncs_that_deck_when_the_sync_ends(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    reject_signet(desk, 20001)
    reject_signet(desk, 20002)
    answers: list[Json] = []
    reads = stub_meta(monkeypatch, clear_while_reading(desk, answers, {20001: [20002]}))
    stub_card_download(monkeypatch)

    assert desk.clear_rejected(20001) == {"cleared": 1, "sync": "started"}
    pending[0]()

    assert answers == [{"cleared": 1, "sync": "queued"}]
    assert reads.gathered == [20001]
    assert len(pending) == 2
    assert desk.sync_status()["running"] is True
    pending[1]()
    assert reads.gathered == [20001, 20002]
    assert desk.sync_status()["running"] is False
    assert len(pending) == 2


def test_decks_cleared_during_a_sync_are_synced_together_by_one_sync(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    for deck_id in (20001, 20002, 20003):
        reject_signet(desk, deck_id)
    answers: list[Json] = []
    reads = stub_meta(monkeypatch, clear_while_reading(desk, answers, {20001: [20002, 20003]}))
    stub_card_download(monkeypatch)

    desk.clear_rejected(20001)
    pending[0]()

    assert answers == [{"cleared": 1, "sync": "queued"}] * 2
    assert len(pending) == 2
    assert desk.sync_status()["progress"] == "Syncing 2 decks"
    pending[1]()
    assert reads.gathered[0] == 20001
    assert sorted(reads.gathered[1:]) == [20002, 20003]
    assert len(pending) == 2
    assert desk.sync_status()["summary"] == "Synced 2 decks, 0 changed."


def test_a_deck_queued_for_a_sync_is_not_synced_again_by_the_sync_after_it(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    for deck_id in (20001, 20002, 20003):
        reject_signet(desk, deck_id)
    answers: list[Json] = []
    reads = stub_meta(monkeypatch, clear_while_reading(desk, answers, {20001: [20002], 20002: [20003]}))
    stub_card_download(monkeypatch)

    desk.clear_rejected(20001)
    pending[0]()
    pending[1]()
    pending[2]()

    assert [answer["sync"] for answer in answers] == ["queued", "queued"]
    assert reads.gathered == [20001, 20002, 20003]
    assert len(pending) == 3


def test_a_failed_sync_still_hands_over_to_the_sync_of_the_decks_cleared_meanwhile(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    reject_signet(desk, 20001)
    reject_signet(desk, 20002)
    answers: list[Json] = []
    reads = stub_meta(monkeypatch, clear_while_reading(desk, answers, {20001: [20002]}))
    stub_card_download(monkeypatch)
    real_run_sync: Callable[..., SyncOutcome] = desk_module.run_sync
    failures = [True]

    def run_sync(*args: object, **kwargs: object) -> SyncOutcome:
        outcome = real_run_sync(*args, **kwargs)
        if failures:
            failures.pop()
            raise desk_module.NetworkError("Archidekt answered HTTP 429")
        return outcome

    monkeypatch.setattr(desk_module, "run_sync", run_sync)

    desk.clear_rejected(20001)
    pending[0]()

    assert answers == [{"cleared": 1, "sync": "queued"}]
    assert len(pending) == 2
    assert desk.sync_status()["running"] is True
    pending[1]()
    assert reads.gathered == [20001, 20002]
    status = desk.sync_status()
    # The failure of the first still shows once the second has worked.
    assert (status["running"], status["failed"]) == (False, True)
    assert str(status["summary"]).startswith("Sync failed: Archidekt answered HTTP 429 Then: Synced 1 deck")


def test_a_sync_ending_during_a_write_hands_over_only_once_the_write_ends(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    reject_signet(desk, 20001)
    reject_signet(desk, 20002)
    open_card = str(cast("Json", desk.propose(20003, "Chaos Warp")["card"])["id"])
    answers: list[Json] = []
    clear = clear_while_reading(desk, answers, {20001: [20002]})
    write = HeldWrite(desk, monkeypatch, 20003, open_card)

    def read_begins(read_deck: int) -> None:
        # While 20001 is read, 20002 is cleared and a removal from 20003 starts and holds on.
        clear(read_deck)
        write.start()

    stub_meta(monkeypatch, read_begins)
    stub_card_download(monkeypatch)

    desk.clear_rejected(20001)
    pending[0]()

    assert answers == [{"cleared": 1, "sync": "queued"}]
    # The sync of 20001 ended while the removal ran: no sync starts beside a write.
    assert len(pending) == 1
    assert desk.sync_status()["running"] is False
    write.finish()
    assert len(pending) == 2
    status = desk.sync_status()
    # The extra decks share the fixture deck's commander, so its short name.
    assert (status["running"], status["progress"]) == (True, "Syncing Magda")


class HeldWrite:
    """A removal of a board card on its own thread, held open inside its write until `finish`."""

    def __init__(self, desk: Desk, monkeypatch: pytest.MonkeyPatch, deck_id: int, card_id: str) -> None:
        self._entered, self._release = threading.Event(), threading.Event()
        self.answers: list[Json] = []
        self._thread = threading.Thread(target=lambda: self.answers.append(desk.remove(deck_id, card_id)))
        real_remove = BoardService.remove

        def remove(service: BoardService, key: str, actor: Actor) -> None:
            self._entered.set()
            assert self._release.wait(WAIT_SECONDS)
            real_remove(service, key, actor)

        monkeypatch.setattr(BoardService, "remove", remove)

    def start(self) -> None:
        self._thread.start()
        assert self._entered.wait(WAIT_SECONDS)

    def finish(self) -> None:
        self._release.set()
        self._thread.join(WAIT_SECONDS)
        assert self.answers == [{"ok": True}]


def test_clearing_a_deck_while_a_write_to_another_runs_queues_its_sync_until_the_write_ends(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    reject_signet(desk, 20001)
    open_card = str(cast("Json", desk.propose(20003, "Chaos Warp")["card"])["id"])
    write = HeldWrite(desk, monkeypatch, 20003, open_card)

    write.start()
    assert desk.clear_rejected(20001) == {"cleared": 1, "sync": "queued"}

    assert pending == []
    write.finish()
    assert len(pending) == 1
    status = desk.sync_status()
    assert (status["running"], status["progress"]) == (True, "Syncing Magda")


def test_a_sync_queued_behind_a_write_alone_takes_on_no_earlier_failure(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    reject_signet(desk, 20001)
    open_card = str(cast("Json", desk.propose(20003, "Chaos Warp")["card"])["id"])
    stub_meta(monkeypatch)
    stub_card_download(monkeypatch)
    real_run_sync: Callable[..., SyncOutcome] = desk_module.run_sync
    failures = [True]

    def run_sync(*args: object, **kwargs: object) -> SyncOutcome:
        outcome = real_run_sync(*args, **kwargs)
        if failures:
            failures.pop()
            raise desk_module.NetworkError("Archidekt answered HTTP 429")
        return outcome

    monkeypatch.setattr(desk_module, "run_sync", run_sync)
    desk.sync()
    pending[0]()
    assert desk.sync_status()["failed"] is True
    write = HeldWrite(desk, monkeypatch, 20003, open_card)

    write.start()
    assert desk.clear_rejected(20001)["sync"] == "queued"
    write.finish()
    pending[1]()

    status = desk.sync_status()
    # The failure came before the queue formed, so the queued sync answers for itself alone.
    assert (status["running"], status["failed"], status["summary"]) == (
        False,
        False,
        "Synced 1 deck, 0 changed.",
    )


def test_signing_in_forgets_the_decks_queued_for_a_sync(
    settings: DeskSettings,
    fake: FakeArchidekt,
    raw_deck: Json,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    config = tmp_path / "config.toml"
    config.write_text(f"version = 1\nuser = 'tester'\nworkspace = '{settings.workspace}'\n", encoding="utf-8")
    pending: list[Callable[[], None]] = []
    desk = Desk(
        replace(settings, config=config, documents=tmp_path / "docs"),
        client_factory=fake.client,
        token_store=MemoryTokenStore({"tester": REFRESH_TOKEN}),
        now=lambda: NOW,
        pacer_factory=lambda _: Pacer(0),
        background=pending.append,
    )
    reject_signet(desk, 20001)
    open_card = str(cast("Json", desk.propose(20003, "Chaos Warp")["card"])["id"])
    write = HeldWrite(desk, monkeypatch, 20003, open_card)
    write.start()
    assert desk.clear_rejected(20001)["sync"] == "queued"

    # The fake Archidekt knows one account, so this signs in to the same folder; the switch still runs.
    assert desk.sign_in("tester", PASSWORD).get("error") is None
    write.finish()

    assert pending == []


def test_a_failed_sync_shows_in_front_once_however_many_syncs_follow_it(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    for deck_id in (20001, 20002, 20003):
        reject_signet(desk, deck_id)
    answers: list[Json] = []
    stub_meta(monkeypatch, clear_while_reading(desk, answers, {20001: [20002], 20002: [20003]}))
    stub_card_download(monkeypatch)
    real_run_sync: Callable[..., SyncOutcome] = desk_module.run_sync
    failures = [True]

    def run_sync(*args: object, **kwargs: object) -> SyncOutcome:
        outcome = real_run_sync(*args, **kwargs)
        if failures:
            failures.pop()
            raise desk_module.NetworkError("Archidekt answered HTTP 429")
        return outcome

    monkeypatch.setattr(desk_module, "run_sync", run_sync)

    desk.clear_rejected(20001)
    for start in (0, 1, 2):
        pending[start]()

    status = desk.sync_status()
    assert (status["running"], status["failed"]) == (False, True)
    assert status["summary"] == "Sync failed: Archidekt answered HTTP 429 Then: Synced 1 deck, 0 changed."


def legacy_card(settings: DeskSettings, name: str) -> str:
    """The card on the board as the retired Maybeboard pick-up left it, turned down by the user."""
    deck = Workspace(settings.workspace).load(DECK)
    folder = Workspace(settings.workspace).folder_for(DECK)
    assert deck is not None
    assert folder is not None
    with CardDb(settings.card_db) as db:
        service = BoardService(folder, deck, db, now=lambda: NOW)
        existing = read_board(folder).find(name)
        if existing is not None:
            service.remove(existing.id, Actor.YOU)
        card = service.propose(name, Actor.ARCHIDEKT, reason="on the Maybeboard on Archidekt")
        service.decide(card.id, Status.REJECTED, Actor.YOU, note="not now")
    return card.id


def test_reconsidering_a_turned_down_maybeboard_card_relabels_it_from_the_cached_lists(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    card_id = legacy_card(settings, "Mind Stone")

    desk.decide(DECK, card_id, "reopen", None, "")

    stone = next(c for c in items(desk.deck(DECK), "cards") if c["id"] == card_id)
    assert (stone["status"], stone["source"], stone["origin"]) == ("open", "cmdr", "meta")
    assert stone["reason"] == "in 5 of 6 Magda lists on TopDeck since 2026-08-16"
    # Newest first: the reopen stays on the activity line, by the user.
    latest = items(desk.deck(DECK), "activity")[0]
    assert (latest["action"], latest["actor"], latest["card"]) == ("reopened", "you", "Mind Stone")


def test_reconsidering_a_card_only_the_other_lists_play_keeps_it_neutral(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = magda_events()
    fetch_meta(settings, fake)
    profile_file(settings).write_text('[grace]\n"Battered Golem" = 4\n', encoding="utf-8")
    card_id = legacy_card(settings, "Arcane Signet")
    desk.decide(DECK, card_id, "reopen", None, "")
    card = next(c for c in items(desk.deck(DECK), "cards") if c["id"] == card_id)
    assert (card["status"], card["source"], card["origin"]) == ("open", "archidekt", None)
    assert card["reason"] == "reconsidered; no matching list plays it"


def test_reconsidering_a_card_no_cached_list_plays_keeps_it_neutral_and_says_so(
    desk: Desk, settings: DeskSettings
) -> None:
    card_id = legacy_card(settings, "Mind Stone")

    desk.decide(DECK, card_id, "reopen", None, "")

    stone = items(desk.deck(DECK), "cards")[0]
    assert (stone["status"], stone["source"], stone["origin"]) == ("open", "archidekt", None)
    assert stone["reason"] == "reconsidered; no list plays it"


def test_undoing_a_queued_swap_leaves_an_old_pick_up_as_it_was(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    card_id = legacy_card(settings, "Mind Stone")
    desk.decide(DECK, card_id, "add", "Disruptor Flute", "")

    desk.decide(DECK, card_id, "reopen", None, "")

    stone = next(c for c in items(desk.deck(DECK), "cards") if c["id"] == card_id)
    assert (stone["status"], stone["source"], stone["origin"], stone["reconsidered"]) == (
        "open",
        "archidekt",
        None,
        False,
    )
    assert stone["reason"] == "on the Maybeboard on Archidekt"


def test_settings_offer_commanders_and_tags_and_save_to_the_profile(desk: Desk) -> None:
    assert cast("list[str]", desk.find_commanders("tempes")["names"]) == ["Tempestra, Dame of Games"]
    # Arcane Signet is no commander.
    assert desk.find_commanders("arcane")["names"] == []
    assert desk.find_tags("r")["tags"] == []
    saved = save(desk, [["Tempestra, Dame of Games"]], ["Stax"], tag_search=False)
    assert (saved["adjacent"], saved["ignore"]) == ([["Tempestra, Dame of Games"]], ["Stax"])
    assert desk.settings(DECK)["adjacent"] == [["Tempestra, Dame of Games"]]
    refused = save(desk, [["Arcane Signet"]], [], tag_search=False)
    assert refused == {"error": "'Arcane Signet' is not a commander the card data knows"}
    assert desk.settings(DECK)["adjacent"] == [["Tempestra, Dame of Games"]]


def test_a_partner_search_offers_any_commander_legal_card_and_not_a_banned_one(desk: Desk) -> None:
    # A Background is no legendary creature, so only the partner slot offers it.
    assert desk.find_commanders("raised by")["names"] == []
    assert desk.find_commanders("raised by", True)["names"] == ["Raised by Giants"]  # noqa: FBT003
    assert desk.find_commanders("arcane", True)["names"] == ["Arcane Signet"]  # noqa: FBT003
    assert desk.find_commanders("mana crypt", True)["names"] == []  # noqa: FBT003
    assert desk.find_commanders("tomb", True)["names"] == ["Ancient Tomb"]  # noqa: FBT003


def test_a_pair_saves_its_second_name_as_the_card_data_spells_it(desk: Desk, settings: DeskSettings) -> None:
    saved = save(desk, [["tempestra, DAME of games", " raised BY giants "]], [], tag_search=False)
    expected = [["Tempestra, Dame of Games", "Raised by Giants"]]
    assert saved["adjacent"] == expected
    assert desk.settings(DECK)["adjacent"] == expected
    assert '["Tempestra, Dame of Games", "Raised by Giants"]' in profile_file(settings).read_text(
        encoding="utf-8"
    )
    # Any legal card may partner, whatever its type, and a front face stands for its two-faced card.
    mixed = save(desk, [["Magda, Brazen Outlaw", "arcane signet"]], [], tag_search=False)
    assert mixed["adjacent"] == [["Magda, Brazen Outlaw", "Arcane Signet"]]
    faced = save(desk, [["Magda, Brazen Outlaw", "sundering eruption"]], [], tag_search=False)
    assert faced["adjacent"] == [["Magda, Brazen Outlaw", "Sundering Eruption // Volcanic Fissure"]]


@pytest.mark.parametrize(
    ("second", "message"),
    [
        pytest.param(
            "Nonesuch Relic", "'Nonesuch Relic' is not a legal card the card data knows", id="unknown"
        ),
        pytest.param("Mana Crypt", "'Mana Crypt' is not a legal card the card data knows", id="banned"),
    ],
)
def test_a_pair_whose_second_name_is_no_legal_card_is_refused_and_nothing_is_saved(
    desk: Desk, settings: DeskSettings, second: str, message: str
) -> None:
    save(desk, [["Tempestra, Dame of Games"]], ["Stax"], tag_search=False)
    before = profile_file(settings).read_bytes()
    refused = save(desk, [["Tempestra, Dame of Games", second]], ["Dice"], tag_search=True)
    assert refused == {"error": message}
    assert profile_file(settings).read_bytes() == before


def test_a_lone_commander_is_still_held_to_a_commander_and_saved_as_spelled(
    desk: Desk, settings: DeskSettings
) -> None:
    before = profile_file(settings).read_bytes()
    assert save(desk, [["Raised by Giants"]], [], tag_search=False) == {
        "error": "'Raised by Giants' is not a commander the card data knows"
    }
    assert profile_file(settings).read_bytes() == before
    saved = save(desk, [["tempestra, dame of games"]], [], tag_search=False)
    assert saved["adjacent"] == [["Tempestra, Dame of Games"]]


def test_searching_decks_by_tag_is_off_in_the_settings_until_saved_on(
    desk: Desk, settings: DeskSettings
) -> None:
    assert desk.settings(DECK)["tagSearch"] is False
    assert save(desk, [], [], tag_search=True)["tagSearch"] is True
    assert desk.settings(DECK)["tagSearch"] is True
    profile = settings.workspace / "10000001-sample-deck" / "profile.toml"
    assert "tag_search = true" in profile.read_text(encoding="utf-8")
    assert save(desk, [], [], tag_search=False)["tagSearch"] is False
    assert desk.settings(DECK)["tagSearch"] is False


def test_the_settings_dialog_has_a_labelled_tag_search_switch_saved_with_the_rest() -> None:
    dialog = page_html().split('<dialog id="settings-dialog"', 1)[1].split("</dialog>", 1)[0]
    switch = re.search(r'<input[^>]*id="settings-tag-search"[^>]*>', dialog)
    assert switch is not None
    assert 'type="checkbox"' in switch.group(0)
    assert re.search(
        r'<label[^>]*>[^<]*<input[^>]*id="settings-tag-search"[^>]*>\s*Search decks by tag', dialog
    )
    script = (WEB / "settings.js").read_text(encoding="utf-8")
    assert "tagSearch: answer.tagSearch" in script
    assert '$("settings-tag-search").checked = s.tagSearch;' in script
    assert "settingsState.tagSearch = event.target.checked;" in script
    assert 'api("save_settings", s.deck, s.adjacent, s.ignore, s.tagSearch, s.grace, s.isolate)' in script


def profile_file(settings: DeskSettings) -> Path:
    return settings.workspace / "10000001-sample-deck" / "profile.toml"


def test_the_settings_list_the_grace_cards_and_a_save_returns_the_new_ones(
    desk: Desk, settings: DeskSettings
) -> None:
    before = desk.settings(DECK)
    assert (before["grace"], before["maxGrace"]) == ([], 10)
    saved = save(desk, [], [], tag_search=False, grace=[("Arcane Signet", 4), ("Mind Stone", 2.5)])
    expected = [{"name": "Arcane Signet", "factor": 4.0}, {"name": "Mind Stone", "factor": 2.5}]
    assert saved["grace"] == expected
    assert desk.settings(DECK)["grace"] == expected
    text = profile_file(settings).read_text(encoding="utf-8")
    assert '"Arcane Signet" = 4\n"Mind Stone" = 2.5\n' in text
    assert '# "Basalt Monolith" = 3' in text
    changed = save(desk, [], [], tag_search=False, grace=[("Mind Stone", 6)])
    assert changed["grace"] == [{"name": "Mind Stone", "factor": 6.0}]
    assert save(desk, [], [], tag_search=False)["grace"] == []


def test_the_settings_carry_the_isolate_setting_and_a_save_writes_and_clears_it(
    desk: Desk, settings: DeskSettings
) -> None:
    both = [("Arcane Signet", 4), ("Mind Stone", 2.5)]
    assert desk.settings(DECK)["isolate"] is None
    assert save(desk, [], [], tag_search=False, grace=both, isolate=2)["isolate"] == 2
    assert desk.settings(DECK)["isolate"] == 2
    assert "\n[isolate]\ngrace_cards = 2\n" in profile_file(settings).read_text(encoding="utf-8")
    assert save(desk, [], [], tag_search=False, grace=both, isolate=1)["isolate"] == 1
    assert save(desk, [], [], tag_search=False, grace=both)["isolate"] is None
    assert "grace_cards" not in profile_file(settings).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("isolate", "message"),
    [
        pytest.param(3, "from 1 to 2", id="over-the-grace-cards"),
        pytest.param(0, "from 1 to 2", id="zero"),
        pytest.param(1.5, "isolate must be a whole number", id="fraction"),
        pytest.param("2", "isolate must be a whole number", id="text"),
        pytest.param(True, "isolate must be a whole number", id="flag"),
    ],
)
def test_a_bad_isolate_is_the_panels_error_and_leaves_the_file_alone(
    desk: Desk, settings: DeskSettings, isolate: object, message: str
) -> None:
    both = [("Arcane Signet", 4), ("Mind Stone", 2.5)]
    save(desk, [], [], tag_search=False, grace=both)
    before = profile_file(settings).read_bytes()
    refused = save(desk, [], [], tag_search=True, grace=both, isolate=isolate)
    assert message in str(refused["error"])
    assert set(refused) == {"error"}
    assert profile_file(settings).read_bytes() == before


def test_a_grace_card_the_card_data_does_not_know_is_refused_and_the_file_stays(
    desk: Desk, settings: DeskSettings
) -> None:
    save(desk, [], [], tag_search=False, grace=[("Arcane Signet", 4)])
    before = profile_file(settings).read_bytes()
    refused = save(desk, [], [], tag_search=True, grace=[("Arcane Signet", 4), ("Nonesuch Relic", 3)])
    assert refused == {"error": "No card named 'Nonesuch Relic' (check the spelling)"}
    assert profile_file(settings).read_bytes() == before
    # The check ignores case and the spaces around a name, and the card is written under its real name.
    assert save(desk, [], [], tag_search=False, grace=[("  mind STONE ", 3)])["grace"] == [
        {"name": "Mind Stone", "factor": 3.0}
    ]
    assert '"Mind Stone" = 3' in profile_file(settings).read_text(encoding="utf-8")


def test_a_grace_card_typed_twice_in_different_cases_is_refused(desk: Desk, settings: DeskSettings) -> None:
    before = profile_file(settings).read_bytes()
    refused = save(desk, [], [], tag_search=False, grace=[("mind stone", 3), ("MIND STONE", 4)])
    assert "listed twice" in str(refused["error"])
    assert profile_file(settings).read_bytes() == before


@pytest.mark.parametrize(
    ("grace", "message"),
    [
        pytest.param("Mind Stone", "must be a list", id="text"),
        pytest.param(None, "must be a list", id="none"),
        pytest.param({"Mind Stone": 3}, "must be a list", id="mapping"),
        pytest.param(["Mind Stone"], "needs a name and a factor", id="entry-not-a-dict"),
        pytest.param([None], "needs a name and a factor", id="entry-none"),
        pytest.param([{"name": ["Mind Stone"], "factor": 3}], "needs a name", id="name-not-text"),
        pytest.param([{"name": "x" * 201, "factor": 3}], "at most 200 characters", id="long-name"),
        pytest.param(
            [{"name": f"Card {i}", "factor": 2} for i in range(101)], "at most 100 cards", id="long-list"
        ),
    ],
)
def test_a_malformed_grace_payload_is_refused_before_any_card_lookup(
    desk: Desk, settings: DeskSettings, monkeypatch: pytest.MonkeyPatch, grace: object, message: str
) -> None:
    lookups: list[str] = []
    real = CardDb.card_named

    def counting(self: CardDb, name: str) -> object:
        lookups.append(name)
        return real(self, name)

    monkeypatch.setattr(CardDb, "card_named", counting)
    before = profile_file(settings).read_bytes()
    refused = desk.save_settings(DECK, [], [], False, grace)  # noqa: FBT003
    assert message in str(refused["error"])
    assert "Something went wrong" not in str(refused["error"])
    assert set(refused) == {"error"}
    assert lookups == []
    assert profile_file(settings).read_bytes() == before


def test_a_grace_card_already_in_the_profile_stays_even_when_the_card_data_lacks_it(
    desk: Desk, settings: DeskSettings
) -> None:
    profile_file(settings).write_text('[grace]\n"Newest Relic" = 3\n', encoding="utf-8")
    saved = save(desk, [], [], tag_search=True, grace=[("Newest Relic", 5)])
    assert saved["grace"] == [{"name": "Newest Relic", "factor": 5.0}]
    assert saved["tagSearch"] is True


@pytest.mark.parametrize(
    ("grace", "message"),
    [
        pytest.param([("Arcane Signet", 1)], "Arcane Signet: the factor must be a number over 1", id="one"),
        pytest.param([("Arcane Signet", 11)], "at most 10", id="over-the-cap"),
        pytest.param(
            [("Arcane Signet", float("nan"))], "Arcane Signet: the factor must be a number", id="nan"
        ),
        pytest.param([("Arcane Signet", None)], "Arcane Signet: the factor must be a number", id="missing"),
        pytest.param([("Arcane Signet", "3")], "Arcane Signet: the factor must be a number", id="text"),
        pytest.param([("Arcane Signet", True)], "Arcane Signet: the factor must be a number", id="flag"),
        pytest.param([("Arcane Signet", 2), ("arcane signet", 3)], "listed twice", id="twice"),
        pytest.param([("Arcane Signet", 2), (" Arcane Signet", 3)], "listed twice", id="twice-trimmed"),
        pytest.param([("  ", 3)], "needs a name", id="blank"),
    ],
)
def test_a_bad_grace_factor_shows_as_the_panels_error_and_leaves_the_file_alone(
    desk: Desk, settings: DeskSettings, grace: list[tuple[str, object]], message: str
) -> None:
    save(desk, [], [], tag_search=False, grace=[("Mind Stone", 2)])
    before = profile_file(settings).read_bytes()
    refused = save(desk, [], [], tag_search=True, grace=grace)
    assert message in str(refused["error"])
    assert "profile.toml" not in str(refused["error"])
    assert set(refused) == {"error"}
    assert profile_file(settings).read_bytes() == before


def test_a_grace_save_refreshes_the_decks_grace_line_and_shares_at_once(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    plain = desk.deck(DECK)
    assert plain["grace"] == {"cards": [], "holding": 0, "lists": 6}

    def golem_share(view: Json) -> Json:
        grid = {c["name"]: c for g in items(view, "grid") for c in cast("list[Json]", g["cards"])}
        return cast("Json", grid["Battered Golem"]["share"])

    save(desk, [], [], tag_search=False, grace=[("Arcane Signet", 4)])
    graced = desk.deck(DECK)
    assert graced["grace"] == {"cards": [{"name": "Arcane Signet", "factor": 4.0}], "holding": 1, "lists": 6}
    assert golem_share(graced)["share"] == pytest.approx(310 / 490, abs=1e-4)
    # The same file size: the shares cache follows the file's time, not only its size.
    save(desk, [], [], tag_search=False, grace=[("Arcane Signet", 5)])
    heavier = desk.deck(DECK)
    assert heavier["grace"] == {"cards": [{"name": "Arcane Signet", "factor": 5.0}], "holding": 1, "lists": 6}
    assert golem_share(heavier)["share"] == pytest.approx(310 / 535, abs=1e-4)
    save(desk, [], [], tag_search=False)
    assert desk.deck(DECK)["grace"] == {"cards": [], "holding": 0, "lists": 6}
    assert golem_share(desk.deck(DECK))["share"] == golem_share(plain)["share"]


def test_saving_grace_cards_refreshes_considering_from_cached_lists(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    # 10 lists: 3 hold Jeska's Will + Arcane Signet, 7 hold Mind Stone. Without grace, only Mind Stone clears
    # the Wilson lower bound; with grace on Arcane Signet, Jeska's Will clears it and enters Considering.
    entries = [(i, [MAGDA], ["Jeska's Will", "Arcane Signet"]) for i in range(1, 4)] + [
        (i, [MAGDA], ["Mind Stone"]) for i in range(4, 11)
    ]
    fake.topdeck.events = [topdeck_event("magda-grace", "2026-09-01T10:00:00+00:00", 64, 8, entries)]
    fetch_meta(settings, fake)

    def considering_names() -> set[str]:
        return {str(card["name"]) for card in items(desk.deck(DECK), "cards") if card["status"] == "open"}

    assert "Jeska's Will" not in considering_names()
    save(desk, [], [], tag_search=False, grace=[("Arcane Signet", 10)])
    assert "Jeska's Will" in considering_names()
    save(desk, [], [], tag_search=False)
    assert "Jeska's Will" not in considering_names()


def test_the_settings_dialog_has_a_grace_section_with_a_name_a_factor_and_an_add_button() -> None:
    dialog = page_html().split('<dialog id="settings-dialog"', 1)[1].split("</dialog>", 1)[0]
    assert "Considering prioritizes cards more common in matching lists." in dialog
    name = re.search(r'<input[^>]*id="settings-grace-name"[^>]*>', dialog)
    factor = re.search(r'<input[^>]*id="settings-grace-factor"[^>]*>', dialog)
    assert name is not None
    assert factor is not None
    assert 'aria-label="Card name"' in name.group(0)
    wanted = ('type="number"', 'value="3"', 'min="1"', 'max="10"', 'step="any"', "aria-label=")
    assert all(part in factor.group(0) for part in wanted)
    assert re.search(r'<button[^>]*id="settings-grace-add"[^>]*>Add card</button>', dialog)


def test_the_mana_tab_reports_lands_and_colour_sources(desk: Desk) -> None:
    mana = desk.mana(DECK)
    lands = cast("Json", mana["lands"])
    # The fixture deck: six Mountains and four spells besides Magda.
    assert lands["lands"] == 6
    colours = cast("list[Json]", mana["colours"])
    assert [colour["colour"] for colour in colours] == ["R"]
    # Without cached meta answers there is nothing to compare with.
    assert mana["comparison"] is None


def test_a_deck_without_fetchers_or_a_calibrated_floor_reports_neither(desk: Desk) -> None:
    mana = desk.mana(DECK)
    assert mana.get("landFloor", "missing") is None
    assert mana.get("fetches", "missing") is None


# Karsten's count with one four-drop as the only spell is 31.42 + 3.13 x 4 = 43.94.
MARSH = (("Plains", 4), ("Island", 3), ("Wrath of God", 1))


@pytest.mark.parametrize(
    ("counts", "gap", "bar", "cap", "floor", "fetches"),
    [
        (
            (("Windswept Heath", 2), *MARSH),
            -10.8,
            1.5,
            4,
            33.1,
            {"fetchers": 2, "targets": 4, "perFetch": 2.0, "stranded": 0, "bar": 1.5, "cap": 4},
        ),
        (
            (("Windswept Heath", 2), *MARSH),
            None,
            None,
            None,
            None,
            {"fetchers": 2, "targets": 4, "perFetch": 2.0, "stranded": 0, "bar": None, "cap": None},
        ),
        (
            (("Windswept Heath", 2), ("Island", 3), ("Wrath of God", 1)),
            -10.8,
            1.5,
            4,
            33.1,
            {"fetchers": 2, "targets": 0, "perFetch": 0.0, "stranded": 2, "bar": 1.5, "cap": 4},
        ),
        # Magda's bar of 1.5 comes from the few lists of the field that fetch; the deck runs none.
        (MARSH, None, 1.5, 4, None, None),
    ],
    ids=["fetchers and a floor", "fetchers, no field", "stranded", "no fetchers, a bar"],
)
def test_the_mana_tab_reports_the_land_floor_and_fetches_the_guard_works_to(
    desk: Desk,
    monkeypatch: pytest.MonkeyPatch,
    *,
    counts: tuple[tuple[str, int], ...],
    gap: float | None,
    bar: float | None,
    cap: int | None,
    floor: float | None,
    fetches: Json | None,
) -> None:
    cards = by_name(LEADER, HEATH, PLAINS, ISLAND, WRATH)
    guard = ManaGuard.of(deck_of(*counts), cards, karsten_gap=gap, fetch_bar=bar, fetch_cap=cap)

    def fixed(*_args: object) -> ManaGuard:
        return guard

    monkeypatch.setattr(targets_module, "mana_guard", fixed)
    mana = desk.mana(DECK)
    assert mana.get("landFloor", "missing") == floor
    assert mana.get("fetches", "missing") == fetches


def test_bracket_5_decks_get_no_mana_suggestion(desk: Desk) -> None:
    # The fixture deck is set to 5 on Archidekt: tournament lists, not Karsten, guide its mana base.
    assert desk.mana(DECK)["plan"] is None
    assert desk.mana_to_board(DECK) == {
        "error": "bracket 5 decks follow the tournament lists, not Karsten's numbers"
    }


def test_below_bracket_5_the_mana_tab_suggests_the_land_count_and_basics(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, tmp_path: Path
) -> None:
    fake.decks[DECK]["edhBracket"] = 3
    fake.decks[DECK]["updatedAt"] = "2026-10-16T10:00:00.000000Z"
    assert (
        run(["sync", "--no-cards", "--no-ideas", "--workspace", str(settings.workspace)], tmp_path, fake).code
        == 0
    )
    plan = cast("Json", desk.mana(DECK)["plan"])
    # Six Mountains are far below Karsten's count; with nothing to compare, the count moves.
    change = cast("int", plan["landChange"])
    assert change == round(cast("float", plan["target"]) - cast("float", plan["lands"]))
    assert change > 0
    assert items(plan, "basics") == [
        {"colour": "R", "name": "Mountain", "now": 6, "after": 6 + change, "replaced": 0}
    ]
    # Mono-red with no tap-lands: nothing to swap, so nothing goes on the board.
    assert plan["swaps"] == []
    assert desk.mana_to_board(DECK) == {"added": [], "skipped": 0}


def test_the_mana_tab_is_kept_until_the_deck_its_profile_its_turned_down_cards_or_the_card_data_change(
    desk: Desk,
    settings: DeskSettings,
    fake: FakeArchidekt,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.decks[DECK]["edhBracket"] = 3
    fake.decks[DECK]["updatedAt"] = "2026-10-16T10:00:00.000000Z"
    assert (
        run(["sync", "--no-cards", "--no-ideas", "--workspace", str(settings.workspace)], tmp_path, fake).code
        == 0
    )
    first = desk.mana(DECK)
    assert first["plan"] is not None
    calls = count_calls(monkeypatch, desk_module, "analyse_mana", "suggest_mana")

    # A card proposed or queued changes the board, not the mana base; the answer is the same and not a
    # shared dict, since the caller adds the plan's board marks to its own.
    desk.propose(DECK, "Lightning Bolt")
    again = desk.mana(DECK)
    assert again == first
    assert again is not first
    assert sum(calls.values()) == 0

    desk.decide(DECK, first_card_id(desk), "reject", "", "")
    assert desk.mana(DECK) == first
    assert calls["suggest_mana"] == 1
    desk.mana(DECK)
    assert calls["suggest_mana"] == 1

    profile = settings.workspace / "10000001-sample-deck" / "profile.toml"
    profile.write_text('[grace]\n"Mind Stone" = 9\n', encoding="utf-8")
    desk.mana(DECK)
    assert calls["suggest_mana"] == 2

    rebuilt = settings.card_db.stat().st_mtime_ns + 1_000_000_000
    os.utime(settings.card_db, ns=(rebuilt, rebuilt))
    desk.mana(DECK)
    assert calls["suggest_mana"] == 3


def test_below_bracket_5_considering_marks_cards_over_the_decks_budget(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, tmp_path: Path
) -> None:
    fake.decks[DECK]["edhBracket"] = 3
    fake.decks[DECK]["updatedAt"] = "2026-10-16T10:00:00.000000Z"
    assert (
        run(["sync", "--no-cards", "--no-ideas", "--workspace", str(settings.workspace)], tmp_path, fake).code
        == 0
    )
    for card in ("High-Speed Hoverbike", "Tempestra, Dame of Games", "Splinter Twin", "Arcane Signet"):
        desk.propose(DECK, card)
    view = desk.deck(DECK)
    # Magda 6.79, Disruptor Flute 2.17, Battered Golem 0.35: average 3.10, within budget to 25% over it
    # (3.88), ceiling 25% over Magda. Splinter Twin (6.68) is over budget.
    assert view["budget"] == {"working": 310, "within": 388, "ceiling": 849}
    within = {str(card["name"]): card["withinBudget"] for card in items(view, "cards")}
    # The Hoverbike costs 0.14 and Tempestra 0.24.
    assert within == {
        "High-Speed Hoverbike": True,
        "Tempestra, Dame of Games": True,
        "Splinter Twin": False,
        "Arcane Signet": True,
    }


def test_bracket_5_decks_have_no_budget_in_considering(desk: Desk) -> None:
    desk.propose(DECK, "Splinter Twin")
    view = desk.deck(DECK)
    assert view["budget"] == {"working": None, "within": None, "ceiling": None}
    assert [card["withinBudget"] for card in items(view, "cards")] == [None]


def test_the_bracket_check_names_what_lifts_the_estimate_above_the_ceiling(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    folder = settings.workspace / "10000001-sample-deck"
    (folder / "profile.toml").write_text("version = 1\nbracket_ceiling = 2\n", encoding="utf-8")
    answer = desk.bracket(DECK)
    assert answer["estimate"] == {"tag": "Ruthless", "brackets": "4+"}
    # The fixture deck is set to 5 on Archidekt.
    assert answer["notes"] == [
        "the profile's bracket ceiling (2) is below the Archidekt bracket (5)",
        "the estimate (4+) is above the profile's bracket ceiling (2)",
    ]
    causes = items(answer, "causes")
    # Highest official bracket first: bracket 3 bars the arguable two-card combo that wins and Ancient Tomb's
    # fast mana; Spicy tops out at 4.
    assert [(c["tag"], c["brackets"], c["reason"]) for c in causes] == [
        ("Ruthless", "4+", "a fast two-card combo that wins"),
        ("Spicy", "4", "a fast combo of about two cards"),
        ("Powerful", "4+", "a fast-mana game changer"),
        ("Powerful", "3+", "a game changer"),
    ]
    assert causes[0]["comboUrl"] == "https://commanderspellbook.com/combo/1486-1651-7298/"
    assert causes[2]["cards"] == causes[3]["cards"] == ["Ancient Tomb"]
    desk.bracket(DECK)
    assert len(fake.spellbook.bodies) == 1


def test_the_bracket_panel_builds_an_http_client_only_when_it_asks_spellbook(
    settings: DeskSettings, fake: FakeArchidekt
) -> None:
    desk, builds = counting_desk(settings, fake)
    desk.bracket(DECK)
    assert len(builds) == 1
    desk.bracket(DECK)
    assert len(builds) == 1


def counting_estimates(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """One entry per time the desk works out an estimate, from the cache or from Spellbook."""
    calls: list[int] = []
    real = desk_module.estimate_deck

    def counting(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — passes the call through untouched
        calls.append(len(calls))
        return real(*args, **kwargs)

    monkeypatch.setattr(desk_module, "estimate_deck", counting)
    return calls


def estimate_file(settings: DeskSettings) -> Path:
    return settings.cache / SPELLBOOK_CACHE_FOLDER / f"{DECK}.json"


def touch(path: Path) -> None:
    """Move the file's time on without changing what it holds."""
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000_000))


def warm_bracket(desk: Desk, calls: list[int]) -> Json:
    """The first call asks Spellbook and caches; the second reads that cache, which is what is kept."""
    desk.bracket(DECK)
    answer = desk.bracket(DECK)
    assert len(calls) == 2
    return answer


def test_the_bracket_panel_of_an_unchanged_deck_is_not_estimated_again(
    desk: Desk, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = counting_estimates(monkeypatch)
    answer = warm_bracket(desk, calls)
    assert desk.bracket(DECK) == answer
    assert desk.bracket(DECK) == answer
    assert len(calls) == 2
    assert len(fake.spellbook.bodies) == 1


@pytest.mark.parametrize("changed", ["deck", "profile", "estimate"])
def test_the_bracket_panel_is_worked_out_again_when_a_file_it_reads_changes(
    desk: Desk, settings: DeskSettings, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    calls = counting_estimates(monkeypatch)
    warm_bracket(desk, calls)
    folder = settings.workspace / "10000001-sample-deck"
    match changed:
        case "deck":
            touch(folder / "deck.json")
        case "profile":
            (folder / "profile.toml").write_text("version = 1\nbracket_ceiling = 2\n", encoding="utf-8")
        case _:
            touch(estimate_file(settings))
    answer = desk.bracket(DECK)
    assert len(calls) == 3
    assert answer["estimate"] == {"tag": "Ruthless", "brackets": "4+"}
    if changed == "profile":
        note = "the profile's bracket ceiling (2) is below the Archidekt bracket (5)"
        assert note in names(answer, "notes")


def test_the_bracket_panel_is_worked_out_again_on_the_next_day(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, _, clock = clocked_desk(settings, fake)
    calls = counting_estimates(monkeypatch)
    warm_bracket(desk, calls)
    clock[0] += timedelta(days=1)
    desk.bracket(DECK)
    assert len(calls) == 3
    assert len(fake.spellbook.bodies) == 1


def test_the_bracket_panel_asks_spellbook_when_the_kept_estimate_turns_a_week_old_within_the_day(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, _, clock = clocked_desk(settings, fake)
    calls = counting_estimates(monkeypatch)
    # Cached at noon on the 15th, so it is a week old at noon on the 22nd.
    warm_bracket(desk, calls)
    clock[0] = NOW + timedelta(days=6, hours=23)
    desk.bracket(DECK)
    desk.bracket(DECK)
    assert (len(calls), len(fake.spellbook.bodies)) == (3, 1)
    clock[0] = NOW + timedelta(days=7, hours=1)
    desk.bracket(DECK)
    assert (len(calls), len(fake.spellbook.bodies)) == (4, 2)


def test_the_bracket_panel_asks_spellbook_again_after_a_failed_answer_instead_of_keeping_it(
    desk: Desk, fake: FakeArchidekt
) -> None:
    fake.spellbook.status = 403
    assert desk.bracket(DECK)["estimate"] is None
    fake.spellbook.status = 200
    assert desk.bracket(DECK)["estimate"] == {"tag": "Ruthless", "brackets": "4+"}
    assert len(fake.spellbook.bodies) == 2


def test_signing_in_as_another_account_clears_the_kept_bracket_panel(
    settings: DeskSettings, fake: FakeArchidekt, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.toml"
    own = f"version = 1\nuser = 'tester'\nworkspace = '{settings.workspace}'\n"
    config.write_text(own, encoding="utf-8")
    desk = Desk(
        replace(settings, config=config, documents=tmp_path / "docs"),
        client_factory=fake.client,
        token_store=MemoryTokenStore({"tester": REFRESH_TOKEN}),
        now=lambda: NOW,
        pacer_factory=lambda _: Pacer(0),
        background=lambda _: None,
    )
    calls = counting_estimates(monkeypatch)
    warm_bracket(desk, calls)
    # The fake Archidekt knows one account, so this signs in to the same folder; the switch still runs.
    assert desk.sign_in("tester", PASSWORD).get("error") is None
    desk.bracket(DECK)
    assert len(calls) == 3


def test_the_bracket_check_without_spellbook_still_compares_the_ceiling(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    folder = settings.workspace / "10000001-sample-deck"
    (folder / "profile.toml").write_text("version = 1\nbracket_ceiling = 4\n", encoding="utf-8")
    fake.spellbook.status = 403
    answer = desk.bracket(DECK)
    assert answer["estimate"] is None
    assert "HTTP 403" in str(answer["unavailable"])
    assert answer["notes"] == ["the profile's bracket ceiling (4) is below the Archidekt bracket (5)"]
    assert answer["causes"] == []


def test_export_copies_the_saved_deck_for_topdeck(desk: Desk) -> None:
    exported = desk.export(DECK)
    text = cast("str", exported["text"])
    lines = text.splitlines()
    assert lines[:4] == ["~~Commanders~~", "1 Magda, Brazen Outlaw", "", "~~Mainboard~~"]
    assert exported["cards"] == sum(int(line.split(" ", 1)[0]) for line in lines if line[:1].isdigit())


def test_cardmarket_wants_copy_the_dont_have_cards_of_every_deck(desk: Desk) -> None:
    assert desk.cardmarket_wants() == {"text": "", "cards": 0, "skipped": []}
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, first_card_id(desk), "add", None, "")
    assert desk.commit(DECK, reviewed(desk))["saved"] is True

    assert desk.cardmarket_wants() == {"text": "1 Arcane Signet\n", "cards": 1, "skipped": []}
    desk.set_label(DECK, "Arcane Signet", "Getting")
    assert desk.cardmarket_wants() == {"text": "", "cards": 0, "skipped": []}


def test_cardmarket_wants_name_the_decks_whose_labels_are_unknown(desk: Desk, settings: DeskSettings) -> None:
    snapshot = settings.workspace / "10000001-sample-deck" / "deck.json"
    document = json.loads(snapshot.read_text(encoding="utf-8"))
    document["version"] = 2
    for entry in document["cards"]:
        del entry["label"]
    snapshot.write_text(json.dumps(document), encoding="utf-8")

    assert desk.cardmarket_wants() == {"text": "", "cards": 0, "skipped": ["Magda"]}


def test_refusals_come_back_as_errors(desk: Desk) -> None:
    assert desk.propose(DECK, "Rhystic Study") == {"error": "Rhystic Study is outside the deck's colours (R)"}
    assert str(desk.deck(999)["error"]).startswith("deck 999 is not in ")


def test_a_damaged_deck_file_is_called_unreadable_not_missing(desk: Desk, settings: DeskSettings) -> None:
    (settings.workspace / "10000001-sample-deck" / "deck.json").write_text("{damaged", encoding="utf-8")

    assert desk.deck(DECK) == {"error": f"deck {DECK}'s saved copy is unreadable; press Sync"}
    assert desk.deck(999) == {"error": f"deck 999 is not in {settings.workspace}; press Sync"}


def test_search_finds_names_in_colour_and_not_in_the_deck(desk: Desk) -> None:
    assert [c["name"] for c in items(desk.search(DECK, "bolt"), "cards")] == ["Lightning Bolt"]
    assert desk.search(DECK, "rhystic")["cards"] == []
    assert desk.search(DECK, "battered")["cards"] == []


def test_stamps_change_when_the_board_does(desk: Desk) -> None:
    before = desk.stamps()["stamps"]
    desk.propose(DECK, "Lightning Bolt")
    assert desk.stamps()["stamps"] != before


def test_the_meta_stamp_changes_when_a_meta_answer_is_saved(desk: Desk, settings: DeskSettings) -> None:
    # `cmdr meta` writes the same cache the panel reads; the app rereads the panel when this changes.
    assert desk.stamps()["meta"] == "-"
    (settings.cache / CACHE_FOLDER).mkdir()
    (settings.cache / CACHE_FOLDER / "edhtop16-magda.json").write_text("{}", encoding="utf-8")
    assert str(desk.stamps()["meta"]).startswith("1:")


def test_the_deck_view_carries_the_card_grid(desk: Desk) -> None:
    view = desk.deck(DECK)
    assert view["tags"] == ["Dwarves", "Vehicles", "cEDH"]
    # No recent decks with Magda are cached, so there is nothing to lean against.
    assert view["leanings"] == []
    # The last group is the deck's tokens (test_decktokens).
    *grid, tokens = items(view, "grid")
    assert tokens["name"] == "Tokens"
    assert [(g["name"], g["count"], g["inDeck"]) for g in grid] == [
        ("Commander", 1, True),
        ("Creature", 1, True),
        ("Artifact", 1, True),
        ("Land", 6, True),
        # The fixture's Maybeboard is unticked as "included in deck": its own group, after the deck's.
        ("Maybeboard", 2, False),
    ]
    assert grid[-1]["key"] == "outside:Maybeboard"
    aside = cast("list[Json]", grid[-1]["cards"])
    # Only - on a card outside the deck: it takes the card off the Maybeboard (ADR 0052).
    assert [(c["name"], c["more"], c["less"]) for c in aside] == [
        ("High-Speed Hoverbike", False, True),
        ("Tempestra, Dame of Games", False, True),
    ]
    golem = cast("list[Json]", grid[1]["cards"])[0]
    assert (golem["name"], golem["label"], golem["category"]) == ("Battered Golem", "", "Combo Pieces")
    assert str(golem["image"]).startswith("https://cards.scryfall.io/normal/front/")


def test_without_cached_lists_no_card_carries_a_share(desk: Desk) -> None:
    desk.propose(DECK, "Lightning Bolt")
    view = desk.deck(DECK)
    [bolt] = items(view, "cards")
    assert bolt["share"] is None
    cards = [c for g in items(view, "grid") for c in cast("list[Json]", g["cards"])]
    assert cards
    assert all(c["share"] is None for c in cards)


def test_the_deck_view_carries_each_cards_combined_share_on_deck_and_board_cards(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    view = desk.deck(DECK)
    grid = {c["name"]: c for g in items(view, "grid") for c in cast("list[Json]", g["cards"])}
    golem = cast("Json", grid["Battered Golem"]["share"])
    # In the first five of the six lists with a decklist. In 64ths, 1st to 5th of 64 weigh 64+63+62+61+60
    # = 310 and the sixth, 20th of 64, weighs 45.
    assert (golem["count"], golem["total"], golem["label"]) == (5, 6, "87%")
    assert golem["share"] == pytest.approx(310 / 355, abs=1e-4)
    assert golem["meta"] == {"share": golem["share"], "count": 5, "total": 6}
    assert golem["archidekt"] is None
    assert golem["tip"] == "meta 87% (5/6 lists)"
    # A card no list plays is 0%, not missing; the commander is in every deck by definition.
    mountain = cast("Json", grid["Mountain"]["share"])
    assert (mountain["count"], mountain["total"], mountain["label"]) == (0, 6, "0%")
    assert grid["Magda, Brazen Outlaw"]["share"] is None
    # A Maybeboard card carries its share like any other, though it is not in the deck.
    hoverbike = cast("Json", grid["High-Speed Hoverbike"]["share"])
    assert hoverbike["total"] == 6
    stone = next(c for c in items(view, "cards") if c["name"] == "Mind Stone")
    assert cast("Json", stone["share"])["label"] == "87%"


def test_grace_cards_weight_the_decks_shares_and_the_view_counts_the_lists_holding_one(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    assert desk.deck(DECK)["grace"] == {"cards": [], "holding": 0, "lists": 6}
    profile = settings.workspace / "10000001-sample-deck" / "profile.toml"
    # Only the sixth list (45 of the others' 310) runs the Signet: x4 makes it 180 of 490.
    profile.write_text('[grace]\n"Arcane Signet" = 4\n', encoding="utf-8")
    view = desk.deck(DECK)
    assert view["grace"] == {"cards": [{"name": "Arcane Signet", "factor": 4.0}], "holding": 1, "lists": 6}
    grid = {c["name"]: c for g in items(view, "grid") for c in cast("list[Json]", g["cards"])}
    golem = cast("Json", grid["Battered Golem"]["share"])
    assert (golem["count"], golem["total"], golem["label"]) == (5, 6, "63%")
    assert golem["share"] == pytest.approx(310 / 490, abs=1e-4)
    stone = next(c for c in items(view, "cards") if c["name"] == "Mind Stone")
    assert cast("Json", stone["share"])["label"] == "63%"
    # Taking the grace card out of the profile brings the plain shares back at once.
    profile.write_text("version = 1\n", encoding="utf-8")
    again = desk.deck(DECK)
    assert again["grace"] == {"cards": [], "holding": 0, "lists": 6}
    assert [c["share"] for c in items(again, "cards") if c["name"] == "Mind Stone"] == [
        cast("Json", stone["share"])
        | {"share": pytest.approx(310 / 355, abs=1e-4), "label": "87%"}
        | {
            "tip": "meta 87% (5/6 lists)",
            "meta": {"share": pytest.approx(310 / 355, abs=1e-4), "count": 5, "total": 6},
        }
    ]


def test_considering_automatically_isolates_ideas_without_changing_the_grid(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = magda_events()
    fetch_meta(settings, fake)
    profile_file(settings).write_text('[grace]\n"Battered Golem" = 4\n', encoding="utf-8")
    view = desk.deck(DECK)
    stone = next(c for c in items(view, "cards") if c["name"] == "Mind Stone")
    share = cast("Json", stone["share"])
    assert (share["count"], share["total"], share["label"]) == (5, 5, "100%")
    assert share["other"] == {"share": 0.0, "count": 0, "total": 1}
    assert share["lift"] == 1.0
    assert cast("Json", view["ideaGrace"])["lists"] == 5
    assert cast("Json", view["grace"])["lists"] == 6
    grid = {c["name"]: c for g in items(view, "grid") for c in cast("list[Json]", g["cards"])}
    assert cast("Json", grid["Battered Golem"]["share"])["total"] == 6
    desk.decide(DECK, str(stone["id"]), "reject", None, "")
    rejected = read_board(profile_file(settings).parent).find("Mind Stone")
    assert rejected is not None
    assert rejected.rejected_share == pytest.approx(1.0)
    profile_file(settings).write_text('[grace]\n"Arcane Signet" = 4\n', encoding="utf-8")
    fallback = cast("Json", desk.deck(DECK)["ideaGrace"])
    assert fallback["lists"] == 6
    assert cast("Json", fallback["isolation"])["applied"] is False


def test_the_view_says_whether_isolating_applied_or_fell_back_to_the_soft_weights(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    profile = settings.workspace / "10000001-sample-deck" / "profile.toml"
    # Five of the six lists run the Golem: enough to judge, so only they count.
    profile.write_text('[grace]\n"Battered Golem" = 4\n\n[isolate]\ngrace_cards = 1\n', encoding="utf-8")
    view = desk.deck(DECK)
    assert view["grace"] == {
        "cards": [{"name": "Battered Golem", "factor": 4.0}],
        "holding": 5,
        "lists": 5,
        "isolation": {"minimum": 1, "matched": 5, "read": 6, "applied": True, "note": None},
    }
    # Only one list runs the Signet: too few, so every list counts again, and the view says so.
    profile.write_text('[grace]\n"Arcane Signet" = 4\n\n[isolate]\ngrace_cards = 1\n', encoding="utf-8")
    again = desk.deck(DECK)
    assert again["grace"] == {
        "cards": [{"name": "Arcane Signet", "factor": 4.0}],
        "holding": 1,
        "lists": 6,
        "isolation": {
            "minimum": 1,
            "matched": 1,
            "read": 6,
            "applied": False,
            "note": "isolating lists with 1+ grace cards matched only 1 of 6, under the 5 needed: "
            "using the grace weights alone",
        },
    }


def test_new_grace_cache_reaches_the_open_desk_and_ideas_but_not_meta(
    settings: DeskSettings, fake: FakeArchidekt
) -> None:
    older = [(i, [MAGDA], ["Arcane Signet", "Mind Stone", "High-Speed Hoverbike"]) for i in range(1, 7)]
    fake.topdeck.events = [*magda_events(), topdeck_event("grace-only", "2026-07-10T10:00:00Z", 64, 8, older)]
    fetch_meta(settings, fake)
    profile_file(settings).write_text(
        '[grace]\n"Arcane Signet" = 10\n"Mind Stone" = 10\n[isolate]\ngrace_cards = 2\n',
        encoding="utf-8",
    )
    desk, clients = counting_desk(settings, fake)
    before = desk.meta(DECK)
    assert cast("Json", desk.deck(DECK)["grace"])["lists"] == 6
    fetch_meta(settings, fake)
    view = desk.deck(DECK)
    grace = cast("Json", view["grace"])
    assert grace["discovery"] == {
        "minimum": 2,
        "matched": 6,
        "added": 6,
        "windowDays": 120,
        "incomplete": False,
    }
    assert grace["isolation"] == {"minimum": 2, "matched": 6, "read": 12, "applied": True, "note": None}
    idea = next(c for c in items(view, "cards") if c["name"] == "High-Speed Hoverbike")
    assert cast("Json", idea["share"])["label"] == "100%"
    assert desk.meta(DECK) == before
    assert not clients


def test_the_meta_breakdown_ignores_the_decks_grace_cards(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    before = desk.meta(DECK)
    assert before["report"] is not None
    profile = settings.workspace / "10000001-sample-deck" / "profile.toml"
    profile.write_text('[grace]\n"Arcane Signet" = 4\n"Mind Stone" = 9\n', encoding="utf-8")
    assert desk.meta(DECK) == before


def test_an_unchanged_meta_is_not_read_or_worked_out_again(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    first = desk.meta(DECK)
    assert first["report"] is not None
    calls = count_calls(monkeypatch, desk_module, "gather_for", "analyse")

    assert desk.meta(DECK) == first
    assert desk.deck(DECK)["id"] == DECK
    assert sum(calls.values()) == 0


def test_the_meta_is_worked_out_again_when_the_answers_the_profile_or_the_day_change(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    today = [NOW]
    desk = Desk(
        settings,
        client_factory=fake.client,
        token_store=MemoryTokenStore({"tester": REFRESH_TOKEN}),
        now=lambda: today[0],
        pacer_factory=lambda _: Pacer(0),
    )
    desk.meta(DECK)
    calls = count_calls(monkeypatch, desk_module, "analyse")
    profile = settings.workspace / "10000001-sample-deck" / "profile.toml"

    profile.write_text('[grace]\n"Mind Stone" = 9\n', encoding="utf-8")
    desk.meta(DECK)
    assert calls["analyse"] == 1

    # A cached answer is rewritten, as a sync does with one that has gone stale.
    [*_, answer] = sorted((settings.cache / CACHE_FOLDER).glob("*.json"))
    rewritten = answer.stat().st_mtime_ns + 1_000_000_000
    os.utime(answer, ns=(rewritten, rewritten))
    desk.meta(DECK)
    assert calls["analyse"] == 2

    today[0] = NOW + timedelta(days=1)
    desk.meta(DECK)
    assert calls["analyse"] == 3

    desk.meta(DECK)
    assert calls["analyse"] == 3


def kept_views(desk: Desk) -> None:
    """Ask for everything the desk keeps per deck, as the page does when it opens a deck."""
    assert "error" not in desk.deck(DECK)
    assert "error" not in desk.meta(DECK)
    assert "error" not in desk.mana(DECK)


def fetched_meta_files(settings: DeskSettings, fake: FakeArchidekt) -> list[Path]:
    """Fetch the meta as a sync does, then drop Moxfield's peer decks, as if that site were not fetched yet:
    every cache file the pool can read, one of them missing."""
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    folder = settings.cache / CACHE_FOLDER
    [moxfield] = folder.glob("moxfield-magda-*.json")
    files = sorted(folder.glob("*.json"))
    moxfield.unlink()
    assert len(files) >= 4
    return files


def test_a_meta_save_for_another_deck_leaves_the_kept_answers_of_this_one_alone(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched_meta_files(settings, fake)
    kept_views(desk)
    calls = count_calls(
        monkeypatch, desk_module, "gather_for", "deck_cut_rules", "weighted_shares", "analyse"
    )
    mana = count_calls(monkeypatch, Desk, "_worked_out_mana")
    polled = desk.stamps()["meta"]

    # A sync saving another commander's peer decks: a new file in the folder, then rewritten.
    other = settings.cache / CACHE_FOLDER / "archidekt-other-commander-4-12345678.json"
    other.write_text("{}", encoding="utf-8")
    rewritten = other.stat().st_mtime_ns + 1_000_000_000
    os.utime(other, ns=(rewritten, rewritten))
    kept_views(desk)

    assert sum(calls.values()) + sum(mana.values()) == 0
    # The page's own poll of the whole folder still sees the save.
    assert desk.stamps()["meta"] != polled


def test_a_save_of_any_file_the_deck_read_rebuilds_what_is_made_of_it(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = fetched_meta_files(settings, fake)
    kept_views(desk)
    calls = count_calls(monkeypatch, desk_module, "deck_cut_rules", "weighted_shares", "analyse")
    mana = count_calls(monkeypatch, Desk, "_worked_out_mana")
    # Moxfield's file is saved for the first time; a file saved for the first time changes the answer as
    # much as one rewritten.
    moxfield = settings.cache / CACHE_FOLDER / "moxfield-magda-brazen-outlaw-5-b5ce4edd.json"

    for number, path in enumerate([*files, moxfield], start=1):
        if path.exists():
            changed = path.stat().st_mtime_ns + 1_000_000_000
            os.utime(path, ns=(changed, changed))
        else:
            path.write_text("{}", encoding="utf-8")
        kept_views(desk)
        assert dict(calls) == dict.fromkeys(("deck_cut_rules", "weighted_shares", "analyse"), number), (
            path.name
        )
        assert dict(mana) == {"_worked_out_mana": number}, path.name


def test_the_gather_opens_only_meta_files_a_save_is_seen_for_and_never_lists_the_folder(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = fetched_meta_files(settings, fake)
    folder = settings.cache / CACHE_FOLDER
    touched: set[Path] = set()
    listed: list[str] = []
    opened = cast("Callable[..., Any]", Path.open)

    def spy_open(self: Path, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if folder in self.parents:
            touched.add(self)
        return opened(self, *args, **kwargs)

    def spy_listing(original: Callable[..., Any]) -> Callable[..., Any]:
        def listing(target: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            # POSIX listings also take an open directory's descriptor, which names no folder.
            if not isinstance(target, int) and Path(target) == folder:
                listed.append(str(target))
            return original(target, *args, **kwargs)

        return listing

    monkeypatch.setattr(Path, "open", spy_open)
    monkeypatch.setattr(os, "scandir", spy_listing(os.scandir))
    monkeypatch.setattr(os, "listdir", spy_listing(os.listdir))
    desk.meta(DECK)

    assert touched
    assert touched <= {*files, folder / "moxfield-magda-brazen-outlaw-5-b5ce4edd.json"}
    assert listed == []


def test_each_board_card_comes_with_the_deck_cards_it_could_replace(desk: Desk) -> None:
    desk.propose(DECK, "Lightning Bolt")
    [bolt] = items(desk.deck(DECK), "cards")
    assert bolt["origin"] is None
    targets = cast("list[Json]", bolt["targets"])
    assert targets
    assert {t["source"] for t in targets} == {"role"}
    assert all(str(t["reason"]).startswith(("same role", "fills no role")) for t in targets)
    assert "Magda, Brazen Outlaw" not in {t["name"] for t in targets}


def test_a_compiled_idea_with_no_deck_card_to_replace_comes_in_the_view_with_no_targets(
    settings: DeskSettings, desk: Desk
) -> None:
    deck = Workspace(settings.workspace).load(DECK)
    folder = Workspace(settings.workspace).folder_for(DECK)
    assert deck is not None
    assert folder is not None
    peers = [peer(i, ["Ancient Tomb"]) for i in range(1, 4)]
    with CardDb(settings.card_db) as db:
        compile_ideas(StoredDeck(folder, deck), meta_data([], peers), db, now=lambda: NOW)
    [tomb] = items(desk.deck(DECK), "cards")
    # What the page's uncut() picks up for the "No cut yet" panel: open, with nothing to replace.
    assert (tomb["name"], tomb["status"], tomb["origin"], tomb["targets"]) == (
        "Ancient Tomb",
        "open",
        "archidekt decks",
        [],
    )


def test_an_alike_or_tagged_idea_carries_its_pools_count_total_and_share(
    settings: DeskSettings, desk: Desk
) -> None:
    store = Workspace(settings.workspace)
    deck = store.load(DECK)
    folder = store.folder_for(DECK)
    assert deck is not None
    assert folder is not None
    (folder / "profile.toml").write_text(ALIKE, encoding="utf-8")
    alike = [peer(1, ["Arcane Signet"]), peer(2, ["Arcane Signet"]), peer(3, []), peer(4, [])]
    landfall = tag_pool("Landfall", ["Ancient Tomb"], ["Ancient Tomb"], ["Ancient Tomb"], [])
    with CardDb(settings.card_db) as db:
        compile_ideas(
            StoredDeck(folder, deck),
            meta_data([], []),
            db,
            now=lambda: NOW,
            adjacent=alike,
            tagged=[landfall],
        )
    desk.propose(DECK, "Lightning Bolt")
    cards = {c["name"]: c for c in items(desk.deck(DECK), "cards")}
    # The pool's own share, not the commander's lists': it is what the idea was chosen by (ADR 0028).
    assert cards["Arcane Signet"]["pool"] == {"count": 2, "total": 4, "share": 0.5}
    assert cards["Ancient Tomb"]["pool"] == {"count": 3, "total": 4, "share": 0.75}
    assert cards["Ancient Tomb"]["originTag"] == "Landfall"
    assert cards["Lightning Bolt"]["pool"] is None


def test_an_idea_card_without_stored_pool_numbers_sends_no_pool_whatever_its_reason_says(
    settings: DeskSettings, desk: Desk
) -> None:
    store = Workspace(settings.workspace)
    deck = store.load(DECK)
    folder = store.folder_for(DECK)
    assert deck is not None
    assert folder is not None
    with CardDb(settings.card_db) as db:
        service = BoardService(folder, deck, db, now=lambda: NOW)
        service.propose(
            "Arcane Signet", Actor.CMDR, reason="in 2 of 4 recent decks tagged Landfall", origin=Origin.TAGGED
        )
        service.propose("Ancient Tomb", Actor.CMDR, origin=Origin.ADJACENT, origin_pool=OriginPool(1, 3))
    cards = {c["name"]: c for c in items(desk.deck(DECK), "cards")}
    assert cards["Arcane Signet"]["pool"] is None
    assert cards["Ancient Tomb"]["pool"] == {"count": 1, "total": 3, "share": 0.3333}


def test_a_commit_whose_label_read_failed_says_so_in_its_answer(
    desk: Desk, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    monkeypatch.setattr(apply_module.time, "sleep", waits.append)
    fake.labels_status = 500
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, first_card_id(desk), "add", "Disruptor Flute", "")

    saved = desk.commit(DECK, reviewed(desk))

    assert saved["saved"] is True
    [warning] = names(saved, "warnings")
    assert warning.startswith("could not read your card labels (")
    assert warning.endswith("labelling in Archidekt's default colours")


def test_a_commit_that_read_the_labels_has_no_warnings(desk: Desk) -> None:
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, first_card_id(desk), "add", "Disruptor Flute", "")

    assert desk.commit(DECK, reviewed(desk))["warnings"] == []


def test_preview_and_commit_save_the_queued_cards(desk: Desk, fake: FakeArchidekt) -> None:
    desk.propose(DECK, "Arcane Signet")
    card_id = first_card_id(desk)
    desk.decide(DECK, card_id, "add", "Disruptor Flute", "")

    preview = desk.preview(DECK)
    assert [(c["mark"], c["name"]) for c in items(preview, "changes")] == [
        ("-", "Disruptor Flute"),
        ("+", "Arcane Signet"),
    ]
    assert (preview["before"], preview["after"], preview["problems"]) == (9, 9, [])
    assert "clears" not in preview
    # The fake Spellbook answers Ruthless for any list; the deck's bracket 5 allows it.
    bracket = cast("Json", preview["bracket"])
    assert (bracket["after"], bracket["afterLabel"], bracket["check"]) == (
        "4+",
        "Ruthless",
        {"notes": [], "causes": []},
    )
    assert not fake.card_writes()

    saved = desk.commit(DECK, str(preview["stamp"]))
    assert saved["saved"] is True
    assert saved["applied"] == ["Arcane Signet"]
    assert saved["snapshot"] == "before cmdr apply 2026-10-15 12:00:00 UTC"
    assert items(desk.deck(DECK), "cards")[0]["status"] == "applied"
    # The save leaves the Maybeboard cards on Archidekt as they were.
    assert {c["categories"][0] for c in fake.decks[DECK]["cards"]} >= {"Maybeboard"}
    assert [w["action"] for w in fake.card_writes()] == ["remove", "add"]


def queue_upcoming(settings: DeskSettings, desk: Desk, cut: str) -> None:
    """Put the made-up upcoming card on the board as the previews panel's move does, queued with a cut."""
    store = Workspace(settings.workspace)
    deck = store.load(DECK)
    folder = store.folder_for(DECK)
    assert deck is not None
    assert folder is not None
    with CardDb(settings.card_db) as db:
        BoardService(folder, deck, db, now=lambda: NOW).propose_preview(upcoming(), Actor.YOU)
    desk.decide(DECK, first_card_id(desk), "add", cut, "")


def test_preview_and_commit_save_an_upcoming_card_the_card_data_lacks_before_its_release(
    settings: DeskSettings, desk: Desk, fake: FakeArchidekt
) -> None:
    fake.extra_printings.append(upcoming())
    queue_upcoming(settings, desk, "Disruptor Flute")

    preview = desk.preview(DECK)

    assert [(c["mark"], c["name"]) for c in items(preview, "changes")] == [
        ("-", "Disruptor Flute"),
        ("+", "Dahar Master"),
    ]
    assert items(preview, "changes")[1]["text"] == "+ Dahar Master (TRK 157, no price) in Creature"
    assert preview["problems"] == []
    assert "Dahar Master: not in the card data yet; no price or bracket check" in names(preview, "warnings")
    assert not fake.card_writes()

    saved = desk.commit(DECK, str(preview["stamp"]))

    assert (saved["saved"], saved["applied"], saved["mismatches"]) == (True, ["Dahar Master"], [])
    assert [(w["action"], w["categories"]) for w in fake.card_writes()] == [
        ("remove", ["Stax"]),
        ("add", ["Creature"]),
    ]
    assert items(desk.deck(DECK), "cards")[0]["status"] == "applied"


def test_commit_of_an_upcoming_card_archidekt_does_not_know_yet_sends_nothing_and_says_so(
    settings: DeskSettings, desk: Desk, fake: FakeArchidekt
) -> None:
    queue_upcoming(settings, desk, "Disruptor Flute")

    answer = desk.commit(DECK, reviewed(desk))

    assert str(answer["error"]).startswith("Archidekt has no Dahar Master from TRK 157")
    assert str(answer["error"]).endswith("Nothing was changed")
    # Only the logins' token refreshes were sent: no snapshot and no card.
    assert {path for _, path, _, _ in fake.writes} == {"/api/rest-auth/token/refresh/"}
    assert items(desk.deck(DECK), "cards")[0]["status"] == "add"


def test_commit_without_a_login_says_how_to_sign_in_in_the_apps_words(
    settings: DeskSettings, fake: FakeArchidekt
) -> None:
    desk = make_desk(settings, fake, signed_in=False)
    desk.propose(DECK, "Arcane Signet")
    card_id = first_card_id(desk)
    desk.decide(DECK, card_id, "add", None, "")
    answer = desk.commit(DECK, reviewed(desk))
    assert answer == {
        "error": "not signed in to Archidekt as TESTER. Sign in to Archidekt.",
        "signInRequired": True,
    }
    assert not fake.card_writes()


def _commit(desk: Desk) -> Json:
    return desk.commit(DECK, "any")


def _set_label(desk: Desk) -> Json:
    return desk.set_label(DECK, "Battered Golem", "Getting")


def _mana_to_board(desk: Desk) -> Json:
    return desk.mana_to_board(DECK)


def deferred_desk(
    settings: DeskSettings,
    fake: FakeArchidekt,
    warm_up: Callable[[Callable[[], None]], object] | None = None,
) -> tuple[Desk, list[Callable[[], None]]]:
    """A desk whose sync waits in the returned list, as if still running until the test runs it."""
    pending: list[Callable[[], None]] = []
    desk = Desk(
        settings,
        client_factory=fake.client,
        token_store=MemoryTokenStore({"tester": REFRESH_TOKEN}),
        now=lambda: NOW,
        pacer_factory=lambda _: Pacer(0),
        background=pending.append,
        warm_up=warm_up,
    )
    return desk, pending


@pytest.mark.parametrize(
    ("call", "then"),
    [
        (_commit, "save"),
        (_set_label, "change the label"),
        (_mana_to_board, "add the swaps"),
    ],
)
def test_nothing_changes_the_deck_or_board_while_an_update_runs(
    settings: DeskSettings, fake: FakeArchidekt, call: Callable[[Desk], Json], then: str
) -> None:
    desk, pending = deferred_desk(settings, fake)
    desk.sync()
    assert len(pending) == 1
    assert call(desk) == {"error": f"Wait for Magda to finish syncing, then {then}."}
    assert not fake.card_writes()
    assert not (settings.workspace / "10000001-sample-deck" / "board.json").exists()


def _propose(desk: Desk) -> Json:
    return desk.propose(DECK, "Arcane Signet")


def _decide(desk: Desk) -> Json:
    return desk.decide(DECK, "any", "reject", None, "")


def _remove(desk: Desk) -> Json:
    return desk.remove(DECK, "any")


def _count(desk: Desk) -> Json:
    return desk.count(DECK, "Mountain", 1)


def _save_settings(desk: Desk) -> Json:
    return save(desk, [["Tempestra, Dame of Games"]], ["Stax"], tag_search=True, grace=[("Arcane Signet", 3)])


@pytest.mark.parametrize(
    ("call", "then"),
    [
        (_propose, "propose the card"),
        (_decide, "decide"),
        (_remove, "remove the card"),
        (_count, "change the count"),
        (_save_settings, "save the settings"),
    ],
)
def test_board_edits_and_settings_wait_while_an_update_runs(
    settings: DeskSettings, fake: FakeArchidekt, call: Callable[[Desk], Json], then: str
) -> None:
    desk, pending = deferred_desk(settings, fake)
    folder = settings.workspace / "10000001-sample-deck"
    desk.sync()
    assert len(pending) == 1
    assert call(desk) == {"error": f"Wait for Magda to finish syncing, then {then}."}
    assert not (folder / "board.json").exists()
    assert not (folder / "activity.jsonl").exists()
    # The sync writes the profile template for a deck without one (ADR 0039); the settings are not in it.
    profile = folder / "profile.toml"
    text = profile.read_text(encoding="utf-8") if profile.exists() else ""
    assert "Tempestra" not in text
    assert "Arcane Signet" not in text
    assert "\ntag_search = true" not in text


def probing[**P, R](real: Callable[P, R], probe: Callable[[], None]) -> Callable[P, R]:
    """`real`, run after `probe` has run at the point a write is under way."""

    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        probe()
        return real(*args, **kwargs)

    return call


SYNC_REFUSAL = {"error": "Wait for the save to finish, then sync."}


def queued_save(desk: Desk) -> str:
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, first_card_id(desk), "add", None, "")
    return reviewed(desk)


def test_a_sync_asked_for_during_a_save_is_refused_and_works_once_the_save_ends(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, pending = deferred_desk(settings, fake)
    stamp = queued_save(desk)
    during: list[Json] = []
    monkeypatch.setattr(
        desk_module, "save_board", probing(desk_module.save_board, lambda: during.append(desk.sync()))
    )
    assert desk.commit(DECK, stamp)["saved"] is True
    assert during == [SYNC_REFUSAL]
    assert pending == []
    assert desk.sync()["running"] is True
    assert len(pending) == 1


def test_a_save_that_fails_still_lets_the_next_sync_start(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, pending = deferred_desk(settings, fake)
    stamp = queued_save(desk)

    def broken() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(desk_module, "save_board", probing(desk_module.save_board, broken))
    assert desk.commit(DECK, stamp) == {"error": "Something went wrong; the details are in the log."}
    assert desk.sync()["running"] is True
    assert len(pending) == 1


def test_a_sync_asked_for_during_a_label_change_is_refused(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, pending = deferred_desk(settings, fake)
    during: list[Json] = []
    monkeypatch.setattr(
        desk_module, "set_label", probing(desk_module.set_label, lambda: during.append(desk.sync()))
    )
    _set_label(desk)
    assert during == [{"error": "Wait for the label change to finish, then sync."}]
    assert pending == []


def test_a_sync_asked_for_while_the_swaps_are_added_is_refused(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, pending = deferred_desk(settings, fake)
    during: list[Json] = []
    monkeypatch.setattr(
        desk_module, "mana_json", probing(desk_module.mana_json, lambda: during.append(desk.sync()))
    )
    _mana_to_board(desk)
    assert during == [{"error": "Wait for the swaps to finish, then sync."}]
    assert pending == []


def test_commit_refuses_a_board_that_changed_since_the_preview(desk: Desk, fake: FakeArchidekt) -> None:
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, first_card_id(desk), "add", None, "")
    stamp = reviewed(desk)
    desk.propose(DECK, "Lightning Bolt")
    assert desk.commit(DECK, stamp) == {
        "error": "The board changed after the preview; open Review again before saving."
    }
    assert not fake.card_writes()
    assert desk.commit(DECK, reviewed(desk))["saved"] is True


def test_without_a_username_previews_ask_to_sign_in(settings: DeskSettings, fake: FakeArchidekt) -> None:
    desk = make_desk(DeskSettings(settings.workspace, settings.card_db, None), fake)
    assert desk.preview(DECK) == {"error": "Sign in to Archidekt first."}


def test_unexpected_failures_are_logged_not_raised(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_folder: Path) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(desk_module, "read_board", broken)
    assert desk.decks() == {"error": "Something went wrong; the details are in the log."}


def test_settings_without_a_username_still_open(tmp_path: Path) -> None:
    env = {
        "CMDR_CONFIG": str(tmp_path / "config.toml"),
        "CMDR_CACHE_DIR": str(tmp_path / "cache"),
        "CMDR_WORKSPACE": str(tmp_path / "decks"),
    }
    settings = desk_settings(env, config=None, workspace=None, user=None)
    assert (settings.workspace, settings.user) == (tmp_path / "decks", None)
    assert settings.card_db == tmp_path / "cache" / CARD_DB_FILE


def test_the_meta_panel_reads_the_cache_without_building_an_http_client(
    settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fetch_meta(settings, fake)
    desk, builds = counting_desk(settings, fake)
    report = cast("Json", desk.meta(DECK)["report"])
    assert report["missing"]
    assert builds == []


def test_meta_reads_only_the_cache_and_a_sync_fills_it(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    assert desk.meta(DECK) == {"report": None}
    assert fake.topdeck.requests == []
    fetch_meta(settings, fake)
    asked = len(fake.topdeck.requests)
    fresh = desk.meta(DECK)
    report = cast("Json", fresh["report"])
    assert [m["name"] for m in cast("list[Json]", report["missing"])] == ["Mind Stone", "Jeska's Will"]
    assert len(fake.topdeck.requests) == asked
    assert {"keys", "stoppers", "untouched", "comboGroups"} <= set(fresh)
    # The fixture deck is bracket 5, whose meta includes the most-played commanders and their combos.
    assert fresh.get("cedh") is True
    assert [k["name"] for k in cast("list[Json]", fresh["keys"])][:1] == ["Magda, Brazen Outlaw"]
    board = items(desk.deck(DECK), "cards")
    # Jeska's Will, in 2 of the 6 lists, is under the Wilson bar.
    assert sorted((c["name"], c["source"], c["origin"]) for c in board) == [("Mind Stone", "cmdr", "meta")]
    # Its share, for ordering Considering: of the six lists with a decklist, Mind Stone is in the first five;
    # the sixth, 20th of 64, weighs 45 against the others' 310 (64+63+62+61+60).
    [stone] = board
    share = cast("Json", stone["share"])
    assert (share["count"], share["total"]) == (5, 6)
    assert share["share"] == pytest.approx(310 / 355, abs=1e-4)
    desk.meta(DECK)
    assert len(items(desk.deck(DECK), "cards")) == len(board)


def test_a_sync_asked_for_during_a_board_edit_or_settings_save_is_refused(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, pending = deferred_desk(settings, fake)
    desk.propose(DECK, "Arcane Signet")
    card_id = first_card_id(desk)
    during: list[Json] = []

    def probe() -> None:
        during.append(desk.sync())

    board_service = desk_module.BoardService
    for method in ("propose", "decide", "remove"):
        monkeypatch.setattr(board_service, method, probing(getattr(board_service, method), probe))
    monkeypatch.setattr(desk_module, "save_settings", probing(desk_module.save_settings, probe))
    desk.propose(DECK, "Chaos Warp")
    desk.decide(DECK, card_id, "reject", None, "")
    desk.remove(DECK, card_id)
    _save_settings(desk)
    assert during == [
        {"error": "Wait for the proposal to finish, then sync."},
        {"error": "Wait for the decision to finish, then sync."},
        {"error": "Wait for the removal to finish, then sync."},
        {"error": "Wait for the settings save to finish, then sync."},
    ]
    assert pending == []


def view_scores(settings: DeskSettings) -> dict[int, float]:
    return ViewScores(settings.cache / "views.json", lambda: NOW).scores()


def test_opening_a_deck_adds_one_to_its_view_score_and_reloading_it_adds_nothing(
    desk: Desk, settings: DeskSettings
) -> None:
    assert desk.open_deck(DECK) == {}
    desk.deck(DECK)
    desk.deck(DECK)
    assert view_scores(settings) == {DECK: 1.0}
    desk.open_deck(DECK)
    assert view_scores(settings) == {DECK: 2.0}


def test_the_page_picks_no_deck_for_the_user() -> None:
    web = Path(str(resources.files("commander") / "web"))
    script = (web / "deck.js").read_text(encoding="utf-8")
    assert "openDeck(state.decks[0]" not in script
    assert "pick-deck" not in page_html()
    # Only a click opens a deck, and each opening is reported to the bridge as a view.
    assert script.count('api("open_deck", id)') == 1


def test_opening_a_deck_that_is_not_there_scores_nothing(desk: Desk, settings: DeskSettings) -> None:
    answer = desk.open_deck(999)
    assert "press Sync" in str(answer["error"])
    assert view_scores(settings) == {}


EXTRA_DECKS = (20001, 20002, 20003)


def with_extra_decks(settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json) -> None:
    """Three more decks in the workspace, which sort after the fixture deck."""
    for deck_id in EXTRA_DECKS:
        deck = copy.deepcopy(raw_deck)
        deck["id"], deck["name"] = deck_id, f"Deck {deck_id}"
        fake.put(deck)
    home = settings.workspace.parent
    assert (
        run(["sync", "--no-cards", "--no-ideas", "--workspace", str(settings.workspace)], home, fake).code
        == 0
    )


def sync_with_stubs(
    desk: Desk,
    pending: list[Callable[[], None]],
    monkeypatch: pytest.MonkeyPatch,
    after_gather: Callable[[int], None] = lambda _: None,
) -> StubbedReads:
    """Run the sync the desk is holding back, with the network reads of the ideas phase replaced."""
    reads = stub_meta(monkeypatch, after_gather)

    def download(*_: object, **__: object) -> CardRefresh:
        return DOWNLOADED

    monkeypatch.setattr(syncrun, "refresh_card_db", download)
    desk.sync()
    [start] = pending
    start()
    assert desk.sync_status()["failed"] is False
    return reads


def test_a_sync_fetches_the_deck_open_in_the_app_first_then_the_rest_by_views(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    desk.open_deck(20003)
    desk.open_deck(20003)
    desk.open_deck(20002)
    # 20002 is open, so it goes first; 20003 has two views and the others none.
    assert sync_with_stubs(desk, pending, monkeypatch).request_order() == [20002, 20003, DECK, 20001]


def test_a_sync_without_an_open_deck_goes_by_views(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    ViewScores(settings.cache / "views.json", lambda: NOW).record_open(20001)
    assert sync_with_stubs(desk, pending, monkeypatch).request_order() == [20001, DECK, 20002, 20003]


def warming_desk(settings: DeskSettings, fake: FakeArchidekt) -> tuple[Desk, list[Callable[[], None]]]:
    """A desk whose warm-up waits in the returned list until the test runs it."""
    jobs: list[Callable[[], None]] = []
    desk = Desk(
        settings,
        client_factory=fake.client,
        token_store=MemoryTokenStore({"tester": REFRESH_TOKEN}),
        now=lambda: NOW,
        pacer_factory=lambda _: Pacer(0),
        warm_up=jobs.append,
    )
    return desk, jobs


def test_the_first_deck_view_queues_one_warm_up_that_leaves_every_deck_as_a_cold_view_makes_it(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, jobs = warming_desk(settings, fake)
    assert jobs == []
    desk.deck(DECK)
    desk.deck(DECK)
    assert len(jobs) == 1

    jobs[0]()
    calls = count_calls(
        monkeypatch, desk_module, "deck_cut_rules", "weighted_shares", "read_previews", "gather_for"
    )
    warmed = {deck_id: desk.deck(deck_id) for deck_id in EXTRA_DECKS}
    cold = make_desk(settings, fake)

    assert sum(calls.values()) == 0
    assert warmed == {deck_id: cold.deck(deck_id) for deck_id in EXTRA_DECKS}


def test_the_warm_up_goes_by_the_decks_in_the_lists_order(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, jobs = warming_desk(settings, fake)
    desk.deck(DECK)
    order: list[int] = []
    rules_for = desk_module.deck_cut_rules

    def spy(deck: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        order.append(deck.id)
        return rules_for(deck, *args, **kwargs)

    monkeypatch.setattr(desk_module, "deck_cut_rules", spy)
    jobs[0]()

    assert order == [int(row["id"]) for row in items(desk.decks(), "decks") if row["id"] != DECK]


def test_the_warm_up_waits_for_a_bridge_call_that_runs_and_goes_on_once_it_ends(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, jobs = warming_desk(settings, fake)
    desk.deck(DECK)
    in_call, release, warming = threading.Event(), threading.Event(), threading.Event()
    rules_for = desk_module.deck_cut_rules

    def blocked() -> Json:
        in_call.set()
        assert release.wait(WAIT_SECONDS)
        return {}

    def spy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        warming.set()
        return rules_for(*args, **kwargs)

    monkeypatch.setattr(desk, "_sync_json", blocked)
    monkeypatch.setattr(desk_module, "deck_cut_rules", spy)
    call = threading.Thread(target=desk.account)
    call.start()
    assert in_call.wait(WAIT_SECONDS)
    warm = threading.Thread(target=jobs[0])
    warm.start()

    assert not warming.wait(0.3)
    release.set()
    call.join(WAIT_SECONDS)
    assert warming.wait(WAIT_SECONDS)
    warm.join(WAIT_SECONDS)
    assert not warm.is_alive()


def test_closing_the_desk_stops_the_warm_up_before_its_next_deck_and_queues_no_more(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, jobs = warming_desk(settings, fake)
    desk.deck(DECK)
    monkeypatch.setattr(desk_module, "WARM_CLOSE_SECONDS", 0)
    started: list[object] = []
    rules_for = desk_module.deck_cut_rules

    def spy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        started.append(args[0])
        desk.close()
        return rules_for(*args, **kwargs)

    monkeypatch.setattr(desk_module, "deck_cut_rules", spy)
    jobs[0]()
    assert len(started) == 1

    desk.deck(DECK)
    assert len(jobs) == 1


def test_the_warm_up_queues_again_when_a_sync_ends(
    settings: DeskSettings, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs: list[Callable[[], None]] = []
    desk, pending = deferred_desk(settings, fake, warm_up=jobs.append)
    sync_with_stubs(desk, pending, monkeypatch)
    assert len(jobs) == 1

    jobs[0]()
    desk.deck(DECK)
    assert len(jobs) == 2


def test_the_warm_up_leaves_the_card_data_alone_until_the_sync_has_put_it_in_place(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An open reader of the card data makes the sync's swap of it fail on Windows.
    with_extra_decks(settings, fake, raw_deck)
    jobs: list[Callable[[], None]] = []
    desk, pending = deferred_desk(settings, fake, warm_up=jobs.append)
    stub_meta(monkeypatch)
    calls = count_calls(monkeypatch, desk_module, "deck_cut_rules")
    during: list[int] = []

    def download(*_: object, **__: object) -> CardRefresh:
        desk.deck(DECK)
        [warm] = jobs
        before = calls["deck_cut_rules"]
        warm()
        during.append(calls["deck_cut_rules"] - before)
        return DOWNLOADED

    monkeypatch.setattr(syncrun, "refresh_card_db", download)
    desk.sync()
    [start] = pending
    start()

    assert during == [0]
    [_, after_sync] = jobs
    after_sync()
    assert calls["deck_cut_rules"] == 1 + len(EXTRA_DECKS)


def test_a_new_commander_reads_its_own_meta_though_no_cached_answer_changed(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch_meta(settings, fake)
    desk = make_desk(settings, fake)
    assert "error" not in desk.meta(DECK)
    for entry in raw_deck["cards"]:
        name = entry["card"]["oracleCard"]["name"]
        if name == "Magda, Brazen Outlaw":
            entry["categories"] = ["Creature"]
        elif name == "Tempestra, Dame of Games":
            entry["categories"] = ["Commander"]
    raw_deck["updatedAt"] = "2030-01-01T00:00:00.000000Z"
    fake.put(raw_deck)
    sync = ["sync", "--no-cards", "--no-ideas", "--workspace", str(settings.workspace)]
    assert run(sync, settings.workspace.parent, fake).code == 0
    calls = count_calls(monkeypatch, desk_module, "gather_for")

    desk.meta(DECK)
    assert calls["gather_for"] == 1


def test_the_traffic_lets_a_waiter_through_once_no_call_runs_or_it_is_told_to_stop() -> None:
    traffic = desk_module.Traffic()
    stop = threading.Event()
    assert traffic.wait_idle(stop)

    through = threading.Event()
    with traffic.call():
        waiter = threading.Thread(target=lambda: through.set() if traffic.wait_idle(stop) else None)
        waiter.start()
        assert not through.wait(0.3)
    assert through.wait(WAIT_SECONDS)
    waiter.join(WAIT_SECONDS)

    stop.set()
    with traffic.call():
        assert not traffic.wait_idle(stop)


def test_the_apps_sync_pulls_a_private_deck_and_a_later_signed_out_one_warns_and_keeps_it(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    private_id = 10000003
    fake.put({**raw_deck, "id": private_id, "name": "Private test"})
    fake.private.add(private_id)
    desk, pending = deferred_desk(settings, fake)
    sync_with_stubs(desk, pending, monkeypatch)
    assert Workspace(settings.workspace).load(private_id) is not None
    assert desk.sync_status()["warnings"] == []

    signed_out = Desk(
        settings,
        client_factory=fake.client,
        token_store=MemoryTokenStore(),
        now=lambda: NOW,
        pacer_factory=lambda _: Pacer(0),
        background=pending.append,
    )
    pending.clear()
    signed_out.sync()
    [start] = pending
    start()

    assert signed_out.sync_status()["warnings"] == [
        "Not signed in to Archidekt: private and unlisted decks were not updated"
    ]
    assert Workspace(settings.workspace).load(private_id) is not None


def test_a_deck_opened_during_the_sync_goes_first_for_the_requests_still_waiting(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    desk.open_deck(20001)

    def open_another_during_the_first_fetch(deck_id: int) -> None:
        if deck_id == 20001:
            desk.open_deck(20003)

    reads = sync_with_stubs(desk, pending, monkeypatch, open_another_during_the_first_fetch)
    # 20003 was opened last, so it goes ahead of 20001, which was open when the sync started.
    assert reads.request_order() == [20003, 20001, DECK, 20002]
    assert view_scores(settings) == {20001: 1.0, 20003: 1.0}


def test_the_sync_status_shows_every_deck_fetching_while_they_read_and_nothing_after(
    settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_extra_decks(settings, fake, raw_deck)
    desk, pending = deferred_desk(settings, fake)
    desk.open_deck(20002)
    seen: list[object] = []
    # Each read waits for the other three to be under way, and for the snapshot, so none is done by then.
    all_reading = threading.Barrier(4, timeout=30)
    snapshot_taken = threading.Barrier(4, timeout=30)

    def snapshot(deck_id: int) -> None:
        all_reading.wait()
        if deck_id == DECK:
            seen.append(desk.sync_status()["decks"])
        snapshot_taken.wait()

    sync_with_stubs(desk, pending, monkeypatch, snapshot)
    assert seen == [{str(deck_id): "fetching" for deck_id in (DECK, *EXTRA_DECKS)}]
    assert desk.sync_status()["decks"] == {}


def test_the_share_pill_takes_the_colour_of_the_origin_the_idea_is_credited_to() -> None:
    css = (WEB / "app.css").read_text(encoding="utf-8")
    for key in ("meta", "decks", "adjacent", "tagged", "none"):
        assert f".origin-{key} {{ --origin: var(--origin-{key}); }}" in css
    pill = css.split(".share-pill {", 1)[1].split("}", 1)[0]
    assert "background: var(--origin);" in pill
    assert "color: var(--on-origin);" in pill


def hex_of(css: str, token: str) -> str:
    found = re.search(rf"{re.escape(token)}:\s*(#[0-9a-fA-F]{{6}})\s*;", css)
    assert found is not None, token
    return found.group(1)


def luminance(colour: str) -> float:
    def channel(index: int) -> float:
        value = int(colour[1 + 2 * index : 3 + 2 * index], 16) / 255
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(0) + 0.7152 * channel(1) + 0.0722 * channel(2)


def contrast(a: str, b: str) -> float:
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


ORIGIN_TOKENS = ("--origin-meta", "--origin-decks", "--origin-adjacent", "--origin-tagged", "--origin-none")


def test_every_origin_colour_has_light_and_dark_values_that_pass_contrast_on_the_tile_and_text() -> None:
    css = (WEB / "app.css").read_text(encoding="utf-8")
    light, dark = css.split("@media (prefers-color-scheme: dark)", 1)
    dark = dark.split("* { box-sizing", 1)[0]
    for theme in (light, dark):
        # The tile is on --surface, or on --selected while open.
        tiles = [hex_of(theme, "--surface"), hex_of(theme, "--selected")]
        ink = hex_of(theme, "--on-origin")
        for token in ORIGIN_TOKENS:
            fill = hex_of(theme, token)
            assert contrast(fill, ink) >= 4.5, token
            assert all(contrast(fill, tile) >= 3.0 for tile in tiles), token
    assert len({hex_of(light, t) for t in ORIGIN_TOKENS}) == len(ORIGIN_TOKENS)
    assert len({hex_of(dark, t) for t in ORIGIN_TOKENS}) == len(ORIGIN_TOKENS)


def test_no_cut_yet_is_a_side_panel_between_considering_and_meta_not_a_fold() -> None:
    html = page_html()
    assert '<details id="uncut"' not in html
    panel = html.split('<section id="uncut" class="panel" aria-labelledby="h-uncut" hidden>', 1)[1]
    panel = panel.split("</section>", 1)[0]
    toggle = 'id="h-uncut" class="panel-toggle disclosure" type="button" aria-expanded="false"'
    assert toggle + ' aria-controls="uncut-body"' in panel
    assert 'No cut yet <span class="count" id="count-uncut"></span>' in panel
    assert '<div id="uncut-body" class="panel-body" hidden>' in panel
    assert '<div id="list-uncut" class="cards" role="list"></div>' in panel
    assert html.index('id="h-considering"') < html.index('id="h-uncut"') < html.index('id="h-meta"')


def test_a_land_on_the_maybeboard_is_not_in_the_deck_so_the_mana_tab_may_offer_it(
    tmp_path: Path, raw_deck: Json, card_db_file: Path
) -> None:
    raw_deck["cards"].append(card_entry(7_000_000_001, "Ancient Tomb", ["Maybeboard"]))
    deck = parse_deck(raw_deck)
    with CardDb(card_db_file) as db:
        options, _ = desk_module.land_options(db, deck, tmp_path)
    assert "Ancient Tomb" in {option.mana.name for option in options}


def test_the_decklist_shows_queued_count_changes_and_adds_with_the_stats_before_and_after(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, tmp_path: Path
) -> None:
    for entry in fake.decks[DECK]["cards"]:
        if entry["card"]["oracleCard"]["name"] in {"Disruptor Flute", "Mountain"}:
            entry["label"] = "Don't Have,#f47373"
    fake.decks[DECK]["updatedAt"] = "2026-10-16T10:00:00.000000Z"
    assert (
        run(["sync", "--no-cards", "--no-ideas", "--workspace", str(settings.workspace)], tmp_path, fake).code
        == 0
    )
    # Magda (2) 7.63, Battered Golem (3) 0.35, Disruptor Flute (2) 2.17 and six Mountains at 0.12 each; the
    # Flute and the Mountains are Don't Have: 7 cards, 2.17 + 6 x 0.12 = 2.89. Spells average 7 / 3.
    saved = {"cards": 9, "dontHave": 7, "dontHaveCents": 289, "dontHaveUnpriced": 0, "averageManaValue": 2.33}
    view = desk.deck(DECK)
    assert view["stats"] == {"saved": saved, "after": saved}
    assert view["categories"] == ["Combo Pieces", "Land", "Stax"]

    assert desk.count(DECK, "Mountain", 1) == {
        "change": {
            "name": "Mountain",
            "was": 6,
            "count": 7,
            "by": "you",
            "at": "2026-10-15T12:00:00+00:00",
            "category": None,
        }
    }
    desk.count(DECK, "Battered Golem", -1)
    signet = str(cast("Json", desk.propose(DECK, "Arcane Signet")["card"])["id"])
    assert "error" not in desk.decide(DECK, signet, "add", None, "", "Ramp")
    assert desk.count(DECK, "Disruptor Flute", 1) == {"error": "Commander allows one Disruptor Flute"}

    view = desk.deck(DECK)
    assert view["pending"] == 3
    # Golem out, a seventh Mountain (still Don't Have) and Arcane Signet (2, cheapest 0.30) as Don't Have:
    # 10 cards, 9 Don't Have at 2.17 + 7 x 0.12 + 0.30 = 3.31, spells Magda, Flute and Signet at 2 each.
    after = {"cards": 10, "dontHave": 9, "dontHaveCents": 331, "dontHaveUnpriced": 0, "averageManaValue": 2.0}
    assert view["stats"] == {"saved": saved, "after": after}
    grid = {c["name"]: c for g in items(view, "grid") for c in cast("list[Json]", g["cards"])}
    shown = {
        name: (grid[name]["pending"], grid[name]["more"], grid[name]["less"])
        for name in ("Mountain", "Battered Golem", "Disruptor Flute", "Magda, Brazen Outlaw", "Arcane Signet")
    }
    assert shown == {
        "Mountain": ({"kind": "count", "was": 6, "count": 7}, True, True),
        "Battered Golem": ({"kind": "count", "was": 1, "count": 0}, True, False),
        "Disruptor Flute": (None, False, True),
        "Magda, Brazen Outlaw": (None, False, False),
        "Arcane Signet": ({"kind": "add", "id": signet}, False, False),
    }
    artifacts = next(g for g in items(view, "grid") if g["name"] == "Artifact")
    assert [c["name"] for c in cast("list[Json]", artifacts["cards"])] == ["Arcane Signet", "Disruptor Flute"]
    assert (grid["Arcane Signet"]["category"], grid["Arcane Signet"]["label"]) == ("Ramp", "Don't Have")
    [board_signet] = items(view, "cards")
    assert board_signet["typeCategory"] == "Artifact"


def test_a_count_moves_one_copy_at_a_time(desk: Desk) -> None:
    assert desk.count(DECK, "Mountain", 2) == {"error": "a count moves by one copy, not 2"}


def test_minus_on_a_maybeboard_card_queues_it_to_come_off_and_plus_puts_it_back(desk: Desk) -> None:
    def hoverbike() -> Json:
        aside = next(g for g in items(desk.deck(DECK), "grid") if g["key"] == "outside:Maybeboard")
        return next(c for c in cast("list[Json]", aside["cards"]) if c["name"] == "High-Speed Hoverbike")

    assert desk.count(DECK, "High-Speed Hoverbike", -1, "Maybeboard") == {
        "change": {
            "name": "High-Speed Hoverbike",
            "was": 1,
            "count": 0,
            "by": "you",
            "at": "2026-10-15T12:00:00+00:00",
            "category": "Maybeboard",
        }
    }
    view = desk.deck(DECK)
    assert view["pending"] == 1
    card = hoverbike()
    assert (card["pending"], card["more"], card["less"]) == (
        {"kind": "count", "was": 1, "count": 0},
        True,
        False,
    )
    # The deck's own grid knows nothing of it: no card in the deck has a change.
    deck_cards = [c for g in items(view, "grid") if g["inDeck"] for c in cast("list[Json]", g["cards"])]
    assert all(c["pending"] is None for c in deck_cards)

    assert desk.count(DECK, "High-Speed Hoverbike", 1, "Maybeboard") == {"change": None}
    assert (hoverbike()["pending"], desk.deck(DECK)["pending"]) == (None, 0)


def css_rule(selector: str) -> str:
    """The body of the app.css rule whose selector list holds `selector`."""
    css = (resources.files("commander") / "web" / "app.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    rules = dict(re.findall(r"([^{}]+)\{([^{}]*)\}", css))
    return next(body for name, body in rules.items() if selector in [s.strip() for s in name.split(",")])


def test_panel_titles_are_sentence_case_disclosure_rows_and_the_meta_sub_toggles_share_their_knob() -> None:
    toggle = css_rule(".panel-toggle")
    assert "min-height: 52px" in toggle
    assert "font-size: var(--text-m)" in toggle
    assert "text-transform" not in toggle
    assert "text-transform" not in css_rule(".disclosure")
    # Open, the title row and the body are one card on the surface fill, and the pointer still tints the row.
    assert "background: var(--surface)" in css_rule('.panel:has(.panel-toggle[aria-expanded="true"])')
    assert "background: transparent" in css_rule('.panel-toggle[aria-expanded="true"]')
    assert "background: var(--surface-2)" in css_rule('.panel-toggle[aria-expanded="true"]:hover')
    assert "color: var(--accent-hover)" in css_rule(".meta-section > summary:hover")
    assert "width: 24px" in css_rule(".meta-section > summary .knob")
    assert "rotate(180deg)" in css_rule('[aria-expanded="true"] > .knob svg')
    assert "rotate(180deg)" in css_rule("details[open] > summary > .knob svg")
    assert "▸" not in (resources.files("commander") / "web" / "app.css").read_text(encoding="utf-8")
    html = page_html()
    assert 'class="disclosure"' not in html
    for toggle_id, body_id in [
        ("h-considering", "considering-body"),
        ("h-uncut", "uncut-body"),
        ("h-meta", "meta-panel"),
    ]:
        assert (
            f'id="{toggle_id}" class="panel-toggle disclosure" type="button" aria-expanded="false" '
            f'aria-controls="{body_id}"'
        ) in html
        assert f'<div id="{body_id}" class="panel-body" hidden>' in html


def test_group_rows_are_full_width_tinted_rows_whose_knob_turns_over_when_the_group_is_open() -> None:
    row = css_rule(".disclosure")
    assert "width: 100%" in row
    assert "background: var(--surface-2)" in row
    assert "border-radius: var(--radius)" in row
    assert "background: var(--surface-3)" in css_rule(".disclosure:hover")
    assert "background: transparent" in css_rule('.group-toggle[aria-expanded="true"]')
    assert "background: var(--surface-2)" in css_rule('.group-toggle[aria-expanded="true"]:hover')
    knob = css_rule(".knob")
    assert "width: 28px" in knob
    assert "height: 28px" in knob
    assert "background: var(--surface)" in knob
    assert "rotate(180deg)" in css_rule('[aria-expanded="true"] > .knob svg')
    assert "var(--ease)" in css_rule(".knob svg")


def test_the_rail_tabs_are_pills_with_the_open_one_filled_in_the_accent() -> None:
    tab = css_rule(".rail-toggle")
    assert "border-radius: var(--radius-pill)" in tab
    assert "text-transform" not in tab
    assert "letter-spacing" not in tab
    open_tab = css_rule('.rail-toggle[aria-expanded="true"]')
    assert "background: var(--accent-soft)" in open_tab
    assert "color: var(--accent-ink)" in open_tab
    assert "box-shadow" not in open_tab
    assert "background: var(--surface-2)" in css_rule(".activity.open .rail-tabs")
    assert "writing-mode: vertical-rl" in css_rule(".activity:not(.open) .rail-toggle")


def test_the_deck_name_alone_is_serif_and_the_card_sizes_are_one_pill_control_on_a_rounded_pane() -> None:
    css = (resources.files("commander") / "web" / "app.css").read_text(encoding="utf-8")
    name = css_rule(".deck-short")
    assert "var(--text-display)" in name
    assert "600" in name
    assert css.count("var(--serif)") == 1
    assert "var(--serif)" in name
    pane = css_rule(".grid-pane")
    assert "background: var(--surface)" in pane
    assert "border-radius: var(--radius-l) var(--radius-l) 0 0" in pane
    assert "border-left" not in css_rule(".activity")
    assert "border" not in css_rule(".panel-toggle")
    assert "background: var(--surface-2)" in css_rule(".segmented")
    assert "border-radius: var(--radius-pill)" in css_rule(".segmented")
    assert "box-shadow: var(--shadow-thumb)" in css_rule('.segmented button[aria-pressed="true"]')
    opening = '<div class="segmented" role="group" aria-label="Card size">'
    group = page_html().split(opening, 1)[1].split("</div>", 1)[0]
    assert re.findall(r'data-size="(.)"', group) == ["s", "m", "l"]


def test_a_considering_tiles_long_name_and_type_line_stay_inside_the_room_left_of_its_reject_button() -> None:
    # An auto column grows to the type line's unwrapped width (measured in Edge: 279px in a 217px body).
    assert "grid-template-columns: minmax(0, 1fr)" in css_rule(".card-body")
    # The card keeps --icon-button plus a gap each side for the button; a plain .button is 36px wide.
    assert "padding-right: calc(var(--icon-button) + 2 * var(--space-2))" in css_rule(".card")
    assert "min-width: var(--icon-button)" in css_rule(".reject")
    assert "right: var(--space-2)" in css_rule(".reject")


def test_each_grid_row_shows_three_tenths_of_a_card_so_the_pointer_lands_on_the_card_meant() -> None:
    # Usability test: at 0.24 people often hovered the card one row under the one they meant.
    assert re.search(r"--peek: calc\(var\(--card-h\) \* 0\.3\);", css_rule(":root"))


def test_a_card_stays_lifted_after_a_click_only_while_the_pointer_is_on_it() -> None:
    # A clicked + or - keeps focus, so :focus-within kept the card lifted and its buttons shown until another
    # card was picked; keyboard focus (:focus-visible) still lifts it.
    assert css_rule(".gcard:has(:focus-visible)") == css_rule(".gcard:hover")
    assert "z-index: 3" in css_rule(".gcard:hover")
    assert "opacity: 1" in css_rule(".count-tools:has(:focus-visible)")
    css = (resources.files("commander") / "web" / "app.css").read_text(encoding="utf-8")
    assert ":focus-within" not in css


def test_scrollbars_are_hidden_everywhere_while_scrolling_stays() -> None:
    assert "scrollbar-width: none" in css_rule("*")
    assert "display: none" in css_rule("::-webkit-scrollbar")


REFUSAL = "TopDeck refused the key (HTTP 401); check it in the TopDeck panel"


def test_the_meta_panel_gets_topdecks_reason_after_a_refused_fetch(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, memory_keyring: MemoryKeyring
) -> None:
    memory_keyring.secrets[(TOPDECK_SERVICE, "api-key")] = "a-wrong-key"
    deck = Workspace(settings.workspace).load(DECK)
    assert deck is not None
    with fake.client() as http:
        sources = meta_sources(http, lambda _: Pacer(0), "TESTER", MetaSettings(), settings.cache)
        gather_for(deck, sources, settings.cache, now=lambda: NOW, refresh=False)
    answer = desk.meta(DECK)
    assert answer["unavailable"] == REFUSAL


def test_the_meta_panel_says_when_no_topdeck_key_is_saved(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, memory_keyring: MemoryKeyring
) -> None:
    memory_keyring.secrets.clear()
    deck = Workspace(settings.workspace).load(DECK)
    assert deck is not None
    with fake.client() as http:
        sources = meta_sources(http, lambda _: Pacer(0), "TESTER", MetaSettings(), settings.cache)
        gather_for(deck, sources, settings.cache, now=lambda: NOW, refresh=False)
    assert desk.meta(DECK)["unavailable"] == NO_KEY_MESSAGE


def test_the_meta_panel_names_no_reason_when_nothing_was_fetched_yet(desk: Desk) -> None:
    assert desk.meta(DECK) == {"report": None}


def unset_the_bracket(settings: DeskSettings, fake: FakeArchidekt, tmp_path: Path, *sync_flags: str) -> None:
    """Take the bracket off the deck on Archidekt and pull it, with the ideas phase unless told not to."""
    del fake.decks[DECK]["edhBracket"]
    fake.decks[DECK]["updatedAt"] = "2026-10-16T10:00:00.000000Z"
    command = ["sync", "--no-cards", *sync_flags, "--workspace", str(settings.workspace)]
    assert run(command, tmp_path, fake).code == 0


def test_the_deck_view_of_an_unset_deck_carries_its_estimates_lowest_bracket_from_the_cache_alone(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, tmp_path: Path
) -> None:
    unset_the_bracket(settings, fake, tmp_path, "--no-ideas")
    before = desk.deck(DECK)
    # No estimate is cached, and a deck view never asks Spellbook for one: the deck stays unset.
    assert (before["bracket"], before.get("effectiveBracket")) == (None, None)
    assert fake.spellbook.bodies == []
    # The bracket panel asks (the fake says Ruthless 4+) and caches; the next view reads that.
    asked = desk.bracket(DECK)
    assert asked.get("effectiveBracket") == 4
    after = desk.deck(DECK)
    assert (after["bracket"], after.get("effectiveBracket")) == (None, 4)
    assert len(fake.spellbook.bodies) == 1


def test_review_marks_an_unset_decks_adds_by_its_cached_estimate(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, tmp_path: Path
) -> None:
    unset_the_bracket(settings, fake, tmp_path, "--no-ideas")
    will = str(cast("Json", desk.propose(DECK, "Jeska's Will")["card"])["id"])
    assert "error" not in desk.decide(DECK, will, "add", "Battered Golem", "")
    # No estimate cached yet: an unset deck has no bracket to lift.
    assert [c["text"] for c in items(desk.preview(DECK), "changes")][-1] == (
        "+ Jeska's Will (MKC 156, €33.80) in Sorcery"
    )

    # The bracket panel caches Core 2+; a first game changer lifts a bracket 2 deck to 3.
    fake.spellbook.answer["bracketTag"] = "C"
    assert desk.bracket(DECK).get("effectiveBracket") == 2
    assert [c["text"] for c in items(desk.preview(DECK), "changes")][-1] == (
        "+ Jeska's Will (MKC 156, €33.80) in Sorcery  ! bracket 3+ (game changer)"
    )


def test_a_set_bracket_is_the_decks_effective_bracket_whatever_the_estimate_says(
    desk: Desk, fake: FakeArchidekt
) -> None:
    asked = desk.bracket(DECK)
    view = desk.deck(DECK)
    # The fixture deck is set to 5 on Archidekt and the fake estimate is Ruthless 4+.
    assert asked.get("effectiveBracket") == 5
    assert (view["bracket"], view.get("effectiveBracket")) == (5, 5)
    assert len(fake.spellbook.bodies) == 1


def test_the_meta_panel_of_an_unset_deck_estimated_4_shows_its_lists_and_recent_decks_not_the_field(
    desk: Desk, settings: DeskSettings, fake: FakeArchidekt, raw_deck: Json, tmp_path: Path
) -> None:
    fake.topdeck.events = [*magda_events(), *kinnan_events()]
    fake.peer_page = deck_page([peer_row(PEER_ID, "someone", 600)])
    fake.put({**copy.deepcopy(raw_deck), "id": PEER_ID, "owner": {"id": 5, "username": "someone"}})
    unset_the_bracket(settings, fake, tmp_path)
    answer = desk.meta(DECK)
    report = cast("Json", answer["report"])
    # Bracket 4 reads the commander's tournament lists and its recent Archidekt decks (ADR 0027).
    assert [m["name"] for m in cast("list[Json]", report["missing"])] == ["Mind Stone", "Jeska's Will"]
    assert [p["id"] for p in cast("list[Json]", report["peers"])] == [PEER_ID]
    # Not the most-played commanders or their combos, which bracket 5 reads; that is no failure to report.
    assert answer.get("cedh") is False
    assert "unavailable" not in answer
    assert answer["comboGroups"] == []
    assert answer["stoppers"] == []


DESK_LOG = "commander.desk"


def logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == DESK_LOG and r.levelno >= logging.INFO]


type PhaseReport = Callable[[str], None]
type DeckReport = Callable[[int, FetchState], None]


def stubbed_sync(
    desk: Desk,
    pending: list[Callable[[], None]],
    monkeypatch: pytest.MonkeyPatch,
    clock: list[datetime],
    during: Callable[[], None] = lambda: None,
) -> None:
    """Run the sync the desk is holding back with a run_sync that reports a phase, lets `during` act while
    it runs, takes 130 seconds by the clock and finishes."""

    def run_sync(*_: object, on_progress: PhaseReport, on_deck: DeckReport, **__: object) -> SyncOutcome:
        on_progress("Archidekt: recent Magda decks")
        on_deck(DECK, FetchState.FETCHING)
        clock[0] += timedelta(seconds=125)
        during()
        clock[0] += timedelta(seconds=5)
        return SyncOutcome([], CardStatus(CardState.SKIPPED, "dry run"), None)

    monkeypatch.setattr(desk_module, "run_sync", run_sync)
    desk.sync()
    [start] = pending
    start()


def clocked_desk(
    settings: DeskSettings, fake: FakeArchidekt
) -> tuple[Desk, list[Callable[[], None]], list[datetime]]:
    pending: list[Callable[[], None]] = []
    clock = [NOW]
    desk = Desk(
        settings,
        client_factory=fake.client,
        token_store=MemoryTokenStore({"tester": REFRESH_TOKEN}),
        now=lambda: clock[0],
        pacer_factory=lambda _: Pacer(0),
        background=pending.append,
    )
    return desk, pending, clock


def test_a_sync_logs_its_start_each_phase_and_its_end_with_the_duration(
    settings: DeskSettings,
    fake: FakeArchidekt,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    desk, pending, clock = clocked_desk(settings, fake)
    with caplog.at_level(logging.INFO, logger=DESK_LOG):
        stubbed_sync(desk, pending, monkeypatch, clock)
    assert logged(caplog) == [
        "sync started for TESTER (sync button)",
        "sync phase: Archidekt: recent Magda decks",
        f"sync deck {DECK}: fetching",
        "sync finished for TESTER in 130s: Synced 0 decks, 0 changed.",
    ]


def test_a_failed_sync_logs_how_long_it_ran_and_why_it_stopped(
    settings: DeskSettings,
    fake: FakeArchidekt,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    desk, pending, clock = clocked_desk(settings, fake)

    def run_sync(*_: object, **__: object) -> SyncOutcome:
        clock[0] += timedelta(seconds=7)
        raise desk_module.NetworkError("Archidekt answered HTTP 429")

    monkeypatch.setattr(desk_module, "run_sync", run_sync)
    with caplog.at_level(logging.INFO, logger=DESK_LOG):
        desk.sync()
        pending[0]()
    assert logged(caplog) == [
        "sync started for TESTER (sync button)",
        "sync for TESTER failed after 7s: Archidekt answered HTTP 429",
    ]


@pytest.mark.parametrize(
    ("act", "what", "then"),
    [
        (_propose, "proposal", "propose the card"),
        (_decide, "decision", "decide"),
        (_remove, "removal", "remove the card"),
        (_commit, "save", "save"),
    ],
)
def test_a_write_refused_during_a_sync_is_logged_with_what_it_was_and_the_phase(
    settings: DeskSettings,
    fake: FakeArchidekt,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    act: Callable[[Desk], Json],
    what: str,
    then: str,
) -> None:
    desk, pending, clock = clocked_desk(settings, fake)
    answers: list[Json] = []
    with caplog.at_level(logging.INFO, logger=DESK_LOG):
        stubbed_sync(desk, pending, monkeypatch, clock, lambda: answers.append(act(desk)))
    assert logged(caplog)[3] == (
        f"refused the {what} for deck {DECK} (still syncing): "
        "the sync has run for 125s, now at: Archidekt: recent Magda decks"
    )
    assert answers == [{"error": f"Wait for Magda to finish syncing, then {then}."}]


def test_a_successful_save_logs_the_deck_and_the_number_of_changes(
    desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, first_card_id(desk), "add", "Disruptor Flute", "")
    stamp = reviewed(desk)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=DESK_LOG):
        assert desk.commit(DECK, stamp)["saved"] is True
    assert logged(caplog) == [f"saved deck {DECK} on Archidekt: 2 change(s), 1 board card(s) applied"]


def test_board_changes_by_the_user_are_logged_with_the_deck_and_the_card(
    desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger=DESK_LOG):
        desk.propose(DECK, "Arcane Signet")
        card_id = first_card_id(desk)
        desk.decide(DECK, card_id, "reject", None, "too slow")
        desk.remove(DECK, card_id)
    assert logged(caplog) == [
        f"board: proposed Arcane Signet on deck {DECK}",
        f"board: decision reject for Arcane Signet on deck {DECK}",
        f"board: removed Arcane Signet from deck {DECK}",
    ]


def test_a_save_refused_for_a_changed_board_is_logged(desk: Desk, caplog: pytest.LogCaptureFixture) -> None:
    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, first_card_id(desk), "add", None, "")
    stamp = reviewed(desk)
    desk.propose(DECK, "Lightning Bolt")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=DESK_LOG):
        assert "board changed" in str(desk.commit(DECK, stamp)["error"])
    assert logged(caplog) == [f"refused the save of deck {DECK}: the board changed after the preview"]


def test_a_save_that_comes_back_unsaved_logs_its_problems_at_warning(
    desk: Desk, settings: DeskSettings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    deck = Workspace(settings.workspace).load(DECK)
    assert deck is not None
    problems = ("Arcane Signet: not found", "Sol Ring: outside the identity")

    def unsaved(*_: object, **__: object) -> BoardSave:
        return BoardSave(Resolution(deck, (), problems, ()), None, ())

    desk.propose(DECK, "Arcane Signet")
    desk.decide(DECK, first_card_id(desk), "add", None, "")
    stamp = reviewed(desk)
    monkeypatch.setattr(desk_module, "save_board", unsaved)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=DESK_LOG):
        assert desk.commit(DECK, stamp)["saved"] is False
    assert logged(caplog) == [
        f"save of deck {DECK} not made: Arcane Signet: not found; Sol Ring: outside the identity"
    ]
    assert {r.levelno for r in caplog.records if r.name == DESK_LOG} == {logging.WARNING}


def test_a_page_error_is_logged_at_warning_with_message_source_line_and_stack(
    desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    stack = "at a (deck.js:42)\nat b (core.js:7)"
    with caplog.at_level(logging.WARNING, logger=DESK_LOG):
        answer = desk.log_page_error("x is not a function", "deck.js", 42, stack)
    assert answer == {}
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.WARNING,
            "page error: 'x is not a function' at 'deck.js':42; stack: at a (deck.js:42) | at b (core.js:7)",
        )
    ]


def test_a_page_error_is_cut_to_a_length_that_cannot_flood_the_log(
    desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=DESK_LOG):
        desk.log_page_error("m" * 5000, "s" * 5000, 1, "t" * 50000)
    [line] = caplog.messages
    assert len(line) < 3000
    assert "m" * desk_module.PAGE_ERROR_MESSAGE_CHARS in line
    assert "m" * (desk_module.PAGE_ERROR_MESSAGE_CHARS + 1) not in line


def test_the_same_page_error_is_logged_once(desk: Desk, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=DESK_LOG):
        for _ in range(5):
            assert desk.log_page_error("boom", "deck.js", 3, "") == {}
    assert len(caplog.messages) == 1


def test_page_errors_stop_being_logged_after_a_cap_with_one_notice(
    desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    cap = desk_module.MAX_PAGE_ERRORS
    with caplog.at_level(logging.WARNING, logger=DESK_LOG):
        for number in range(cap + 10):
            desk.log_page_error(f"boom {number}", "deck.js", number, "")
    assert len(caplog.messages) == cap + 1
    assert caplog.messages[-1] == f"page errors: more than {cap} this session; the rest are not logged"
