import copy
import json
import logging
import shutil
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from commander import ideas, syncrun
from commander.archidekt import ArchidektSearch, parse_deck
from commander.board import (
    Actor,
    BoardCard,
    BoardError,
    BoardService,
    Origin,
    Status,
    read_activity,
    read_board,
)
from commander.carddb import CARD_DB_FILE, CardDataMeta, CardDb
from commander.config import MetaSettings
from commander.deckcache import Answer, AnswerSource
from commander.deckprofile import Profile, profile_template, read_profile
from commander.deckreads import DeckReads
from commander.fetchpriority import FetchPriority, fetching_deck
from commander.ideas import gather_idea_pools, rejudge_ideas, relabel_legacy_ideas
from commander.metadata import (
    TOURNAMENT_BRACKETS,
    AdjacentDecks,
    MetaData,
    MetaSources,
    PeerLists,
    start_gather_for,
    start_tournament_refresh,
)
from commander.models import Deck
from commander.net import Fetcher, NetworkError, Pacer
from commander.peersearch import Site
from commander.previews import PreviewProbe, ProbeState
from commander.scryfall import CardRefresh, RefreshStatus
from commander.store import LABELS_FILE, StoredDeck, Workspace
from commander.sync import SyncResult
from commander.syncrun import CardState, SyncOptions, SyncOutcome, SyncServices, run_sync
from conftest import REFRESH_TOKEN, FakeArchidekt, Json, MemoryTokenStore, put_on_sideboard, topdeck_event
from test_cli_apply import run
from test_meta import entry, meta_data, peer
from test_metadata import MAGDA, Rig

NOW = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
DOWNLOADED = CardRefresh(RefreshStatus.UPDATED, CardDataMeta("2026-10-15T09:00:00Z", "t", "b"), 12_345)


def services(tmp_path: Path, fake: FakeArchidekt, *, signed_in: bool = False) -> SyncServices:
    tokens = MemoryTokenStore({"tester": REFRESH_TOKEN} if signed_in else {})
    return SyncServices(fake.client, tokens, tmp_path / "cache", lambda: NOW)


def test_a_failed_deck_sync_waits_for_the_card_download_and_logs_its_status(
    tmp_path: Path, raw_deck: Json, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeArchidekt()
    fake.put(raw_deck)
    started, finished = threading.Event(), threading.Event()

    def download(*_: object, **__: object) -> CardRefresh:
        started.wait(timeout=30)
        finished.set()
        return DOWNLOADED

    def failing_sync(*_: object, **__: object) -> list[SyncResult]:
        started.set()
        raise NetworkError("Archidekt is down")

    monkeypatch.setattr(syncrun, "refresh_card_db", download)
    monkeypatch.setattr(syncrun, "sync_decks", failing_sync)

    with (
        caplog.at_level(logging.INFO, logger="commander.syncrun"),
        pytest.raises(NetworkError, match="Archidekt is down"),
    ):
        run_sync(
            services(tmp_path, fake),
            Workspace(tmp_path / "decks"),
            "TESTER",
            MetaSettings(),
            SyncOptions(ideas=False),
            on_progress=lambda _: None,
        )

    # The shared client closes when run_sync unwinds, so the download must be over by then.
    assert finished.is_set()
    assert "card data: updated, Scryfall data of 2026-10-15, 12,345 printings" in caplog.messages


def test_labels_that_cannot_be_saved_are_a_warning_not_a_crash(tmp_path: Path, raw_deck: Json) -> None:
    fake = FakeArchidekt()
    fake.put(raw_deck)
    fake.labels = [{"id": 1, "color": "#fa0d11", "name": "Don't Have"}]
    workspace = Workspace(tmp_path / "decks")
    # A folder where the labels file belongs makes the atomic write fail with an OSError.
    (workspace.root / LABELS_FILE).mkdir(parents=True)

    outcome = run_sync(
        services(tmp_path, fake, signed_in=True),
        workspace,
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False, ideas=False),
        on_progress=lambda _: None,
    )

    assert [w for w in outcome.warnings if w.startswith("card labels not saved: ")]
    assert outcome.cards.state is CardState.SKIPPED
    assert [r.deck_id for r in outcome.results] == [raw_deck["id"]]


DECK_IDS = [101, 102, 103]


def three_decks(tmp_path: Path, raw_deck: Json, card_db_file: Path) -> FakeArchidekt:
    """Three decks named Alpha, Beta and Gamma, which sort in that order in the workspace."""
    fake = FakeArchidekt()
    for deck_id, name in zip(DECK_IDS, ("Alpha", "Beta", "Gamma"), strict=True):
        deck = copy.deepcopy(raw_deck)
        deck["id"], deck["name"] = deck_id, name
        fake.put(deck)
    (tmp_path / "cache").mkdir(exist_ok=True)
    shutil.copy(card_db_file, tmp_path / "cache" / CARD_DB_FILE)
    return fake


def judge_nothing(*_: object, **__: object) -> list[BoardCard]:
    return []


def stub_gather(monkeypatch: pytest.MonkeyPatch, gather: Callable[..., object]) -> None:
    """Replace the meta reads of the ideas phase with `gather`, called as each deck's reads start; what it
    returns is that deck's meta, handed over when the merge asks for it."""

    def start(*args: object, **kwargs: object) -> Callable[[], object]:
        data = gather(*args, **kwargs)
        return lambda: data

    monkeypatch.setattr(syncrun, "start_gather_for", start)


@dataclass(slots=True)
class StubbedReads:
    """What the replaced reads of the ideas phase were asked."""

    # The decks gathered for, in the order their reads happened to start: every deck reads at once.
    gathered: list[int] = field(default_factory=list[int])
    # The ranking the sync gave the Archidekt pacer, by which it serves the decks' requests.
    rank: Callable[[int], int] | None = None

    def request_order(self) -> list[int]:
        """The gathered decks in the order the pacer serves their Archidekt requests, as of this call."""
        assert self.rank is not None
        return sorted(self.gathered, key=self.rank)


def stub_meta(
    monkeypatch: pytest.MonkeyPatch, after_gather: Callable[[int], None] = lambda _: None
) -> StubbedReads:
    """Replace the network reads of the ideas phase; `after_gather` runs on each deck's read thread."""
    reads = StubbedReads()

    def gather(deck: Deck, *_: object, **__: object) -> MetaData:
        reads.gathered.append(deck.id)
        after_gather(deck.id)
        return cast(
            "MetaData",
            SimpleNamespace(
                lists=SimpleNamespace(data=1, error=None, key_problem=False),
                peers=SimpleNamespace(data=PeerLists((), 0)),
            ),
        )

    def sources(*_: object, rank: Callable[[int], int] | None = None, **__: object) -> object:
        reads.rank = rank
        return object()

    def compile_nothing(*_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        return {}

    def no_refresh(*_: object, **__: object) -> None:
        return None

    def no_pools(*_: object, **__: object) -> AdjacentDecks:
        return AdjacentDecks((), ())

    def no_extra(_deck: Deck, data: MetaData, *_: object, **__: object) -> MetaData:
        return data

    monkeypatch.setattr(syncrun, "meta_sources", sources)
    monkeypatch.setattr(syncrun, "gather_grace", no_extra)
    monkeypatch.setattr(syncrun, "start_tournament_refresh", no_refresh)
    stub_gather(monkeypatch, gather)
    monkeypatch.setattr(syncrun, "gather_idea_pools", no_pools)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_nothing)
    monkeypatch.setattr(syncrun, "rejudge_ideas", judge_nothing)
    monkeypatch.setattr(syncrun, "relabel_legacy_ideas", judge_nothing)
    return reads


