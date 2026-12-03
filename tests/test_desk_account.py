"""Signing in and out of the app, and syncing from it (ADR 0023)."""

import logging
import shutil
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from commander import deckprofile
from commander import desk as desk_module
from commander.buy import BuyService
from commander.carddb import CARD_DB_FILE
from commander.config import read_config
from commander.credentials import CardmarketSessionStore, SessionCookie
from commander.deckcache import Clock
from commander.desk import Desk, DeskSettings, sync_summary
from commander.metadata import MetaData
from commander.net import Pacer
from commander.sync import SyncResult, SyncStatus
from commander.syncrun import CardState, CardStatus, SyncOutcome
from commander.weightedshare import ShareTable
from conftest import PASSWORD, REFRESH_TOKEN, FakeArchidekt, Json, MemoryTokenStore
from test_desk import NOW, probing

if TYPE_CHECKING:
    from collections.abc import Callable


class Env:
    """A desk with no account yet, a config file under tmp_path, and the fake Archidekt with one deck."""

    def __init__(self, tmp_path: Path, raw_deck: Json, card_db_file: Path) -> None:
        cache = tmp_path / "cache"
        cache.mkdir()
        shutil.copy(card_db_file, cache / CARD_DB_FILE)
        self.fake = FakeArchidekt()
        self.fake.put(raw_deck)
        self.config = tmp_path / "Commander" / "config.toml"
        self.documents = tmp_path / "docs"
        self.tokens = MemoryTokenStore()
        self.pending: list[Callable[[], None]] = []
        self.settings = DeskSettings(
            tmp_path / "no-decks-yet",
            cache / CARD_DB_FILE,
            None,
            config=self.config,
            documents=self.documents,
        )

    def desk(
        self, *, inline: bool = True, warm_up: "Callable[[Callable[[], None]], object] | None" = None
    ) -> Desk:
        # Inline, the sync runs inside sign_in; otherwise it waits in `pending`, as if still running.
        return Desk(
            self.settings,
            client_factory=self.fake.client,
            token_store=self.tokens,
            now=lambda: NOW,
            pacer_factory=lambda _: Pacer(0),
            background=(lambda work: work()) if inline else self.pending.append,
            warm_up=warm_up,
        )


@pytest.fixture
def env(tmp_path: Path, raw_deck: Json, card_db_file: Path) -> Env:
    return Env(tmp_path, raw_deck, card_db_file)


def sync_of(answer: Json) -> Json:
    return cast("Json", answer["sync"])


def test_a_first_sign_in_saves_the_account_gives_it_a_folder_and_syncs(env: Env) -> None:
    desk = env.desk()
    assert desk.account() == {
        "user": None,
        "signedIn": False,
        "sync": {
            "running": False,
            "progress": "",
            "summary": None,
            "failed": False,
            "warnings": [],
            "decks": {},
        },
    }
    answer = desk.sign_in(" TESTER ", PASSWORD)
    assert (answer["user"], answer["signedIn"]) == ("TESTER", True)
    folder = env.documents / "Commander" / "decks-TESTER"
    config = read_config(env.config)
    assert (config.user, config.workspace) == ("TESTER", folder)
    assert env.tokens.get("tester") == REFRESH_TOKEN
    status = sync_of(answer)
    assert status["running"] is False
    assert str(status["summary"]).startswith("Synced 1 deck, 1 changed")
    assert (folder / "10000001-sample-deck" / "deck.json").is_file()
    assert [d["short"] for d in cast("list[Json]", desk.decks()["decks"])] == ["Magda"]


def test_a_refused_login_changes_nothing(env: Env) -> None:
    desk = env.desk()
    answer = desk.sign_in("TESTER", "wrong")
    assert "refused the login" in str(answer["error"])
    assert not env.config.exists()
    assert desk.account()["signedIn"] is False


def test_the_password_never_reaches_the_log(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="commander.desk")
    env.desk().sign_in("TESTER", PASSWORD)
    assert "bridge call sign_in (arguments withheld)" in caplog.text
    assert PASSWORD not in caplog.text


def test_signing_out_removes_the_login_and_forgets_the_account(env: Env) -> None:
    desk = env.desk()
    desk.sign_in("TESTER", PASSWORD)
    answer = desk.sign_out()
    assert (answer["user"], answer["signedIn"]) == (None, False)
    assert env.tokens.get("tester") is None
    config = read_config(env.config)
    assert config.user is None
    # The folder is remembered for the next sign-in.
    assert config.workspaces == {"tester": env.documents / "Commander" / "decks-TESTER"}


def test_signing_out_removes_the_saved_cardmarket_session(env: Env) -> None:
    # ADR 0067: the live Cardmarket session in Credential Manager goes with the sign-out.
    desk = env.desk()
    desk.sign_in("TESTER", PASSWORD)
    CardmarketSessionStore().put(SessionCookie("PHPSESSID", "xyz", ".cardmarket.com", "/"))
    desk.sign_out()
    assert CardmarketSessionStore().get() is None