def write_views(tmp_path: Path, scores: dict[int, tuple[float, str]]) -> None:
    decks = {str(i): {"score": score, "at": at} for i, (score, at) in scores.items()}
    (tmp_path / "cache" / "views.json").write_text(
        json.dumps({"version": 1, "decks": decks}), encoding="utf-8"
    )


# Decayed to NOW: 103 scores 3, 101 scores 1.5 and 102 scores 1 (4 after two half-lives), and 3 > 1.5 > 1.
VIEWS = {
    101: (1.5, "2026-10-15T12:00:00Z"),
    102: (4.0, "2026-08-16T12:00:00Z"),
    103: (3.0, "2026-10-15T12:00:00Z"),
}


def sync_ideas(tmp_path: Path, fake: FakeArchidekt, priority: FetchPriority | None = None) -> None:
    run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False),
        priority=priority,
        on_progress=lambda _: None,
    )


def test_archidekt_requests_go_in_the_workspace_order_when_no_deck_was_viewed(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    reads = stub_meta(monkeypatch)
    sync_ideas(tmp_path, fake)
    assert reads.request_order() == [101, 102, 103]


def test_archidekt_requests_go_for_the_most_viewed_decks_first(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    write_views(tmp_path, VIEWS)
    reads = stub_meta(monkeypatch)
    sync_ideas(tmp_path, fake)
    assert reads.request_order() == [103, 101, 102]


def test_decks_with_the_same_score_keep_the_workspace_order(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    write_views(tmp_path, {103: (2.0, "2026-10-15T12:00:00Z")})
    reads = stub_meta(monkeypatch)
    sync_ideas(tmp_path, fake)
    assert reads.request_order() == [103, 101, 102]


def test_the_selected_deck_goes_first_and_the_rest_follow_by_score(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    write_views(tmp_path, VIEWS)
    reads = stub_meta(monkeypatch)
    sync_ideas(tmp_path, fake, FetchPriority(selected=102))
    assert reads.request_order() == [102, 103, 101]


def test_a_selected_deck_that_is_not_in_the_workspace_changes_nothing(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    write_views(tmp_path, VIEWS)
    reads = stub_meta(monkeypatch)
    sync_ideas(tmp_path, fake, FetchPriority(selected=999))
    assert reads.request_order() == [103, 101, 102]


def test_a_deck_opened_while_the_decks_read_goes_first_at_once_and_each_deck_is_read_once(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    write_views(tmp_path, VIEWS)
    priority = FetchPriority(selected=103)

    def opened_during_a_read(deck_id: int) -> None:
        if deck_id == 103:
            priority.prefer(102)

    reads = stub_meta(monkeypatch, opened_during_a_read)
    sync_ideas(tmp_path, fake, priority)
    # 102, opened meanwhile, goes before 103, which was open, and before 101, which scores higher.
    assert reads.request_order() == [102, 103, 101]
    assert sorted(reads.gathered) == DECK_IDS


def test_cmdr_sync_fetches_ideas_in_view_order_without_a_selected_deck(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    write_views(tmp_path, VIEWS)
    reads = stub_meta(monkeypatch)
    assert run(["sync", "--no-cards", "--workspace", str(tmp_path / "decks")], tmp_path, fake).code == 0
    assert reads.request_order() == [103, 101, 102]


def sync_states(tmp_path: Path, fake: FakeArchidekt) -> list[tuple[int, str]]:
    events: list[tuple[int, str]] = []
    run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False),
        on_deck=lambda deck_id, state: events.append((deck_id, state.value)),
        on_progress=lambda _: None,
    )
    return events


def test_each_deck_is_queued_in_the_order_of_its_requests_then_fetching_then_done(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    write_views(tmp_path, VIEWS)
    stub_meta(monkeypatch)
    events = sync_states(tmp_path, fake)
    assert events[:3] == [(103, "queued"), (101, "queued"), (102, "queued")]
    # The decks read at once, so only each deck's own steps have an order.
    for deck_id in DECK_IDS:
        assert [state for deck, state in events if deck == deck_id] == ["queued", "fetching", "done"]
    assert len(events) == 9


def sync_only(
    tmp_path: Path,
    fake: FakeArchidekt,
    deck_ids: Iterable[int],
    events: list[tuple[int, str]],
    *,
    force: bool = False,
) -> SyncOutcome:
    return run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False, force=force, only=frozenset(deck_ids)),
        on_deck=lambda deck, state: events.append((deck, state.value)),
        on_progress=lambda _: None,
    )


def test_a_sync_limited_to_one_deck_reads_and_merges_that_deck_alone_and_reports_only_it(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    reads = stub_meta(monkeypatch)
    merged: list[int] = []
    tournament_decks: list[list[int]] = []

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        merged.append(stored.deck.id)
        return {}

    def start_topdeck(decks: Iterable[Deck], *_: object, **__: object) -> None:
        tournament_decks.append([deck.id for deck in decks])

    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    monkeypatch.setattr(syncrun, "start_tournament_refresh", start_topdeck)
    sync_ideas(tmp_path, fake)
    reads.gathered.clear()
    merged.clear()
    tournament_decks.clear()
    events: list[tuple[int, str]] = []

    outcome = sync_only(tmp_path, fake, [102], events, force=True)

    assert reads.gathered == [102]
    assert merged == [102]
    assert tournament_decks
    assert all(decks == [102] for decks in tournament_decks)
    assert events == [(102, "queued"), (102, "fetching"), (102, "done")]
    assert [r.deck_id for r in outcome.results] == [102]


def test_a_sync_limited_to_one_deck_pulls_that_deck_alone(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    stub_meta(monkeypatch)
    sync_ideas(tmp_path, fake)
    for deck_id in DECK_IDS:
        fake.decks[deck_id]["updatedAt"] = "2026-10-20T00:00:00.000000Z"
    fake.requests.clear()

    outcome = sync_only(tmp_path, fake, [103], [])

    assert [p for p in fake.requests if p.startswith("/api/decks/1")] == ["/api/decks/103/"]
    assert [(r.deck_id, r.status.value) for r in outcome.results] == [(103, "unchanged")]


def test_a_sync_limited_to_a_deck_the_account_lacks_reads_and_merges_nothing(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    reads = stub_meta(monkeypatch)
    sync_ideas(tmp_path, fake)
    reads.gathered.clear()
    events: list[tuple[int, str]] = []

    outcome = sync_only(tmp_path, fake, [999], events)

    assert (reads.gathered, events, outcome.results) == ([], [], [])


def test_a_sync_limited_to_two_decks_pulls_reads_and_merges_those_two_and_leaves_the_third(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    reads = stub_meta(monkeypatch)
    merged: list[int] = []

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        merged.append(stored.deck.id)
        return {}

    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    sync_ideas(tmp_path, fake)
    reads.gathered.clear()
    merged.clear()
    for deck_id in DECK_IDS:
        fake.decks[deck_id]["updatedAt"] = "2026-10-20T00:00:00.000000Z"
    fake.requests.clear()
    events: list[tuple[int, str]] = []

    outcome = sync_only(tmp_path, fake, [101, 103], events)

    assert sorted(reads.gathered) == [101, 103]
    assert sorted(merged) == [101, 103]
    assert sorted({deck for deck, _ in events}) == [101, 103]
    fetched = sorted(p for p in fake.requests if p.startswith("/api/decks/1"))
    assert fetched == ["/api/decks/101/", "/api/decks/103/"]
    assert sorted(r.deck_id for r in outcome.results) == [101, 103]


def test_a_deck_whose_ideas_fail_is_incomplete_and_the_others_carry_on(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    stub_meta(monkeypatch)

    def gather_pools(stored: StoredDeck, *_: object, warn: Callable[[str], None], **__: object) -> object:
        if stored.deck.id == 102:
            warn("a source was unavailable")
        return AdjacentDecks((), ())

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> object:
        if stored.deck.id == 101:
            raise BoardError("board.json is damaged")
        return {}

    monkeypatch.setattr(syncrun, "gather_idea_pools", gather_pools)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    final = dict(sync_states(tmp_path, fake))
    assert final == {101: "incomplete", 102: "incomplete", 103: "done"}


def test_a_deck_whose_reads_are_done_merges_while_the_first_deck_is_still_reading(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    stub_meta(monkeypatch)
    merged_another = threading.Event()
    first_deck_waited_for_a_merge: list[bool] = []
    merged: list[int] = []

    def gather_pools(stored: StoredDeck, *_: object, **__: object) -> AdjacentDecks:
        if stored.deck.id == DECK_IDS[0]:
            # Its Archidekt read stays out until another deck has been merged.
            first_deck_waited_for_a_merge.append(merged_another.wait(timeout=5))
        return AdjacentDecks((), ())

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        merged.append(stored.deck.id)
        merged_another.set()
        return {}

    monkeypatch.setattr(syncrun, "gather_idea_pools", gather_pools)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    events = sync_states(tmp_path, fake)
    assert first_deck_waited_for_a_merge == [True]
    assert sorted(merged[:2]) == DECK_IDS[1:]
    assert merged[2] == DECK_IDS[0]
    # Every deck shows as fetching before the first deck, which was held up, is done.
    assert [e for e in events if e[0] == 101] == [(101, "queued"), (101, "fetching"), (101, "done")]
    assert events.index((101, "done")) > max(events.index((d, "fetching")) for d in DECK_IDS)


def merge_order_when_the_others_are_ready_together(
    tmp_path: Path, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch, priority: FetchPriority
) -> list[int]:
    """The order the decks merge in when deck 101's reads end first and the other two end while it merges."""
    # The most viewed first: 103, 101, 102.
    write_views(tmp_path, VIEWS)
    stub_meta(monkeypatch)
    first_is_merging = threading.Event()
    merged: list[int] = []

    def gather_pools(stored: StoredDeck, *_: object, **__: object) -> AdjacentDecks:
        if stored.deck.id != DECK_IDS[0]:
            # Held back, so only deck 101 is ready to merge first.
            assert first_is_merging.wait(timeout=5)
        return AdjacentDecks((), ())

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        merged.append(stored.deck.id)
        if stored.deck.id == DECK_IDS[0]:
            first_is_merging.set()
            # The other two finish their reads while the first is merged, so both are ready to follow it.
            for thread in threading.enumerate():
                if thread.name.startswith(syncrun.READ_THREAD):
                    thread.join(timeout=5)
        return {}

    monkeypatch.setattr(syncrun, "gather_idea_pools", gather_pools)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    sync_ideas(tmp_path, fake, priority)
    return merged


def test_of_the_decks_whose_reads_are_done_the_open_one_merges_first(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    priority = FetchPriority(selected=102)
    # 102 is open, and ahead of 103, which has more views.
    assert merge_order_when_the_others_are_ready_together(tmp_path, fake, monkeypatch, priority) == [
        101,
        102,
        103,
    ]


def test_of_the_decks_whose_reads_are_done_the_most_viewed_merges_first_when_none_is_open(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    priority = FetchPriority()
    assert merge_order_when_the_others_are_ready_together(tmp_path, fake, monkeypatch, priority) == [
        101,
        103,
        102,
    ]


def test_a_deck_whose_read_fails_is_incomplete_with_its_warnings_and_the_others_carry_on(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    stub_meta(monkeypatch)
    merged: list[int] = []

    def gather_pools(stored: StoredDeck, *_: object, warn: Callable[[str], None], **__: object) -> object:
        if stored.deck.id == 102:
            warn("a source was unavailable")
            raise BoardError("board.json is damaged")
        return AdjacentDecks((), ())

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        merged.append(stored.deck.id)
        return {}

    monkeypatch.setattr(syncrun, "gather_idea_pools", gather_pools)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    states: dict[int, str] = {}
    outcome = run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False),
        on_deck=lambda deck_id, state: states.__setitem__(deck_id, state.value),
        on_progress=lambda _: None,
    )
    assert states == {101: "done", 102: "incomplete", 103: "done"}
    assert sorted(merged) == [101, 103]
    # The deck goes by its commander's short name; the three decks share Magda.
    assert outcome.warnings == ["a source was unavailable", "Magda ideas not compiled: board.json is damaged"]


def test_an_unexpected_error_in_a_decks_read_is_logged_and_that_deck_alone_is_incomplete(
    tmp_path: Path,
    raw_deck: Json,
    card_db_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    stub_meta(monkeypatch)
    merged: list[int] = []

    def gather_pools(stored: StoredDeck, *_: object, **__: object) -> AdjacentDecks:
        if stored.deck.id == 102:
            raise RuntimeError("the read broke")
        return AdjacentDecks((), ())

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        merged.append(stored.deck.id)
        return {}

    monkeypatch.setattr(syncrun, "gather_idea_pools", gather_pools)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    states: dict[int, str] = {}
    with caplog.at_level(logging.WARNING, logger="commander.syncrun"):
        outcome = run_sync(
            services(tmp_path, fake),
            Workspace(tmp_path / "decks"),
            "TESTER",
            MetaSettings(),
            SyncOptions(cards=False),
            on_deck=lambda deck_id, state: states.__setitem__(deck_id, state.value),
            on_progress=lambda _: None,
        )
    assert states == {101: "done", 102: "incomplete", 103: "done"}
    assert sorted(merged) == [101, 103]
    assert outcome.warnings == ["Magda ideas not compiled: unexpected RuntimeError: the read broke"]
    [record] = [r for r in caplog.records if r.name == "commander.syncrun"]
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "the read broke"


def test_decks_whose_tournament_lists_hit_a_key_problem_are_incomplete_and_the_sync_warns_once(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    stub_meta(monkeypatch)
    refused = Answer[object](
        None, AnswerSource.UNAVAILABLE, None, "TopDeck refused the key (HTTP 401)", key_problem=True
    )

    def gather(*_: object, **__: object) -> object:
        return SimpleNamespace(lists=refused, peers=SimpleNamespace(data=PeerLists((), 0)))

    stub_gather(monkeypatch, gather)
    states: dict[int, str] = {}
    outcome = run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False),
        on_deck=lambda deck_id, state: states.__setitem__(deck_id, state.value),
        on_progress=lambda _: None,
    )
    assert states == {101: "incomplete", 102: "incomplete", 103: "incomplete"}
    warning = (
        "tournament lists skipped: missing or refused TopDeck key; "
        "add one in the app's TopDeck panel or with `cmdr topdeck`"
    )
    assert [w for w in outcome.warnings if "TopDeck key" in w] == [warning]


def sync_with_unread_sites(
    tmp_path: Path,
    fake: FakeArchidekt,
    monkeypatch: pytest.MonkeyPatch,
    *,
    own: tuple[tuple[Site, str], ...] = (),
    alike: tuple[tuple[Site, str], ...] = (),
    own_stale: tuple[tuple[Site, str], ...] = (),
    alike_stale: tuple[tuple[Site, str], ...] = (),
) -> tuple[dict[int, str], SyncOutcome, list[object]]:
    """A sync of the three decks whose peer pools lack the sites named (or hold only a stale copy of them);
    their states, outcome and what each deck's re-judge was given as the alike pool."""
    stub_meta(monkeypatch)

    def gather(*_: object, **__: object) -> object:
        return SimpleNamespace(
            lists=SimpleNamespace(data=1, error=None, key_problem=False),
            peers=SimpleNamespace(data=PeerLists((), 0, own, own_stale)),
        )

    stub_gather(monkeypatch, gather)
    pools: list[object] = []

    def rejudge(*_: object, adjacent: object, **__: object) -> list[BoardCard]:
        pools.append(adjacent)
        return []

    def read_pools(*_: object, **__: object) -> AdjacentDecks:
        return AdjacentDecks((), (), unread=alike, stale=alike_stale)

    monkeypatch.setattr(syncrun, "rejudge_ideas", rejudge)
    monkeypatch.setattr(syncrun, "gather_idea_pools", read_pools)
    states: dict[int, str] = {}
    outcome = run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False),
        on_deck=lambda deck_id, state: states.__setitem__(deck_id, state.value),
        on_progress=lambda _: None,
    )
    return states, outcome, pools


def test_a_site_unread_for_every_deck_is_warned_of_once_and_leaves_no_deck_incomplete(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    unread = ((Site.MOXFIELD, "Moxfield refused cmdr's requests (HTTP 403)"),)
    states, outcome, pools = sync_with_unread_sites(tmp_path, fake, monkeypatch, own=unread)
    assert states == {101: "done", 102: "done", 103: "done"}
    warning = (
        "Moxfield decks could not be read (Moxfield refused cmdr's requests (HTTP 403)); "
        "ideas are judged by the decks that were read"
    )
    assert [w for w in outcome.warnings if "Moxfield" in w] == [warning]
    # Every deck's alike pool was judged, as the whole pool.
    assert pools == [()] * 3


def test_a_site_unread_for_own_and_alike_decks_is_one_warning_a_site(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    own = ((Site.MOXFIELD, "refused"),)
    alike = ((Site.MOXFIELD, "refused"), (Site.ARCHIDEKT, "429"))
    states, outcome, pools = sync_with_unread_sites(tmp_path, fake, monkeypatch, own=own, alike=alike)
    assert states == {101: "done", 102: "done", 103: "done"}
    assert len([w for w in outcome.warnings if w.startswith("Moxfield decks could not be read")]) == 1
    assert len([w for w in outcome.warnings if w.startswith("Archidekt decks could not be read")]) == 1
    assert pools == [()] * 3


def test_a_site_whose_refresh_failed_is_warned_of_once_and_leaves_no_deck_incomplete(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    own = ((Site.MOXFIELD, "Moxfield refused cmdr's requests (HTTP 403)"),)
    alike = ((Site.MOXFIELD, "refused"), (Site.ARCHIDEKT, "429"))
    states, outcome, _ = sync_with_unread_sites(tmp_path, fake, monkeypatch, own_stale=own, alike_stale=alike)
    assert states == {101: "done", 102: "done", 103: "done"}
    warning = (
        "Moxfield decks could not be refreshed (Moxfield refused cmdr's requests (HTTP 403)); "
        "ideas use the copy read earlier"
    )
    assert [w for w in outcome.warnings if w.startswith("Moxfield decks")] == [warning]
    assert len([w for w in outcome.warnings if w.startswith("Archidekt decks could not be refreshed")]) == 1


def test_a_deck_below_bracket_4_merges_without_waiting_for_topdeck_and_one_at_bracket_4_does_wait(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    for deck_id, bracket in zip(DECK_IDS, (4, 3, 3), strict=True):
        fake.decks[deck_id]["edhBracket"] = bracket
    stub_meta(monkeypatch)
    topdeck: Future[None] = Future()
    released = threading.Event()
    merged: list[int] = []
    # What the bracket 4 deck's meta read saw: whether TopDeck had been released by the time it could go on.
    waited_for_release: list[bool] = []

    def start_gather(deck: Deck, *_: object, **__: object) -> Callable[[], object]:
        def finish() -> object:
            if deck.bracket in TOURNAMENT_BRACKETS:
                waited_for_release.append(released.wait(timeout=2))
            return SimpleNamespace(
                lists=SimpleNamespace(data=1, error=None, key_problem=False),
                peers=SimpleNamespace(data=PeerLists((), 0)),
            )

        return finish

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        merged.append(stored.deck.id)
        if {102, 103} <= set(merged) and not released.is_set():
            released.set()
            topdeck.set_result(None)
        return {}

    def start_topdeck(*_: object, **__: object) -> Future[None]:
        return topdeck

    monkeypatch.setattr(syncrun, "start_tournament_refresh", start_topdeck)
    monkeypatch.setattr(syncrun, "start_gather_for", start_gather)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    sync_ideas(tmp_path, fake)
    # The two decks below bracket 4 merge while TopDeck is still out; the bracket 4 deck goes on after it.
    assert sorted(merged[:2]) == [102, 103]
    assert merged[2] == 101
    assert waited_for_release == [True]


def test_an_error_mid_sync_waits_for_topdeck_before_the_client_closes_and_logs_what_topdeck_hit(
    tmp_path: Path,
    raw_deck: Json,
    card_db_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    fake.decks[DECK_IDS[0]]["edhBracket"] = 4
    stub_meta(monkeypatch)
    clients: list[httpx.Client] = []
    failing, logged = threading.Event(), threading.Event()
    open_when_topdeck_ended: list[bool] = []

    def load(**_: object) -> None:
        failing.wait(timeout=30)
        open_when_topdeck_ended.append(not clients[-1].is_closed)
        raise RuntimeError("TopDeck's thread broke")

    def sources(*_: object, **__: object) -> object:
        return SimpleNamespace(settings=MetaSettings(), tournaments=SimpleNamespace(load=load))

    def start_topdeck(*args: Any, **kwargs: Any) -> Future[None] | None:  # noqa: ANN401 - passed on
        future = start_tournament_refresh(*args, **kwargs)
        # With no deck on disk yet, the call before the pull finds none that reads tournament lists.
        if future is not None:
            # Callbacks run in the order added, so this one says the failure was logged.
            future.add_done_callback(lambda _: logged.set())
        return future

    def start_gather(deck: Deck, *_: object, **__: object) -> Callable[[], object]:
        if deck.id == DECK_IDS[1]:
            failing.set()
        return lambda: SimpleNamespace(
            lists=SimpleNamespace(data=1, error=None, key_problem=False),
            peers=SimpleNamespace(data=PeerLists((), 0)),
        )

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        if stored.deck.id == DECK_IDS[1]:
            raise RuntimeError("the second deck's merge broke")
        return {}

    def open_client() -> httpx.Client:
        clients.append(fake.client())
        return clients[-1]

    monkeypatch.setattr(syncrun, "meta_sources", sources)
    monkeypatch.setattr(syncrun, "start_tournament_refresh", start_topdeck)
    monkeypatch.setattr(syncrun, "start_gather_for", start_gather)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    with caplog.at_level(logging.WARNING, logger="commander.metadata"):
        with pytest.raises(RuntimeError, match="second deck's merge broke"):
            run_sync(
                replace(services(tmp_path, fake), client_factory=open_client),
                Workspace(tmp_path / "decks"),
                "TESTER",
                MetaSettings(),
                SyncOptions(cards=False),
                on_progress=lambda _: None,
            )
        assert logged.wait(timeout=30)
    assert open_when_topdeck_ended == [True]
    [record] = [r for r in caplog.records if r.name == "commander.metadata"]
    assert record.levelno == logging.WARNING
    assert "TopDeck" in record.getMessage()
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "TopDeck's thread broke"


def test_a_sync_prunes_the_cached_deck_reads_once_the_reads_are_over_while_the_merges_go_on(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    stub_meta(monkeypatch)
    rig = Rig(tmp_path)
    rig.archidekt.commander = MAGDA
    read: list[int] = []
    merged: list[int] = []
    pruned: list[list[int]] = []
    prune_ran = threading.Event()
    prune_ran_before_the_first_merge_ended: list[bool] = []
    prune = DeckReads.prune

    def counting_prune(self: DeckReads, *, now: datetime, window_start: datetime) -> int:
        pruned.append(list(read))
        prune_ran.set()
        return prune(self, now=now, window_start=window_start)

    def start_gather(deck: Deck, *args: Any, **kwargs: Any) -> Callable[[], MetaData]:  # noqa: ANN401
        finish = start_gather_for(deck, *args, **kwargs)

        def finished() -> MetaData:
            data = finish()
            read.append(deck.id)
            return data

        return finished

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> dict[Origin, list[BoardCard]]:
        if not merged:
            # No merge touches the cached reads, so the prune must not wait for this one to end.
            prune_ran_before_the_first_merge_ended.append(prune_ran.wait(timeout=5))
        merged.append(stored.deck.id)
        return {}

    def real_sources(*_: object, **__: object) -> MetaSources:
        return rig.sources()

    # The reads of the decks are the real ones, over the fake services of the metadata tests.
    monkeypatch.setattr(syncrun, "meta_sources", real_sources)
    monkeypatch.setattr(syncrun, "start_gather_for", start_gather)
    monkeypatch.setattr(syncrun, "gather_idea_pools", gather_idea_pools)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    monkeypatch.setattr(DeckReads, "prune", counting_prune)
    sync_ideas(tmp_path, fake)
    assert sorted(merged) == DECK_IDS
    assert prune_ran_before_the_first_merge_ended == [True]
    # Once, with every deck's reads over: another deck's peers are still being read until then.
    assert [sorted(ids) for ids in pruned] == [DECK_IDS]


def test_the_ideas_phase_does_not_wait_for_the_previews_probe_and_the_sync_still_reports_it(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    reads_started = threading.Event()
    stub_meta(monkeypatch, after_gather=lambda _: reads_started.set())
    probe_saw_the_reads_started: list[bool] = []

    def downloaded(*_: object, **__: object) -> CardRefresh:
        return DOWNLOADED

    def probed(*_: object, **__: object) -> PreviewProbe:
        # The probe ends only after a deck's meta read began, which it cannot if the sync waits for it.
        probe_saw_the_reads_started.append(reads_started.wait(timeout=5))
        return PreviewProbe(ProbeState.NO_SEASON)

    monkeypatch.setattr(syncrun, "refresh_card_db", downloaded)
    monkeypatch.setattr(syncrun, "probe_previews", probed)
    outcome = run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(),
        on_progress=lambda _: None,
    )
    assert probe_saw_the_reads_started == [True]
    assert outcome.previews == PreviewProbe(ProbeState.NO_SEASON)
    assert not outcome.failed


def test_a_failed_previews_probe_keeps_its_warning_ahead_of_the_ideas_phases(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    stub_meta(monkeypatch)

    def downloaded(*_: object, **__: object) -> CardRefresh:
        return DOWNLOADED

    def probed(*_: object, **__: object) -> PreviewProbe:
        return PreviewProbe(ProbeState.FAILED, problem="Scryfall is down")

    def compile_ideas(stored: StoredDeck, *_: object, **__: object) -> object:
        if stored.deck.id == 101:
            raise BoardError("board.json is damaged")
        return {}

    monkeypatch.setattr(syncrun, "refresh_card_db", downloaded)
    monkeypatch.setattr(syncrun, "probe_previews", probed)
    monkeypatch.setattr(syncrun, "compile_ideas", compile_ideas)
    outcome = run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(),
        on_progress=lambda _: None,
    )
    assert outcome.warnings == [
        "card previews not refreshed (Scryfall is down); the last ones are kept",
        "Magda ideas not compiled: board.json is damaged",
    ]


def test_the_archidekt_requests_of_every_deck_name_the_deck_even_from_the_threads_the_read_starts(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = three_decks(tmp_path, raw_deck, card_db_file)
    # Another bracket for each, since decks of one commander and bracket share one search.
    for deck_id, bracket in zip(DECK_IDS, (1, 2, 3), strict=True):
        fake.decks[deck_id]["edhBracket"] = bracket
    stub_meta(monkeypatch)
    rig = Rig(tmp_path)
    rig.archidekt.commander = MAGDA
    asked_for: list[int | None] = []

    class NamingPacer(Pacer):
        def wait(self, interval: float | None = None) -> None:
            asked_for.append(fetching_deck.get())
            super().wait(interval)

    def real_sources(*_: object, **__: object) -> MetaSources:
        client = httpx.Client(transport=httpx.MockTransport(rig.archidekt.handler))
        search = ArchidektSearch(Fetcher(client, max_attempts=1), NamingPacer(0))
        return replace(rig.sources(), archidekt=search)

    monkeypatch.setattr(syncrun, "meta_sources", real_sources)
    monkeypatch.setattr(syncrun, "start_gather_for", start_gather_for)
    monkeypatch.setattr(syncrun, "gather_idea_pools", gather_idea_pools)
    sync_ideas(tmp_path, fake)
    # The deck's own peers are searched on a thread its read starts, and its alike decks on its own.
    assert asked_for
    assert set(asked_for) == set(DECK_IDS)


def populated(tmp_path: Path, raw_deck: Json, card_db_file: Path) -> tuple[FakeArchidekt, StoredDeck]:
    """A fake Archidekt holding the fixture deck, its Maybeboard and one Sideboard card, and the workspace
    with that deck saved but no sync run yet."""
    put_on_sideboard(raw_deck, 7_000_000_001, "Chaos Warp")
    fake = FakeArchidekt()
    fake.put(raw_deck)
    (tmp_path / "cache").mkdir(exist_ok=True)
    shutil.copy(card_db_file, tmp_path / "cache" / CARD_DB_FILE)
    deck = parse_deck(raw_deck)
    return fake, StoredDeck(Workspace(tmp_path / "decks").save(deck), deck)


def sync_with_lists(
    tmp_path: Path, fake: FakeArchidekt, monkeypatch: pytest.MonkeyPatch, data: MetaData | None
) -> None:
    """A sync whose ideas phase reads `data` (no read at all for None) and compiles no new ideas."""
    stub_meta(monkeypatch)

    def gather(*_: object, **__: object) -> MetaData | None:
        return data

    stub_gather(monkeypatch, gather)
    monkeypatch.setattr(syncrun, "rejudge_ideas", rejudge_ideas)
    monkeypatch.setattr(syncrun, "relabel_legacy_ideas", relabel_legacy_ideas)
    sync_ideas(tmp_path, fake)


def lists_with(card: str, playing: int, of: int = 10) -> MetaData:
    """`of` recent top-cut lists, `playing` of which run `card`; all run a Mountain."""
    return meta_data(
        [
            entry(i, 40, 16, ["Mountain", *([card] if i <= playing else [])], date(2026, 10, 10))
            for i in range(1, of + 1)
        ]
    )


def test_a_sync_ignores_the_maybeboard_and_sideboard_and_writes_nothing_to_archidekt(
    tmp_path: Path, raw_deck: Json, card_db_file: Path
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)

    outcome = run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False, ideas=False),
        on_progress=lambda _: None,
    )

    assert not outcome.warnings
    assert read_board(stored.folder).cards == ()
    assert read_activity(stored.folder) == []
    assert fake.writes == []
    # The deck copy still mirrors Archidekt, Maybeboard included.
    saved = Workspace(tmp_path / "decks").load_all()[0].deck
    assert sorted(c.name for c in saved.cards if not c.in_deck) == [
        "Chaos Warp",
        "High-Speed Hoverbike",
        "Tempestra, Dame of Games",
    ]


def test_a_sync_adds_the_empty_grace_table_to_each_profile_that_lacks_one(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    profile = stored.folder / "profile.toml"
    profile.write_text("version = 1\n\n[ideas]\ncommanders = []\n", encoding="utf-8")

    def sync(options: SyncOptions) -> None:
        run_sync(
            services(tmp_path, fake),
            Workspace(tmp_path / "decks"),
            "TESTER",
            MetaSettings(),
            options,
            on_progress=lambda _: None,
        )

    # A dry run writes nothing.
    sync(SyncOptions(cards=False, ideas=False, dry_run=True))
    assert "[grace]" not in profile.read_text(encoding="utf-8")
    with caplog.at_level(logging.INFO, logger="commander.syncrun"):
        sync(SyncOptions(cards=False, ideas=False))
    text = profile.read_text(encoding="utf-8")
    assert text.index("\n[grace]\n") < text.index("\n[ideas]\n")
    assert [r.getMessage() for r in caplog.records if "[grace]" in r.getMessage()] == [
        f"{stored.folder.name}: added an empty [grace] table to profile.toml"
    ]
    # A second sync finds it there.
    sync(SyncOptions(cards=False, ideas=False))
    assert profile.read_text(encoding="utf-8") == text


def test_a_sync_gives_a_deck_without_a_profile_the_template_with_its_empty_grace_table(
    tmp_path: Path, raw_deck: Json, card_db_file: Path
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    profile = stored.folder / "profile.toml"

    def sync(options: SyncOptions) -> None:
        run_sync(
            services(tmp_path, fake),
            Workspace(tmp_path / "decks"),
            "TESTER",
            MetaSettings(),
            options,
            on_progress=lambda _: None,
        )

    sync(SyncOptions(cards=False, ideas=False, dry_run=True))
    assert not profile.exists()
    sync(SyncOptions(cards=False, ideas=False))
    assert profile.read_text(encoding="utf-8") == profile_template(stored.deck)
    assert read_profile(stored.folder) == Profile()
    # A second sync leaves the file as it is.
    profile.write_text(profile.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
    sync(SyncOptions(cards=False, ideas=False))
    assert profile.read_text(encoding="utf-8").endswith("# mine\n")


def sync_profiles(tmp_path: Path, fake: FakeArchidekt) -> SyncOutcome:
    return run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False, ideas=False),
        on_progress=lambda _: None,
    )


def test_two_folders_for_an_untracked_deck_do_not_stop_the_other_decks_getting_their_profile(
    tmp_path: Path, raw_deck: Json, card_db_file: Path
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    # These sort before the tracked deck's folder, so an abort at them would skip it.
    (tmp_path / "decks" / "1000-first").mkdir()
    (tmp_path / "decks" / "1000-second").mkdir()

    outcome = sync_profiles(tmp_path, fake)

    assert (stored.folder / "profile.toml").read_text(encoding="utf-8") == profile_template(stored.deck)
    assert not (tmp_path / "decks" / "1000-first" / "profile.toml").exists()
    assert not (tmp_path / "decks" / "1000-second" / "profile.toml").exists()
    assert not outcome.warnings


def test_a_profile_that_appears_during_the_sync_is_a_warning_and_not_a_failed_sync(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    profile = stored.folder / "profile.toml"
    write_template = syncrun.write_profile_template

    def written_by_someone_else(folder: Path, deck: Deck) -> Path:
        profile.write_text("version = 1\n", encoding="utf-8")
        return write_template(folder, deck)

    monkeypatch.setattr(syncrun, "write_profile_template", written_by_someone_else)

    outcome = sync_profiles(tmp_path, fake)

    assert profile.read_text(encoding="utf-8") == "version = 1\n"
    assert [w for w in outcome.warnings if "[grace]" in w] == [
        f"deck {stored.deck.id}: [grace] table not added: {profile} already exists; edit it instead"
    ]


def seed_board(stored: StoredDeck, card_db_file: Path) -> dict[str, str]:
    """A board with two open cards from the old Maybeboard pick-up and one of each kind that must stay as it
    is; the ids by card name."""
    ids: dict[str, str] = {}
    with CardDb(card_db_file) as db:
        service = BoardService(stored.folder, stored.deck, db, now=lambda: NOW)
        for name, source in (
            ("High-Speed Hoverbike", Actor.ARCHIDEKT),
            ("Tempestra, Dame of Games", Actor.ARCHIDEKT),
            ("Lightning Bolt", Actor.YOU),
            ("Arcane Signet", Actor.ARCHIDEKT),
            ("Chaos Warp", Actor.ARCHIDEKT),
        ):
            ids[name] = service.propose(name, source, reason="seeded").id
        service.decide(ids["Arcane Signet"], Status.ADD, Actor.YOU, choice="Disruptor Flute")
        service.decide(ids["Chaos Warp"], Status.REJECTED, Actor.YOU, note="no thanks")
    return ids


def test_an_idea_from_the_old_pick_up_that_fails_the_idea_test_is_turned_down_and_a_passing_one_stays(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    ids = seed_board(stored, card_db_file)

    # The Hoverbike is in 9 of 10 recent lists, Tempestra in none.
    sync_with_lists(tmp_path, fake, monkeypatch, lists_with("High-Speed Hoverbike", 9))

    board = read_board(stored.folder)
    hoverbike, tempestra = (
        board.find(ids["High-Speed Hoverbike"]),
        board.find(ids["Tempestra, Dame of Games"]),
    )
    assert hoverbike is not None
    assert tempestra is not None
    assert hoverbike.status is Status.OPEN
    assert (tempestra.status, tempestra.note, tempestra.rejected_share) == (
        Status.REJECTED,
        "no longer makes the cut",
        0.0,
    )
    turned_down = [
        a for a in read_activity(stored.folder) if a.action == "turned down" and a.actor is Actor.CMDR
    ]
    assert [(a.card, a.detail) for a in turned_down] == [
        ("Tempestra, Dame of Games", "no longer makes the cut")
    ]
    assert fake.writes == []


def test_a_decks_merge_works_out_the_weighted_shares_once_for_the_rejudge_the_relabel_and_the_compile(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    seed_board(stored, card_db_file)
    worked_out: list[object] = []
    original = ideas.weighted_shares

    def counting(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        worked_out.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(ideas, "weighted_shares", counting)
    monkeypatch.setattr(syncrun, "weighted_shares", counting, raising=False)
    stub_meta(monkeypatch)
    data = lists_with("High-Speed Hoverbike", 9)
    stub_gather(monkeypatch, lambda *_, **__: data)
    monkeypatch.setattr(syncrun, "rejudge_ideas", rejudge_ideas)
    monkeypatch.setattr(syncrun, "relabel_legacy_ideas", relabel_legacy_ideas)
    monkeypatch.setattr(syncrun, "compile_ideas", ideas.compile_ideas)

    sync_ideas(tmp_path, fake)

    assert len(worked_out) == 1


def test_a_passing_idea_of_the_old_pick_up_is_relabelled_as_a_compiled_one(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    ids = seed_board(stored, card_db_file)

    sync_with_lists(tmp_path, fake, monkeypatch, lists_with("High-Speed Hoverbike", 9))

    board = read_board(stored.folder)
    hoverbike = board.find(ids["High-Speed Hoverbike"])
    assert hoverbike is not None
    assert (hoverbike.status, hoverbike.source, hoverbike.origin) == (Status.OPEN, Actor.CMDR, Origin.META)
    assert hoverbike.reason == (
        f"in 9 of 10 top-cut {stored.deck.short_name} lists on TopDeck since 2026-08-16"
    )
    # The cards that were turned down, queued, or by someone else keep their source and reason.
    kept = {
        name: (c.source, c.origin, c.reason)
        for name in ("Tempestra, Dame of Games", "Lightning Bolt", "Arcane Signet", "Chaos Warp")
        if (c := board.find(ids[name])) is not None
    }
    assert kept == {
        "Tempestra, Dame of Games": (Actor.ARCHIDEKT, None, "seeded"),
        "Lightning Bolt": (Actor.YOU, None, "seeded"),
        "Arcane Signet": (Actor.ARCHIDEKT, None, "seeded"),
        "Chaos Warp": (Actor.ARCHIDEKT, None, "seeded"),
    }


def test_the_old_ideas_are_left_alone_when_no_list_was_read(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    seed_board(stored, card_db_file)
    before = (stored.folder / "board.json").read_text(encoding="utf-8")

    sync_with_lists(tmp_path, fake, monkeypatch, meta_data([]))

    assert (stored.folder / "board.json").read_text(encoding="utf-8") == before


def test_only_open_cards_from_the_old_pick_up_are_judged(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    ids = seed_board(stored, card_db_file)

    # Nothing in the lists but Mountains, so every card fails the test.
    sync_with_lists(tmp_path, fake, monkeypatch, lists_with("Mountain", 10))

    board = read_board(stored.folder)
    states = {name: (c.status, c.source) for name, id_ in ids.items() if (c := board.find(id_)) is not None}
    assert states == {
        "High-Speed Hoverbike": (Status.REJECTED, Actor.ARCHIDEKT),
        "Tempestra, Dame of Games": (Status.REJECTED, Actor.ARCHIDEKT),
        # Another source, a card queued to add, and a card already turned down: as they were.
        "Lightning Bolt": (Status.OPEN, Actor.YOU),
        "Arcane Signet": (Status.ADD, Actor.ARCHIDEKT),
        "Chaos Warp": (Status.REJECTED, Actor.ARCHIDEKT),
    }
    chaos_warp = board.find(ids["Chaos Warp"])
    assert chaos_warp is not None
    assert chaos_warp.note == "no thanks"


def sync_outcome(
    tmp_path: Path,
    fake: FakeArchidekt,
    monkeypatch: pytest.MonkeyPatch,
    data: MetaData,
    pools: AdjacentDecks | None = None,
) -> SyncOutcome:
    """A sync whose ideas phase reads `data` and `pools` and compiles no new ideas."""
    stub_meta(monkeypatch)

    def read_data(*_: object, **__: object) -> MetaData:
        return data

    def read_pools(*_: object, **__: object) -> AdjacentDecks:
        return pools or AdjacentDecks((), ())

    stub_gather(monkeypatch, read_data)
    monkeypatch.setattr(syncrun, "gather_idea_pools", read_pools)
    monkeypatch.setattr(syncrun, "rejudge_ideas", rejudge_ideas)
    monkeypatch.setattr(syncrun, "relabel_legacy_ideas", relabel_legacy_ideas)
    return run_sync(
        services(tmp_path, fake),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(),
        SyncOptions(cards=False),
        on_progress=lambda _: None,
    )


def status_of(folder: Path, card_id: str) -> Status:
    card = read_board(folder).find(card_id)
    assert card is not None
    return card.status


def test_a_sync_turns_down_a_compiled_idea_that_no_longer_passes_and_reports_it(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    with CardDb(card_db_file) as db:
        service = BoardService(stored.folder, stored.deck, db, now=lambda: NOW)
        weak = service.propose("Tempestra, Dame of Games", Actor.CMDR, origin=Origin.META)
        strong = service.propose("High-Speed Hoverbike", Actor.CMDR, origin=Origin.META)

    outcome = sync_outcome(tmp_path, fake, monkeypatch, lists_with("High-Speed Hoverbike", 9))

    assert outcome.turned_down == {stored.deck.short_name: ["Tempestra, Dame of Games"]}
    assert (status_of(stored.folder, weak.id), status_of(stored.folder, strong.id)) == (
        Status.REJECTED,
        Status.OPEN,
    )


def test_sync_finds_a_new_idea_only_in_older_lists_with_two_grace_cards(
    tmp_path: Path, raw_deck: Json, card_db_file: Path
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    (stored.folder / "profile.toml").write_text(
        '[grace]\n"Mind Stone" = 10\n"Arcane Signet" = 10\n', encoding="utf-8"
    )
    matching = [(i, [MAGDA], ["Arcane Signet", "Mind Stone", "High-Speed Hoverbike"]) for i in range(1, 9)]
    fake.topdeck.events = [
        topdeck_event("grace-only", "2026-07-10T10:00:00Z", 64, 8, matching),
        topdeck_event("unrelated", "2026-07-11T10:00:00Z", 64, 8, [(1, [MAGDA], ["Mind Stone"])]),
    ]

    def unpaced(_: float) -> Pacer:
        return Pacer(0)

    steps: list[str] = []
    outcome = run_sync(
        replace(services(tmp_path, fake), pacer_factory=unpaced),
        Workspace(tmp_path / "decks"),
        "TESTER",
        MetaSettings(peer_decks=0),
        SyncOptions(cards=False),
        on_progress=steps.append,
    )
    assert any("looking for grace cards" in step for step in steps), outcome.warnings
    idea = read_board(stored.folder).find("High-Speed Hoverbike")
    assert idea is not None, outcome.warnings
    assert idea.origin is Origin.META


def test_a_sync_warns_when_too_few_lists_hold_the_grace_cards_to_isolate_on_them(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    profile = stored.folder / "profile.toml"
    profile.write_text(
        '[grace]\n"High-Speed Hoverbike" = 3\n\n[isolate]\ngrace_cards = 1\n', encoding="utf-8"
    )

    # Three of the ten lists run it: under the five that isolating needs.
    outcome = sync_outcome(tmp_path, fake, monkeypatch, lists_with("High-Speed Hoverbike", 3))

    assert [w for w in outcome.warnings if "isolating" in w] == [
        (
            f"{stored.deck.short_name}: isolating lists with 1+ grace cards matched only 3 of 10, "
            "under the 5 needed: using the grace weights alone"
        )
    ]


def test_a_sync_says_nothing_when_enough_lists_hold_the_grace_cards_to_isolate_on_them(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    profile = stored.folder / "profile.toml"
    profile.write_text(
        '[grace]\n"High-Speed Hoverbike" = 3\n\n[isolate]\ngrace_cards = 1\n', encoding="utf-8"
    )

    outcome = sync_outcome(tmp_path, fake, monkeypatch, lists_with("High-Speed Hoverbike", 5))

    assert not [w for w in outcome.warnings if "isolating" in w]


def test_a_sync_judges_an_alike_idea_only_when_every_commander_group_was_read(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    (stored.folder / "profile.toml").write_text(
        'version = 1\n[ideas]\ncommanders = ["The Gitrog Monster"]\n', encoding="utf-8"
    )
    with CardDb(card_db_file) as db:
        signet = BoardService(stored.folder, stored.deck, db, now=lambda: NOW).propose(
            "Arcane Signet", Actor.CMDR, origin=Origin.ADJACENT
        )
    # Arcane Signet is in 1 of 4 pooled decks, under the half a staple needs.
    pool = tuple(peer(i, ["Arcane Signet"] if i == 1 else []) for i in range(1, 5))
    data = lists_with("High-Speed Hoverbike", 9)

    partial = sync_outcome(tmp_path, fake, monkeypatch, data, AdjacentDecks(pool, (), (), groups_failed=True))
    assert (partial.turned_down, status_of(stored.folder, signet.id)) == ({}, Status.OPEN)

    whole = sync_outcome(tmp_path, fake, monkeypatch, data, AdjacentDecks(pool, ()))
    assert whole.turned_down == {stored.deck.short_name: ["Arcane Signet"]}


HELD_LATER = ("Disruptor Flute", "Battered Golem")


def test_a_sync_closes_the_open_ideas_the_main_deck_holds_and_keeps_the_others(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    # Proposed while the deck lacked the first two; a save or the user on Archidekt put them in since.
    earlier = replace(stored.deck, cards=tuple(c for c in stored.deck.cards if c.name not in HELD_LATER))
    with CardDb(card_db_file) as db:
        service = BoardService(stored.folder, earlier, db, now=lambda: NOW)
        flute = service.propose("Disruptor Flute", Actor.CMDR, origin=Origin.META)
        golem = service.propose("Battered Golem", Actor.YOU)
        # In the Sideboard, in the Maybeboard, and a basic land the deck can always take more of.
        warp = service.propose("Chaos Warp", Actor.YOU)
        hoverbike = service.propose("High-Speed Hoverbike", Actor.CMDR, origin=Origin.META)
        mountain = service.propose("Mountain", Actor.YOU)

    outcome = sync_outcome(tmp_path, fake, monkeypatch, lists_with("High-Speed Hoverbike", 9))

    cards = {"flute": flute, "golem": golem, "warp": warp, "hoverbike": hoverbike, "mountain": mountain}
    assert {name: status_of(stored.folder, card.id) for name, card in cards.items()} == {
        "flute": Status.APPLIED,
        "golem": Status.APPLIED,
        "warp": Status.OPEN,
        "hoverbike": Status.OPEN,
        "mountain": Status.OPEN,
    }
    closed = read_board(stored.folder).find(flute.id)
    assert closed is not None
    assert closed.note == "already in the deck"
    assert outcome.closed == {stored.deck.short_name: ["Disruptor Flute", "Battered Golem"]}
    assert outcome.turned_down == {}
    [first, second] = [a for a in read_activity(stored.folder) if a.action == "closed"]
    assert (first.actor, first.card, first.detail) == (Actor.CMDR, "Disruptor Flute", "already in the deck")
    assert second.card == "Battered Golem"
    assert fake.writes == []


def test_a_sync_clears_the_count_changes_the_deck_already_meets_and_keeps_the_others(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    # Queued while the deck held four Mountains and one Disruptor Flute; it holds six Mountains now.
    earlier = copy.deepcopy(raw_deck)
    for entry_ in earlier["cards"]:
        if entry_["card"]["oracleCard"]["name"] == "Mountain":
            entry_["quantity"] = 4
    with CardDb(card_db_file) as db:
        service = BoardService(stored.folder, parse_deck(earlier), db, now=lambda: NOW)
        service.set_count("Mountain", 6, Actor.YOU)
        service.set_count("Disruptor Flute", 0, Actor.YOU)

    outcome = sync_outcome(tmp_path, fake, monkeypatch, lists_with("High-Speed Hoverbike", 9))

    assert [c.name for c in read_board(stored.folder).counts] == ["Disruptor Flute"]
    assert outcome.counts_cleared == {stored.deck.short_name: ["Mountain 4 → 6"]}
    [entry_] = [a for a in read_activity(stored.folder) if a.action == "count change done"]
    assert (entry_.actor, entry_.card, entry_.detail) == (Actor.CMDR, "Mountain", "4 → 6; the deck holds 6")
    assert fake.writes == []


def test_a_sync_leaves_a_queued_card_the_deck_now_holds_for_review_to_mark_applied(
    tmp_path: Path, raw_deck: Json, card_db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, stored = populated(tmp_path, raw_deck, card_db_file)
    with CardDb(card_db_file) as db:
        service = BoardService(stored.folder, stored.deck, db, now=lambda: NOW)
        warp = service.propose("Chaos Warp", Actor.YOU)
        service.decide(warp.id, Status.ADD, Actor.YOU, choice="Disruptor Flute")
    # The deck as a later pull finds it: Chaos Warp moved from the Sideboard into a category in the deck.
    moved = copy.deepcopy(raw_deck)
    for entry_ in moved["cards"]:
        if entry_["card"]["oracleCard"]["name"] == "Chaos Warp":
            entry_["categories"] = ["Stax"]
    Workspace(tmp_path / "decks").save(parse_deck(moved))

    outcome = sync_outcome(tmp_path, fake, monkeypatch, lists_with("High-Speed Hoverbike", 9))

    assert status_of(stored.folder, warp.id) is Status.ADD
    assert outcome.closed == {}