def test_signing_in_or_out_makes_the_buy_screen_forget_the_wants_list_it_remembered(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    forgot: list[str] = []

    def forget(_service: BuyService) -> None:
        forgot.append("forgot")

    monkeypatch.setattr(BuyService, "forget_wants_list", forget)
    desk = env.desk()

    desk.sign_in("TESTER", PASSWORD)
    assert forgot == ["forgot"]

    desk.sign_out()
    assert forgot == ["forgot", "forgot"]


def test_signing_in_again_drops_the_shares_kept_for_the_last_account(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    computed: list[int] = []
    real = deckprofile.weighted_shares

    def counting(
        data: MetaData | None, *, now: Clock, grace: Mapping[str, float], isolate: int | None
    ) -> ShareTable:
        computed.append(1)
        return real(data, now=now, grace=grace, isolate=isolate)

    monkeypatch.setattr(deckprofile, "weighted_shares", counting)
    desk = env.desk()
    desk.sign_in("TESTER", PASSWORD)
    deck_id = int(cast("list[Json]", desk.decks()["decks"])[0]["id"])

    # Signing in also merges the deck, which works out its own shares: count only the deck views'.
    before = len(computed)
    desk.deck(deck_id)
    desk.deck(deck_id)
    assert len(computed) == before + 1

    desk.sign_out()
    desk.sign_in("TESTER", PASSWORD)
    before = len(computed)
    desk.deck(deck_id)
    assert len(computed) == before + 1


def test_the_first_deck_view_after_signing_in_to_an_account_with_decks_warms_its_other_decks(
    env: Env,
) -> None:
    # Each warm-up runs after the bridge call that queued it, as the app's own thread waits for one to end.
    jobs: list[Callable[[], None]] = []
    ran = 0

    def run_queued() -> None:
        nonlocal ran
        while ran < len(jobs):
            jobs[ran]()
            ran += 1

    desk = env.desk(warm_up=jobs.append)
    desk.sign_in("TESTER", PASSWORD)
    run_queued()
    deck_id = int(cast("list[Json]", desk.decks()["decks"])[0]["id"])
    desk.deck(deck_id)
    run_queued()
    before = len(jobs)

    # The account's folder holds its decks now, so signing in again starts no sync to warm after.
    desk.sign_out()
    desk.sign_in("TESTER", PASSWORD)
    assert len(jobs) == before
    desk.deck(deck_id)
    run_queued()
    desk.deck(deck_id)
    assert len(jobs) == before + 1


def test_signing_in_and_out_is_logged_without_the_password(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    desk = env.desk()
    folder = env.documents / "Commander" / "decks-TESTER"
    with caplog.at_level(logging.INFO, logger="commander.desk"):
        desk.sign_in("TESTER", PASSWORD)
        desk.sign_out()
    assert f"signed in as TESTER; decks in {folder}" in caplog.text
    assert f"signed out TESTER; decks stay in {folder}" in caplog.text
    assert PASSWORD not in caplog.text
    assert REFRESH_TOKEN not in caplog.text


def test_the_first_sync_after_signing_in_says_who_started_it(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="commander.desk"):
        env.desk(inline=False).sign_in("TESTER", PASSWORD)
    assert "sync started for TESTER (first sign-in)" in caplog.messages


def test_syncing_needs_an_account(env: Env) -> None:
    assert env.desk().sync() == {"error": "Sign in to Archidekt first."}


def test_no_second_sync_and_no_account_change_while_one_runs(env: Env) -> None:
    desk = env.desk(inline=False)
    answer = desk.sign_in("TESTER", PASSWORD)
    assert sync_of(answer)["running"] is True
    assert sync_of(answer)["progress"] == "Starting the sync"
    desk.sync()
    assert len(env.pending) == 1
    refused_in = desk.sign_in("TESTER", PASSWORD)
    refused_out = desk.sign_out()
    assert refused_in == {"error": "Wait for the sync to finish, then sign in."}
    assert refused_out == {"error": "Wait for the sync to finish, then sign out."}
    # The status text is at most 12 words (ui.md); the phase the sync is in goes to the log instead.
    assert all(len(str(answer["error"]).split()) <= 12 for answer in (refused_in, refused_out))
    env.pending.pop()()
    assert sync_of(desk.account())["running"] is False


def test_a_sync_asked_for_while_signing_in_or_out_is_refused_and_the_first_sign_in_still_syncs(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.settings = replace(env.settings, user="TESTER")
    desk = env.desk(inline=False)
    during: list[Json] = []
    monkeypatch.setattr(
        desk_module, "switch_account", probing(desk_module.switch_account, lambda: during.append(desk.sync()))
    )
    monkeypatch.setattr(
        desk_module, "forget_account", probing(desk_module.forget_account, lambda: during.append(desk.sync()))
    )
    assert sync_of(desk.sign_in("TESTER", PASSWORD))["running"] is True
    env.pending.pop()()
    desk.sign_out()
    assert during == [
        {"error": "Wait for the sign-in to finish, then sync."},
        {"error": "Wait for the sign-out to finish, then sync."},
    ]
    assert env.pending == []


def _outcome(statuses: list[SyncStatus], cards: CardStatus) -> SyncOutcome:
    results = [SyncResult(i, f"Deck {i}", status) for i, status in enumerate(statuses)]
    return SyncOutcome(results, cards, None)


SKIPPED = CardStatus(CardState.SKIPPED, "")


def test_the_summary_counts_decks_in_the_singular_and_the_plural() -> None:
    assert sync_summary(_outcome([SyncStatus.UPDATED], SKIPPED)) == "Synced 1 deck, 1 changed."
    assert (
        sync_summary(_outcome([SyncStatus.UPDATED, SyncStatus.UNCHANGED], SKIPPED))
        == "Synced 2 decks, 1 changed."
    )
    removed = sync_summary(_outcome([SyncStatus.UPDATED, SyncStatus.REMOVED], SKIPPED))
    assert removed == "Synced 1 deck, 1 changed, 1 removed."
    two_removed = sync_summary(_outcome([SyncStatus.REMOVED, SyncStatus.REMOVED], SKIPPED))
    assert two_removed == "Synced 0 decks, 0 changed, 2 removed."
    one = sync_summary(_outcome([SyncStatus.FAILED, SyncStatus.UNCHANGED], SKIPPED))
    assert one == "Sync finished with problems: 1 deck failed; see the log."
    two = sync_summary(_outcome([SyncStatus.FAILED, SyncStatus.FAILED], SKIPPED))
    assert two == "Sync finished with problems: 2 decks failed; see the log."


def test_the_summary_says_an_old_deck_folder_could_not_be_deleted_and_does_not_count_it_as_synced() -> None:
    results = [
        SyncResult(1, "Deck 1", SyncStatus.UPDATED),
        SyncResult(2, "gone", SyncStatus.MISSING_UPSTREAM, error="could not delete", pending_removal=True),
    ]
    one = sync_summary(SyncOutcome(results, SKIPPED, None))
    assert one == "1 old deck folder couldn't be deleted; see the log."
    assert len(one.split()) <= 12
    results.append(SyncResult(3, "gone too", SyncStatus.MISSING_UPSTREAM, pending_removal=True))
    two = sync_summary(SyncOutcome(results, SKIPPED, None))
    assert two == "2 old deck folders couldn't be deleted; see the log."
    both = sync_summary(SyncOutcome([*results, SyncResult(4, "Deck 4", SyncStatus.FAILED)], SKIPPED, None))
    assert both == (
        "Sync finished with problems: 1 deck failed, 2 old deck folders couldn't be deleted; see the log."
    )


def test_the_summary_names_a_card_data_failure() -> None:
    failed = CardStatus(CardState.FAILED, "Scryfall is down; the previous card data is kept")
    card_only = sync_summary(_outcome([SyncStatus.UNCHANGED], failed))
    assert card_only == (
        "Sync finished with problems: card data failed (Scryfall is down; the previous card data is kept);"
        " see the log."
    )
    both = sync_summary(_outcome([SyncStatus.FAILED], failed))
    assert both.startswith("Sync finished with problems: 1 deck failed, card data failed (")


def test_a_deck_the_app_does_not_have_says_to_press_the_update_button(env: Env) -> None:
    answer = env.desk().deck(1)
    assert answer == {"error": f"deck 1 is not in {env.settings.workspace}; press Sync"}


def test_check_login_reports_expired_when_archidekt_refuses_the_saved_token(env: Env) -> None:
    desk = env.desk()
    desk.sign_in("TESTER", PASSWORD)
    env.fake.refresh_tokens.clear()

    assert desk.check_login() == {"expired": True, "reason": "the saved Archidekt login has expired"}


def test_check_login_reports_not_expired_when_valid_or_offline(env: Env) -> None:
    desk = env.desk()
    desk.sign_in("TESTER", PASSWORD)
    assert desk.check_login() == {"expired": False}

    def offline() -> object:
        raise desk_module.NetworkError("no connection")

    offline_desk = Desk(
        replace(env.settings, user="TESTER"),
        client_factory=offline,  # type: ignore[arg-type]
        token_store=env.tokens,
        now=lambda: NOW,
        pacer_factory=lambda _: Pacer(0),
    )
    assert offline_desk.check_login() == {"expired": False}
