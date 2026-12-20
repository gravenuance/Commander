"""What the desktop app can ask of cmdr: decks, boards, card search, decisions, previews and saves.

Every public method answers with a JSON-ready dict, {"error": "..."} on an expected failure, so nothing
raises into the web page. Each call opens its own card database connection: the window calls in from
several threads, and a SQLite connection belongs to one. Every write to a deck's board, profile or Archidekt
refuses while a sync runs, and a sync refuses while one of them runs.
"""

import logging
import math
import threading
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import Enum
from functools import partial, wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from commander import __version__
from commander.answers import card_key
from commander.apply import NotYourDeckError, Resolution, SaveError, default_category, type_category
from commander.archidekt import ArchidektError, AuthError, SignInRequiredError
from commander.archidekt_edit import (
    ArchidektAuth,
    ArchidektEditor,
    ReadBackError,
)
from commander.background import in_background
from commander.board import (
    BOARD_FILE,
    Actor,
    BoardCard,
    BoardError,
    BoardNotes,
    BoardService,
    Relabel,
    ReplaceOption,
    Status,
    activity_json,
    board_digest,
    board_stamp,
    card_json,
    count_json,
    held_keys,
    read_board,
    read_recent_activity,
)
from commander.boardsave import BoardSave, preview_board, save_board
from commander.bracket import CACHE_FOLDER as SPELLBOOK_CACHE_FOLDER
from commander.bracket import (
    EstimateResult,
    cached_effective_deck,
    cached_estimate,
    cached_floor,
    effective_bracket,
    estimate_cache,
    estimate_deck,
)
from commander.bracketcheck import check_bracket, check_json, estimate_brackets
from commander.bracketpreview import preview_json, spellbook_preview
from commander.budget import resolved_budget
from commander.buy import BuyEngine, BuyService
from commander.buysettings import BUY_FILE, BuyError, BuyStore, check_flag, check_whole_number
from commander.buywindows import production_engine
from commander.carddb import CardDataError, CardDb, CardInfo, CardText, ResolvedCard, Role
from commander.changetext import change_mark, change_text
from commander.config import (
    ConfigError,
    MetaSettings,
    documents_dir,
    environment,
    forget_account,
    switch_account,
    validate_user,
)
from commander.credentials import (
    CardmarketSessionStore,
    CredentialError,
    KeyringKeyStore,
    KeyStore,
    TokenStore,
    check_api_key,
)
from commander.deckcache import NOT_FETCHED, AnswerSource, DeckCache, FilesRead, logging_reads
from commander.deckexport import cardmarket_wants_text, topdeck_text
from commander.deckgrid import image_url
from commander.decklocks import DeckLocks
from commander.deckprofile import (
    MAX_ADJACENT,
    MAX_LIST,
    MAX_TEXT,
    PROFILE_FILE,
    Profile,
    ProfileError,
    read_profile,
)
from commander.deckthemes import merge_themes
from commander.deckview import card_images, decklist_json
from commander.fetchpriority import FetchPriority
from commander.fsutil import files_stamp
from commander.grace import GraceSearch
from commander.ideas import gather_idea_pools, idea_labels, merge_deck_ideas
from commander.labels import LabelError, label_options, set_label
from commander.landswap import comparison_lists, guard_json
from commander.leanings import leaning_json
from commander.manabase import ALTERNATIVE_COST_TAGS, analyse_mana, mana_json
from commander.manaplan import BASIC_NAMES, LandOption, ManaPlan, plan_json, suggest_mana
from commander.meta import analyse
from commander.metadata import (
    NOT_READ,
    MetaData,
    MetaSources,
    cache_stamp,
    gather_for,
    gather_grace,
    meta_sources,
    topdeck_client,
)
from commander.metajson import report_json
from commander.metapanel import combo_groups, key_card_rows, stopper_rows, untouched
from commander.models import CEDH_BRACKET, Deck
from commander.net import Fetcher, LazyClient, NetworkError, Pacer
from commander.peersearch import SEARCH_INTERVAL_SECONDS
from commander.previews import PREVIEWS_FILE, PreviewFit, fitting_previews, local_day, read_previews
from commander.profileedit import save_settings
from commander.spellbook import FRESH_FOR, BracketEstimate, SpellbookClient
from commander.store import SNAPSHOT_FILE, StoredDeck, Workspace, WorkspaceError
from commander.suggest import CACHE_FOLDER as COMBOS_CACHE_FOLDER
from commander.suggest import DEFAULT_TARGETS, combos_cache, deck_identity, fresh_saved_combos, name_keys
from commander.sync import PullWatch, SyncStatus
from commander.syncrun import CardState, FetchState, SyncOptions, SyncOutcome, SyncServices, run_sync
from commander.targets import CutRules, Target, deck_counts, deck_cut_rules, targets_for, with_ideas
from commander.topdeck import DEVELOPERS_URL, NO_KEY_MESSAGE, TopdeckError, TopdeckKeyError
from commander.updates import UpdateError, Updater, running_exe
from commander.viewscore import VIEWS_FILE, ViewScores
from commander.weightedshare import (
    MAX_GRACE,
    ShareTable,
    SourceShare,
    WeightedShare,
    idea_shares,
    share_label,
    share_tip,
    weighted_shares,
)

if TYPE_CHECKING:
    import httpx

log = logging.getLogger(__name__)

ACTIVITY_SHOWN = 60
_MAX_MESSAGE_WORDS = 12  # ui.md
# Between a failed or warning sync's summary and that of the sync it handed over to.
_THEN = " Then: "
_EXPECTED = (
    BoardError,
    CardDataError,
    ConfigError,
    NetworkError,
    UpdateError,
    ArchidektError,
    TopdeckError,
    AuthError,
    CredentialError,
    BuyError,
    SaveError,
    NotYourDeckError,
    WorkspaceError,
    LabelError,
    OSError,
)
_DECISIONS = {"add": Status.ADD, "reject": Status.REJECTED, "reopen": Status.OPEN}
# The settings pane's autocomplete: names offered at once, and the letters before tags are searched.
MAX_SUGGESTIONS = 12
MIN_TAG_SEARCH = 2
# Page errors reach the log up to this many per session, each distinct one once, cut to these lengths.
MAX_PAGE_ERRORS = 20
PAGE_ERROR_MESSAGE_CHARS = 500
PAGE_ERROR_SOURCE_CHARS = 200
PAGE_ERROR_STACK_CHARS = 1500

# How long the warm-up waits for the bridge to fall idle before it looks at whether it was told to stop, and
# how long closing the app waits for it to let go.
WARM_POLL_SECONDS = 0.25
WARM_CLOSE_SECONDS = 2.0

type Json = dict[str, object]


class Traffic:
    """How many bridge calls run now, so work in the background can step aside for them."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._running = 0

    @contextmanager
    def call(self) -> Generator[None]:
        with self._changed:
            self._running += 1
        try:
            yield
        finally:
            with self._changed:
                self._running -= 1
                if not self._running:
                    self._changed.notify_all()

    def wait_idle(self, stop: threading.Event) -> bool:
        """Block until no bridge call runs; False, at once or within WARM_POLL_SECONDS, once `stop` is set."""
        with self._changed:
            while self._running and not stop.is_set():
                self._changed.wait(WARM_POLL_SECONDS)
            return not stop.is_set()


def _guarded[**P](method: Callable[P, Json]) -> Callable[P, Json]:
    """Turn expected failures into {"error": message}; log the rest and say where the details are."""
    return _guard(method, show_args=True)


def _guarded_secret[**P](method: Callable[P, Json]) -> Callable[P, Json]:
    """As _guarded, for a call that carries a password: its arguments never reach the log."""
    return _guard(method, show_args=False)


def _guard[**P](method: Callable[P, Json], *, show_args: bool) -> Callable[P, Json]:
    @wraps(method)
    def call(*args: P.args, **kwargs: P.kwargs) -> Json:
        log.debug("bridge call %s %s", method.__name__, args[1:] if show_args else "(arguments withheld)")
        desk = cast("Desk", args[0])
        try:
            with desk._traffic.call():  # noqa: SLF001 # pyright: ignore[reportPrivateUsage]
                return method(*args, **kwargs)
        except CardDataDownloadingError as error:
            # A routine wait, already logged where it was raised.
            return {"error": _app_text(error)}
        except _EXPECTED as error:
            log.warning("%s failed: %s", method.__name__, error)
            answer: Json = {"error": _app_text(error)}
            if isinstance(error, SignInRequiredError):
                answer["signInRequired"] = True
            return answer
        except Exception:
            log.exception("%s failed unexpectedly", method.__name__)
            return {"error": "Something went wrong; the details are in the log."}

    return call


def _app_text(error: Exception) -> str:
    """The error's message plus what to press in the app; shared modules leave the remedy to the front end."""
    if isinstance(error, SignInRequiredError):
        return f"{error}. Sign in to Archidekt."
    if isinstance(error, ReadBackError):
        return f"{error}. Press Sync."
    return str(error)


def _sync_thread(work: Callable[[], None]) -> object:
    return in_background(work, name="app-sync")


def warm_thread(work: Callable[[], None]) -> object:
    return in_background(work, name="app-warm")


def _buy_thread(work: Callable[[], None]) -> object:
    return in_background(work, name="app-buy")


class CardDataDownloadingError(CardDataError):
    """The card data is missing or old only because the running sync is downloading it."""


class _Wait(Enum):
    """Why a write waits for the running sync, as its refusal is logged."""

    SYNC = ""
    DECK = "still syncing"
    CARDS = "card data downloading"


class _SyncStart(Enum):
    """What asking for a sync did; the values are what `clear_rejected` tells the page."""

    STARTED = "started"
    # One was under way already, and it was left alone.
    RUNNING = "running"
    # One was under way already; a sync of the asked-for decks starts when it ends.
    QUEUED = "queued"
    # Nothing could start it: no account to sync, or a write under way.
    NONE = "none"


@dataclass(slots=True)
class _SyncState:
    """The app's one sync at a time; guarded by Desk._sync_lock."""

    running: bool = False
    progress: str = ""
    started_at: datetime | None = None
    summary: str | None = None
    failed: bool = False
    warnings: list[str] = field(default_factory=list[str])
    # Each deck's step in the ideas phase while the sync runs; nothing is kept once it ends.
    decks: dict[int, FetchState] = field(default_factory=dict[int, FetchState])
    # Set once the pull has listed the decks; until then it may write any of them (ADR 0042).
    listed: bool = False
    # The decks the pull will still write; a write to one of these waits, the rest go through under the
    # deck's lock.
    pulling: set[int] = field(default_factory=set[int])
    # Set once the card data is in place, or will not change; until then a write that looks cards up waits.
    cards_ready: bool = False

    def wait_for(self, deck_id: int | None, *, needs_cards: bool) -> _Wait | None:
        """What a write to this deck (None: to no one deck) must wait for now; None when it may go ahead."""
        if not self.running:
            return None
        if deck_id is None:
            return _Wait.SYNC
        if not self.listed or deck_id in self.pulling:
            return _Wait.DECK
        if needs_cards and not self.cards_ready:
            return _Wait.CARDS
        return None


def sync_summary(outcome: SyncOutcome) -> str:
    """One line for the status bar: what changed, or what failed."""
    counts = {status: sum(1 for r in outcome.results if r.status is status) for status in SyncStatus}
    problems: list[str] = []
    if failed := counts[SyncStatus.FAILED]:
        problems.append(f"{_decks(failed)} failed")
    if outcome.cards.state is CardState.FAILED:
        problems.append(f"card data failed ({outcome.cards.detail})")
    if pending := sum(1 for r in outcome.results if r.pending_removal):
        problems.append(f"{pending} old deck {'folder' if pending == 1 else 'folders'} couldn't be deleted")
    if len(problems) == 1 and pending:
        return f"{problems[0]}; see the log."
    if problems:
        return f"Sync finished with problems: {', '.join(problems)}; see the log."
    changed = counts[SyncStatus.NEW] + counts[SyncStatus.UPDATED]
    removed = counts[SyncStatus.REMOVED]
    gone = f", {removed} removed" if removed else ""
    return f"Synced {_decks(len(outcome.results) - removed)}, {changed} changed{gone}."


def _decks(count: int) -> str:
    return f"{count} deck{'' if count == 1 else 's'}"


@dataclass(slots=True, frozen=True)
class _Sample:
    stamp: str
    supplemental: FilesRead
    data: MetaData | None
    shares: ShareTable
    ideas: ShareTable


@dataclass(slots=True, frozen=True)
class DeskSettings:
    workspace: Path
    card_db: Path
    # None until `cmdr init` sets a username; previews and saves need it.
    user: str | None
    meta: MetaSettings = field(default_factory=MetaSettings)
    # The config file that sign-in writes the account to, and where a first account's decks go.
    config: Path | None = None
    documents: Path | None = None
    # The config file's [targets], over suggest's defaults and under each deck profile's.
    targets: Mapping[Role, int] = field(default_factory=dict[Role, int])

    @property
    def cache(self) -> Path:
        # The card database lives in the cache folder, beside the meta answers.
        return self.card_db.parent


class Desk:
    def __init__(
        self,
        settings: DeskSettings,
        *,
        client_factory: Callable[[], "httpx.Client"],
        token_store: TokenStore,
        now: Callable[[], datetime],
        pacer_factory: Callable[[float], Pacer] = Pacer,
        background: Callable[[Callable[[], None]], object] | None = None,
        updater: Updater | None = None,
        quit_app: Callable[[], None] = lambda: None,
        warm_up: Callable[[Callable[[], None]], object] | None = None,
        buy_engine: BuyEngine | None = None,
    ) -> None:
        self._settings = settings
        # New versions from GitHub (ADR 0059), and how the app closes after it starts one.
        self._updater = updater or Updater(client_factory, __version__, running_exe())
        self._quit_app = quit_app
        self._pacer_factory = pacer_factory
        # One Archidekt pacer shared by syncs and interactive deck edits so 429 cool-downs apply to both.
        self._archidekt_pacer = pacer_factory(SEARCH_INTERVAL_SECONDS)
        # Runs the sync off the window's thread; tests run it inline.
        self._background: Callable[[Callable[[], None]], object] = background or _sync_thread
        self._workspace = Workspace(settings.workspace)
        self._client_factory = client_factory
        self._token_store = token_store
        self._topdeck_keys: KeyStore = KeyringKeyStore()
        self._now = now
        # Per deck: the day and bracket, and the cache files the meta answers were read from; then what was
        # made of them.
        self._pools: dict[int, tuple[str, FilesRead, MetaData]] = {}
        self._tables: dict[int, _Sample] = {}
        self._rules: dict[int, tuple[str, CutRules]] = {}
        # The deck list's rows by deck folder, each with the stamp of the files it was made from.
        self._rows: dict[Path, tuple[str, Json]] = {}
        # Per deck: the meta panel's answer, and the stamp of what it was made from.
        self._reports: dict[int, tuple[str, Json]] = {}
        # Per deck: the previews that fit it, and the stamp of what they were worked out from.
        self._previews: dict[int, tuple[str, list[PreviewFit]]] = {}
        # Per deck: the mana tab's view and plan, and the stamp of what they were worked out from.
        self._manas: dict[int, tuple[str, Json, ManaPlan | None]] = {}
        # Per deck: the bracket panel's answer from the cache, the stamp of what it was made from and when
        # the estimate it read was fetched, since a week after that Spellbook is asked again.
        self._brackets: dict[int, tuple[str, datetime, Json]] = {}
        self._sync_lock = threading.Lock()
        self._sync = _SyncState()
        # The decks whose sync was asked for while one ran; the running sync hands over to one of them when
        # it ends. Guarded by _sync_lock like the sync.
        self._resync: set[int] = set()
        # The end of the sync that handed over to them, until that sync ends too.
        self._handed_over: _SyncState | None = None
        # The end of the sync the queued decks waited for, while a write holds off their sync.
        self._waited_on: _SyncState | None = None
        # The page errors already logged, as (message, source, line), under their own lock.
        self._page_errors: set[tuple[str, str, int]] = set()
        self._page_errors_capped = False
        self._page_errors_lock = threading.Lock()
        # How often each deck is opened, and the deck open now; the sync fetches by both (ADR 0034).
        self._views = ViewScores(settings.cache / VIEWS_FILE, now)
        self._open_deck: int | None = None
        # Set while a sync runs, so a deck opened meanwhile goes first; guarded by _sync_lock like the sync.
        self._priority: FetchPriority | None = None
        # What each running write to the decks or Archidekt is called; guarded by _sync_lock like the sync.
        self._writes: list[str] = []
        # Held by each write to a deck and by the sync's ideas merge into it (ADR 0042).
        self._deck_locks = DeckLocks()
        # Runs the warm-up of the decks' kept answers off the window's thread; None for none (tests). The
        # app's `launch` closes the desk, which stops it.
        self._warm_up = warm_up
        self._traffic = Traffic()
        self._stop_warming = threading.Event()
        self._warm_lock = threading.Lock()
        # Guarded by _warm_lock: a warm-up is queued or running, and one more is wanted after it.
        self._warming = False
        self._warm_again = False
        # Set while no warm-up runs.
        self._warmed = threading.Event()
        self._warmed.set()
        # Whether a deck view has asked for the warm-up yet; the first one does.
        self._viewed = False
        # The Buy screen's choices live beside the config file; its scan runs off the window's thread.
        settings_folder = settings.config.parent if settings.config else settings.cache
        self._buy = BuyService(
            store=BuyStore(settings_folder / BUY_FILE),
            decks=lambda: [stored.deck for stored in self._workspace.load_all()],
            user=lambda: self._settings.user,
            engine=buy_engine or production_engine(client_factory, settings.cache, now),
            card_db=settings.card_db,
            background=background or _buy_thread,
        )

    @_guarded
    def account(self) -> Json:
        """Who is signed in, and how the app's sync is going."""
        user = self._settings.user
        return {
            "user": user,
            "signedIn": bool(user) and self._token_store.get(user or "") is not None,
            "sync": self._sync_json(),
        }

    @_guarded
    def check_login(self) -> Json:
        """Check whether the saved Archidekt login still works; network/offline errors are not expiry."""
        user = self._settings.user
        if not user or self._token_store.get(user) is None:
            return {"expired": False}
        try:
            with self._client_factory() as http:
                ArchidektAuth(Fetcher(http), self._token_store).access_token(user)
        except SignInRequiredError as error:
            log.warning("startup login check for %s: %s", user, error)
            return {"expired": True, "reason": str(error)}
        except (NetworkError, ArchidektError, AuthError, CredentialError) as error:
            log.info("startup login check skipped for %s: %s", user, error)
            return {"expired": False}
        return {"expired": False}

    @_guarded_secret
    def sign_in(self, user: str, password: str) -> Json:
        """Sign in to Archidekt, make the account the config's and switch to its decks (ADR 0023).

        The password goes to Archidekt's login only; the token is kept as `cmdr login` keeps it. A first
        sign-in, with no decks in the account's folder yet, starts a sync.
        """
        config = self._config()
        user = user.strip()
        validate_user(user)
        with self._writing("sign-in", "sign in") as busy:
            if busy:
                return busy
            with self._client_factory() as http:
                ArchidektAuth(Fetcher(http), self._token_store).login(user, user, password)
            folder = switch_account(config, user, documents=self._documents())
            self._use_account(user, folder)
            log.info("signed in as %s; decks in %s", user, folder)
        if not self._workspace.load_all():
            self._start_sync(user, "first sign-in")
        return self.account()

    @_guarded
    def sign_out(self) -> Json:
        """Remove the saved logins (Archidekt's and the Cardmarket session, ADR 0067) and forget the account;
        its deck folder stays for the next sign-in."""
        config = self._config()
        with self._writing("sign-out", "sign out") as busy:
            if busy:
                return busy
            user = self._settings.user
            if user:
                self._token_store.delete(user)
            forget_account(config)
            try:
                CardmarketSessionStore().delete()
            except CredentialError as error:
                # The account is signed out already; the session ends on Cardmarket's side by itself.
                log.warning("sign-out: %s", error)
            self._settings = replace(self._settings, user=None)
            self._buy.forget_wants_list()
            with self._sync_lock:
                # With no account there is nothing to sync them for.
                self._resync.clear()
                self._waited_on = None
            log.info("signed out %s; decks stay in %s", user, self._settings.workspace)
        return self.account()

    @_guarded
    def sync(self) -> Json:
        """Start syncing the account's decks in the background; sync_status follows it."""
        if isinstance(started := self._start_sync(self._user()), dict):
            return started
        return self._sync_json()

    @_guarded
    def sync_status(self) -> Json:
        return self._sync_json()

    @_guarded
    def update(self) -> Json:
        """A newer version of the app, if one is out (asked of GitHub once per run), and whether this app can
        install it itself, which only the exe can."""
        release = self._updater.newer_release()
        if release is None:
            return {"current": __version__, "latest": None}
        return {
            "current": __version__,
            "latest": release.tag,
            "page": release.page,
            "canInstall": self._updater.exe is not None,
        }

    @_guarded
    def install_update(self) -> Json:
        """Download the newer version, put it in place, start it and close this app (ADR 0059). Not while a
        sync runs: closing the app would cut it off mid-write."""
        with self._sync_lock:
            if self._sync.running:
                raise UpdateError("Wait for the sync to finish, then update.")
        started = self._updater.install_and_restart()
        # Closed whether or not the new exe started: this run cannot go on from the replaced exe.
        self._quit_app()
        return {"ok": True, "restarted": started}

    @_guarded
    def topdeck(self) -> Json:
        """Whether a TopDeck key is saved, and where the free per-user keys are issued."""
        return {"hasKey": self._topdeck_keys.get() is not None, "developers": DEVELOPERS_URL}

    @_guarded_secret
    def test_topdeck_key(self, key: str) -> Json:
        """Ask TopDeck whether it accepts the typed key, or the saved one when none is typed."""
        typed = key.strip()
        key = check_api_key(typed) if typed else self._saved_topdeck_key()
        with self._client_factory() as http:
            topdeck_client(http, self._pacer_factory, self._settings.cache, self._topdeck_keys).check_key(key)
        log.info("TopDeck accepted the %s key", "typed" if typed else "saved")
        return {"ok": True}

    @_guarded_secret
    def save_topdeck_key(self, key: str) -> Json:
        """Save the typed key once TopDeck accepts it."""
        key = check_api_key(key)
        with self._client_factory() as http:
            topdeck_client(http, self._pacer_factory, self._settings.cache, self._topdeck_keys).check_key(key)
        self._topdeck_keys.put(key)
        log.info("saved the TopDeck key")
        return self.topdeck()

    @_guarded
    def remove_topdeck_key(self) -> Json:
        removed = self._topdeck_keys.delete()
        log.info("removed the saved TopDeck key" if removed else "no TopDeck key was saved")
        return self.topdeck()

    def _saved_topdeck_key(self) -> str:
        key = self._topdeck_keys.get()
        if key is None:
            raise TopdeckKeyError(NO_KEY_MESSAGE)
        return key

    @_guarded
    def log_page_error(self, message: str, source: str, line: int, stack: str) -> Json:
        """Write an error the page's scripts raised to the log. Each distinct error is logged once, and no
        more than MAX_PAGE_ERRORS a session, so a page stuck in a loop cannot flood it."""
        seen = (str(message), str(source), int(line))
        with self._page_errors_lock:
            if seen in self._page_errors:
                return {}
            if len(self._page_errors) >= MAX_PAGE_ERRORS:
                first_over = not self._page_errors_capped
                self._page_errors_capped = True
                if first_over:
                    log.warning(
                        "page errors: more than %d this session; the rest are not logged", MAX_PAGE_ERRORS
                    )
                return {}
            self._page_errors.add(seen)
        trace = " | ".join(str(stack)[:PAGE_ERROR_STACK_CHARS].splitlines())
        log.warning(
            "page error: %r at %r:%d; stack: %s",
            str(message)[:PAGE_ERROR_MESSAGE_CHARS],
            str(source)[:PAGE_ERROR_SOURCE_CHARS],
            int(line),
            trace,
        )
        return {}

    def _config(self) -> Path:
        if self._settings.config is None:
            raise ConfigError("signing in needs the config file's location")
        return self._settings.config

    def _documents(self) -> Path:
        return self._settings.documents or documents_dir(environment())

    def _use_account(self, user: str, folder: Path) -> None:
        self._settings = replace(self._settings, user=user, workspace=folder)
        # The Cardmarket account may differ too, so its wants list is looked up again.
        self._buy.forget_wants_list()
        self._workspace = Workspace(folder)
        self._rows.clear()
        for memo in self._deck_memos():
            memo.clear()
        # The new account's first deck view warms its other decks, as the app's first one did.
        self._viewed = False
        with self._sync_lock:
            self._open_deck = None
            # Deck ids of the account left behind.
            self._resync.clear()
            self._waited_on = None

    @contextmanager
    def _writing(
        self, doing: str, then: str, deck_id: int | None = None, *, needs_cards: bool = True
    ) -> Generator[Json | None]:
        """Marks a write to the decks or Archidekt as running, so no sync starts meanwhile, and holds the
        deck's lock for a write to one deck.

        Yields the refusal instead, and marks nothing, while a sync runs: for a write to no one deck (signing
        in or out) throughout; for a deck's write while the pull may still write that deck; and, for a write
        that looks cards up (`needs_cards`), while the card data downloads. The check and the mark are one
        step under the lock, so a sync and a write cannot both start. Otherwise a deck's write waits only for
        the sync's own write to that deck (ADR 0042). The refusal is logged with the phase the sync is in, so
        the log shows why.

        Signing in or out takes no deck's lock and does not wait for a deck's write that is running: such a
        write holds its deck, user, workspace and token before its first call to Archidekt, so it finishes
        for the account it began with, in that account's folder.
        """
        target = None if deck_id is None else int(deck_id)
        with self._sync_lock:
            wait = self._sync.wait_for(target, needs_cards=needs_cards)
            phase, started_at = self._sync.progress, self._sync.started_at
            if wait is None:
                self._writes.append(doing)
        if wait is not None:
            log.info(
                "refused the %s%s%s: the sync has run for %s, now at: %s",
                doing,
                f" for deck {target}" if target is not None else "",
                f" ({wait.value})" if wait.value else "",
                self._elapsed(started_at),
                phase,
            )
            yield {"error": self._wait_text(wait, then, target)}
            return
        try:
            if target is None:
                yield None
            else:
                with self._deck_locks.hold(target):
                    yield None
        finally:
            with self._sync_lock:
                self._writes.remove(doing)
                # A sync that ended during the write left the decks cleared meanwhile for now.
                handed = self._hand_over() if self._settings.user else None
            if handed is not None and self._settings.user:
                self._launch_resync(self._settings.user, *handed)

    def _wait_text(self, wait: _Wait, then: str, deck_id: int | None) -> str:
        """The refusal shown to the user, within the 12-word budget (ui.md); the log line has the phase."""
        if wait is _Wait.CARDS:
            return f"Wait for the card data to finish downloading, then {then}."
        if wait is _Wait.DECK and deck_id is not None:
            text = f"Wait for {self._deck_name(deck_id)} to finish syncing, then {then}."
            if len(text.split()) > _MAX_MESSAGE_WORDS:  # a deck known by a long name of its own
                text = f"Wait for this deck to finish syncing, then {then}."
            return text
        return f"Wait for the sync to finish, then {then}."

    def _deck_name(self, deck_id: int) -> str:
        """The deck's short name for a message, read without its lock: the pull writes deck.json atomically,
        so this sees the old deck or the new one."""
        try:
            deck = self._workspace.load(deck_id)
        except WorkspaceError:
            deck = None
        return deck.short_name if deck is not None else f"deck {deck_id}"

    def _syncing_line(self, only: Collection[int] | None) -> str:
        """The progress line a sync starts with: the deck's name, the number of decks, or the plain start."""
        if only is None:
            return "Starting the sync"
        if len(only) == 1:
            return f"Syncing {self._deck_name(next(iter(only)))}"
        return f"Syncing {len(only)} decks"

    def _start_sync(
        self, user: str, trigger: str = "sync button", only: frozenset[int] | None = None
    ) -> _SyncStart | Json:
        """Starts the sync (of just the `only` decks, if set) unless one runs already; the refusal when a
        write is under way. A sync of `only` decks asked for while one runs, or while a write does, waits for
        it (`_finish_sync`, `_writing`); a full one is left to the sync that runs."""
        # Read before the lock: it is the deck's name for the progress line.
        starting = self._syncing_line(only)
        with self._sync_lock:
            if only is not None and (self._writes or self._sync.running):
                self._resync |= only
                return _SyncStart.QUEUED
            if self._writes:
                return {"error": f"Wait for the {self._writes[0]} to finish, then sync."}
            if self._sync.running:
                return _SyncStart.RUNNING
            priority = self._mark_running(starting)
        self._launch_sync(user, trigger, priority, only)
        return _SyncStart.STARTED

    def _mark_running(self, progress: str) -> FetchPriority:
        """The state of a sync that has just started; call with _sync_lock held."""
        self._sync = _SyncState(running=True, progress=progress, started_at=self._now())
        self._priority = FetchPriority(self._open_deck)
        return self._priority

    def _launch_sync(
        self, user: str, trigger: str, priority: FetchPriority, only: frozenset[int] | None
    ) -> None:
        log.info("sync started for %s (%s)", user, trigger)
        self._background(lambda: self._run_sync(user, priority, only))

    def _elapsed(self, started_at: datetime | None) -> str:
        return "0s" if started_at is None else f"{max((self._now() - started_at).total_seconds(), 0):.0f}s"

    def _run_sync(self, user: str, priority: FetchPriority, only: frozenset[int] | None) -> None:
        services = SyncServices(
            self._client_factory,
            self._token_store,
            self._settings.cache,
            self._now,
            self._pacer_factory,
            archidekt_pacer=self._archidekt_pacer,
        )
        with self._sync_lock:
            started_at = self._sync.started_at
        try:
            outcome = run_sync(
                services,
                self._workspace,
                user,
                self._settings.meta,
                SyncOptions(only=only),
                priority=priority,
                on_deck=self._sync_deck,
                on_progress=self._sync_progress,
                pull=PullWatch(
                    priority, self._deck_locks.hold, self._sync_listed, self._sync_pulled, self._sync_removed
                ),
                on_cards=self._sync_cards,
            )
        except _EXPECTED as error:
            log.warning("sync for %s failed after %s: %s", user, self._elapsed(started_at), error)
            self._finish_sync(user, f"Sync failed: {error}", failed=True)
            return
        except Exception:
            log.exception("sync for %s failed unexpectedly after %s", user, self._elapsed(started_at))
            self._finish_sync(user, "Sync failed; the details are in the log.", failed=True)
            return
        for warning in outcome.warnings:
            log.warning("sync: %s", warning)
        summary = sync_summary(outcome)
        log.info("sync finished for %s in %s: %s", user, self._elapsed(started_at), summary)
        self._finish_sync(user, summary, failed=outcome.failed, warnings=outcome.warnings)

    def _sync_progress(self, message: str) -> None:
        with self._sync_lock:
            self._sync.progress = message
        log.info("sync phase: %s", message)

    def _sync_listed(self, to_write: Collection[int]) -> None:
        with self._sync_lock:
            self._sync.listed = True
            self._sync.pulling = set(to_write)
        log.info("sync: %d decks to pull; changes to the others go through", len(to_write))

    def _sync_pulled(self, deck_id: int) -> None:
        with self._sync_lock:
            self._sync.pulling.discard(deck_id)
        log.info("sync: deck %d pulled; its changes go through", deck_id)

    def _deck_memos(self) -> tuple[dict[int, Any], ...]:
        """Every memo kept per deck id, so a removed deck or a switched account forgets them all."""
        return (
            self._pools,
            self._tables,
            self._rules,
            self._reports,
            self._previews,
            self._manas,
            self._brackets,
        )

    def _sync_removed(self, deck_id: int) -> None:
        """The sync deleted the deck's folder: forget what the app kept for it, the open deck included."""
        for memo in self._deck_memos():
            memo.pop(deck_id, None)
        with self._sync_lock:
            if self._open_deck == deck_id:
                self._open_deck = None
            self._sync.decks.pop(deck_id, None)
        log.info("sync: deck %d removed; it was deleted on Archidekt", deck_id)

    def _sync_cards(self) -> None:
        with self._sync_lock:
            self._sync.cards_ready = True
        log.info("sync: card data in place; card lookups go through")

    def _sync_deck(self, deck_id: int, state: FetchState) -> None:
        with self._sync_lock:
            self._sync.decks[deck_id] = state
        log.info("sync deck %d: %s", deck_id, state.value)

    def _finish_sync(self, user: str, summary: str, *, failed: bool, warnings: Sequence[str] = ()) -> None:
        """Ends the sync, whether it worked or not, and starts one of the decks asked for meanwhile. The end
        and the start are one step under the lock, so a request arriving now is among those decks or finds
        that sync running. A sync handed over from that failed or warned keeps its summary in front of this
        one's, once however many hand-overs followed, so its failure or warning still shows."""
        with self._sync_lock:
            earlier, self._handed_over = self._handed_over, None
            if earlier is not None and (earlier.failed or earlier.warnings):
                first = (earlier.summary or "").split(_THEN)[0]
                summary = f"{first}{_THEN}{summary}"
                failed = failed or earlier.failed
                warnings = list(dict.fromkeys([*earlier.warnings, *warnings]))
            self._sync = _SyncState(summary=summary, failed=failed, warnings=list(warnings))
            self._priority = None
            # The queue waited for this sync, so the sync it hands over to, now or after a write, follows it.
            self._waited_on = self._sync if self._resync else None
            handed = self._hand_over()
        if handed is not None:
            self._launch_resync(user, *handed)
        else:
            # What the sync fetched or rebuilt has made the decks' kept answers old.
            self._warm_decks()

    def _hand_over(self) -> tuple[FetchPriority, frozenset[int]] | None:
        """Mark the sync of the decks asked for during the last one as running, unless none was asked for or a
        write still runs: no sync starts beside a write (`_writing`), which hands over when it ends. Call with
        _sync_lock held."""
        if not self._resync or self._writes or self._sync.running:
            return None
        waiting, self._resync = frozenset(self._resync), set()
        # A queue that formed during a write alone waited for no sync, and follows none.
        self._handed_over, self._waited_on = self._waited_on, None
        return self._mark_running("Starting the sync"), waiting

    def _launch_resync(self, user: str, priority: FetchPriority, waiting: frozenset[int]) -> None:
        # Named after the lock, as in _start_sync; the sync thread starts only after the line is set.
        self._sync_progress(self._syncing_line(waiting))
        self._launch_sync(user, "decks cleared during the last sync", priority, waiting)

    def _sync_json(self) -> Json:
        with self._sync_lock:
            state = self._sync
            return {
                "running": state.running,
                "progress": state.progress,
                "summary": state.summary,
                "failed": state.failed,
                "warnings": list(state.warnings),
                "decks": {str(deck_id): fetch.value for deck_id, fetch in state.decks.items()},
            }

    @_guarded
    def open_deck(self, deck_id: int) -> Json:
        """The user picked a deck: a view, and the deck a running or coming sync fetches first (ADR 0034)."""
        stored = self._stored(deck_id)
        self._views.record_open(stored.deck.id)
        with self._sync_lock:
            self._open_deck = stored.deck.id
            if self._priority:
                self._priority.prefer(stored.deck.id)
        return {}

    @_guarded
    def decks(self) -> Json:
        try:
            with self._db() as db:
                return self._deck_rows(db)
        except CardDataError as error:
            # Before the first sync there is no card data: count every open card.
            log.info("deck list without card data: %s", error)
            return self._deck_rows(None)

    def _deck_rows(self, db: CardDb | None) -> Json:
        """One row per deck, each kept until its deck, its board or the card data change: the poll asks for
        the list whenever any deck's stamp changes, which a running sync does every few seconds."""
        data = "-" if db is None else self._card_data_stamp()
        kept: dict[Path, tuple[str, Json]] = {}
        for _, folder in self._workspace.deck_folders():
            # The stamp comes first: a change while the row is built shows in the next look.
            stamp = f"{files_stamp(folder, (BOARD_FILE, SNAPSHOT_FILE))}|{data}"
            known = self._rows.get(folder)
            if known is None or known[0] != stamp:
                row = self._deck_row(folder, db)
                if row is None:
                    continue
                known = (stamp, row)
            kept[folder] = known
        self._rows = kept
        rows = sorted((dict(row) for _, row in kept.values()), key=lambda row: str(row["short"]).casefold())
        return {"decks": rows}

    def _deck_row(self, folder: Path, db: CardDb | None) -> Json | None:
        deck = self._workspace.load_folder(folder)
        if deck is None:
            return None
        row: Json = {"id": deck.id, "short": deck.short_name, "name": deck.name, "queued": 0, "open": 0}
        try:
            board = read_board(folder)
        except BoardError as error:
            # One deck's damaged board must not hide the others.
            log.warning("deck %s: %s", deck.id, error)
            row["error"] = str(error)
        else:
            row["queued"] = board.pending
            held = held_keys(deck, db) if db else frozenset[str]()
            row["open"] = sum(
                1 for c in board.cards if c.status is Status.OPEN and card_key(c.name) not in held
            )
        return row

    @_guarded
    def stamps(self) -> Json:
        # Polled every few seconds, so it only looks at file times, never reads a deck.
        return {
            "stamps": {str(i): board_stamp(folder) for i, folder in self._workspace.deck_folders()},
            "meta": cache_stamp(self._settings.cache),
            "previews": self._previews_stamp(),
        }

    def _previews_stamp(self) -> str:
        """Changes when the probe rewrites the previews file or the local day turns, a card's release day."""
        return f"{files_stamp(self._settings.cache, (PREVIEWS_FILE,))}|{local_day(self._now())}"

    @_guarded
    def deck(self, deck_id: int) -> Json:
        stored = self._stored(deck_id)
        board = read_board(stored.folder)
        profile = read_profile(stored.folder)
        playing = self._effective(stored.deck)
        with self._db() as db:
            main = db.resolve(stored.deck.main_cards)
            identity = deck_identity(main)
            infos = db.cards(card.oracle_id for card in board.cards)
            texts = db.card_texts(card.oracle_id for card in board.cards)
            rules = with_ideas(self._deck_rules(stored, main, profile, db), infos.values(), db)
            counts = deck_counts(main, rules)
            images = card_images(db, infos.values())
            budget = resolved_budget(playing.bracket, main, profile.max_card_cents)
            sample = self._sample(stored)
            held = held_keys(stored.deck, db)
            today = local_day(self._now())
            cards = [
                {
                    **_card_view(
                        card,
                        infos.get(card.oracle_id),
                        texts.get(card.oracle_id),
                        images.get(card.oracle_id),
                        today=today,
                    ),
                    "held": card_key(card.name) in held,
                    "withinBudget": None
                    if budget.working is None
                    else budget.within(info.cheapest_cents if (info := infos.get(card.oracle_id)) else None),
                    "share": _share_json(sample.ideas.of(card.name)),
                    "targets": [
                        _target_json(t)
                        for t in targets_for(card, infos.get(card.oracle_id), main, rules, counts)
                    ],
                    "typeCategory": _type_category(card, infos.get(card.oracle_id)),
                }
                for card in board.cards
            ]
            previews = len(self._fitting_previews(stored, main, profile, db))
            account = self._workspace.account_labels()
            decklist = decklist_json(
                stored.deck,
                board,
                db,
                colours=dict(account or ()),
                share=lambda name: _share_json(sample.shares.of(name)),
            )
        activity = read_recent_activity(stored.folder, ACTIVITY_SHOWN)
        # The first deck view is the first thing the user waits for; the rest of the decks come after it.
        if not self._viewed:
            self._viewed = True
            self._warm_decks()
        return {
            "id": stored.deck.id,
            "short": stored.deck.short_name,
            "name": stored.deck.name,
            "url": stored.deck.url,
            # What is set on Archidekt, which the header shows; the panels go by the effective bracket.
            "bracket": stored.deck.bracket,
            "effectiveBracket": playing.bracket,
            "commanders": list(stored.deck.commanders),
            "archetype": profile.archetype,
            "grace": _grace_json(profile, sample.shares),
            "ideaGrace": _grace_json(profile, sample.ideas) if profile.grace else None,
            "leanings": [leaning_json(leaning) for leaning in rules.leanings],
            "tags": list(stored.deck.tags or ()),
            "identity": identity,
            "stamp": board_stamp(stored.folder),
            "budget": budget.json(),
            "pending": board.pending,
            "cards": cards,
            # How many upcoming cards fit the deck; the Previews panel asks for them when opened.
            "previews": previews,
            "deckCards": sorted({c.name for c in stored.deck.main_cards if "Commander" not in c.categories}),
            "labels": [{"name": n, "colour": c} for n, c in label_options(stored.deck, account)],
            **decklist,
            "activity": [activity_json(entry) for entry in reversed(activity)],
        }

    def close(self) -> None:
        """Stop the warm-up and wait briefly for it to let go; the app calls this as its window closes."""
        self._stop_warming.set()
        self._buy.close()
        self._warmed.wait(WARM_CLOSE_SECONDS)

    def stop_buying(self) -> None:
        """The app's window is closing: ask a running Cardmarket scan to cancel. The app destroys the
        Cardmarket windows itself right after, so the scan ends at its next call on one."""
        self._buy.close()

    def _warm_decks(self) -> None:
        """Ask for the decks' kept cut rules and previews to be worked out in the background, as a deck view
        does, so the first view of each is quick. A request made while one runs asks for a pass after it."""
        if self._warm_up is None or self._stop_warming.is_set():
            return
        with self._warm_lock:
            if self._warming:
                self._warm_again = True
                return
            self._warming = True
            self._warmed.clear()
        self._warm_up(self._warm_passes)

    def _warm_passes(self) -> None:
        over = False
        try:
            while not over:
                with self._warm_lock:
                    self._warm_again = False
                self._warm_pass()
                with self._warm_lock:
                    over = not self._warm_again or self._stop_warming.is_set()
                    if over:
                        self._warming = False
                        self._warmed.set()
        except Exception:
            log.exception("warming the decks' answers failed unexpectedly")
        finally:
            if not over:
                with self._warm_lock:
                    self._warming = False
                    self._warmed.set()

    def _warm_pass(self) -> None:
        """Each deck in the list's order, skipping a deck while a bridge call runs, never holding one up."""
        workspace = self._workspace
        decks: list[StoredDeck] = []
        for deck_id, _ in workspace.deck_folders():
            try:
                decks.append(self._stored(deck_id))
            except BoardError as error:
                log.info("warm-up skips deck %d: %s", deck_id, error)
        decks.sort(key=lambda stored: stored.deck.short_name.casefold())
        for stored in decks:
            # An account switch while warming leaves the other account's decks alone.
            if workspace is not self._workspace or not self._traffic.wait_idle(self._stop_warming):
                return
            if self._cards_may_change():
                log.info("warm-up stands aside until the sync has its card data in place")
                return
            try:
                self._warm_deck(stored)
            except CardDataError as error:
                log.info("warm-up waits for the card data: %s", error)
                return
            except _EXPECTED as error:
                log.info("warm-up skips deck %d: %s", stored.deck.id, error)

    def _warm_deck(self, stored: StoredDeck) -> None:
        """The same calls a deck view makes, so a view finds their answers kept."""
        profile = read_profile(stored.folder)
        with self._db() as db:
            main = db.resolve(stored.deck.main_cards)
            self._deck_rules(stored, main, profile, db)
            self._sample(stored)
            if self._traffic.wait_idle(self._stop_warming) and not self._cards_may_change():
                self._fitting_previews(stored, main, profile, db)

    def _cards_may_change(self) -> bool:
        """True while a sync may still swap the card data, which an open reader of it makes fail on Windows;
        the warm-up queues again when the sync ends."""
        with self._sync_lock:
            return self._sync.running and not self._sync.cards_ready

    @_guarded
    def set_label(self, deck_id: int, name: str, label: str) -> Json:
        """Give one deck card one of the deck's labels ("" for none) on Archidekt at once (ADR 0010)."""
        with self._writing("label change", "change the label", deck_id, needs_cards=False) as busy:
            if busy:
                return busy
            stored = self._stored(deck_id)
            user = self._user()
            notes = BoardNotes(stored.folder, now=self._now)
            with self._client_factory() as http:
                editor = self._editor(http, user)
                marked = set_label(
                    editor, self._workspace, stored, notes, name=name, label=label, actor=Actor.YOU
                )
        return {"card": marked.card, "before": marked.before, "after": marked.after}

    @_guarded
    def settings(self, deck_id: int) -> Json:
        """The profile's commanders, tag search, grace cards, ignored themes and the deck's themes."""
        stored = self._stored(deck_id)
        profile = read_profile(stored.folder)
        with self._db() as db:
            derived = merge_themes(stored.deck, Profile(), db).derived
            main = db.resolve(stored.deck.main_cards)
            leanings = self._deck_rules(stored, main, profile, db).leanings
        return {
            "adjacent": [list(group) for group in profile.adjacent],
            "ignore": list(profile.ignore_themes),
            "tagSearch": profile.tag_search,
            "grace": [{"name": name, "factor": factor} for name, factor in profile.grace.items()],
            "maxGrace": MAX_GRACE,
            "isolate": profile.isolate,
            "themes": [{"name": t.name, "kind": t.source.value} for t in derived.themes],
            "leanings": [leaning.tag for leaning in leanings],
            "maxAdjacent": MAX_ADJACENT,
        }

    @_guarded
    def find_commanders(
        self,
        text: str,
        partner: bool = False,  # noqa: FBT001, FBT002 — the page's bridge passes positionals
    ) -> Json:
        """Commanders whose name holds text, for the adjacent commanders' autocomplete; for the second name of
        a pair (partner), any commander-legal card, since a Background or another partner type sits there."""
        with self._db() as db:
            search = db.search_legal if partner else db.search_commanders
            found = search(text, limit=MAX_SUGGESTIONS)
        return {"names": [info.name for info in found]}

    @_guarded
    def find_tags(self, text: str) -> Json:
        """Tagger tags whose slug holds text, most cards first, for the ignored themes' autocomplete."""
        if len(text.strip()) < MIN_TAG_SEARCH:
            return {"tags": []}
        with self._db() as db:
            found = db.suggest_tags(text, limit=MAX_SUGGESTIONS)
        return {"tags": [{"name": tag.slug, "cards": tag.cards} for tag in found]}

    @_guarded
    def save_settings(  # noqa: PLR0917 — the page's bridge passes positionals
        self,
        deck_id: int,
        adjacent: list[list[str]],
        ignore: list[str],
        tag_search: bool,  # noqa: FBT001 — the page's bridge passes positionals
        grace: object,
        isolate: object = None,
    ) -> Json:
        """Write the adjacent commanders, tag search, ignored themes, grace cards ([{name, factor}]) and the
        isolate setting (the grace cards a list must hold; None for off) into profile.toml, comments kept. A
        new grace card is written under the name the card data gives it."""
        with self._writing("settings save", "save the settings", deck_id) as busy:
            if busy:
                return busy
            stored = self._stored(deck_id)
            typed = _grace_from_page(grace)
            isolate_cards = _isolate_from_page(isolate)
            held = {card_key(name) for name in read_profile(stored.folder).grace}
            cards: dict[str, float] = {}
            named: list[list[str]] = []
            with self._db() as db:
                for group in adjacent:
                    names: list[str] = []
                    for position, name in enumerate(group):
                        real = _real_commander_slot(db, name, partner=position > 0)
                        if real is None:
                            kind = "a legal card" if position > 0 else "a commander"
                            return {"error": f"{name!r} is not {kind} the card data knows"}
                        names.append(real)
                    named.append(names)
                for name, factor in typed.items():
                    real = name
                    # A profile card may be newer than the card data: only new ones are looked up.
                    if card_key(name) not in held:
                        info = db.card_named(name)
                        if info is None:
                            return {"error": f"No card named {name!r} (check the spelling)"}
                        real = info.name
                    if real in cards:
                        raise ProfileError(f"{real} is listed twice in the grace cards")
                    cards[real] = factor
                save_settings(
                    stored.folder,
                    stored.deck,
                    adjacent=named,
                    ignore=ignore,
                    tag_search=tag_search,
                    grace=cards,
                    isolate=isolate_cards,
                )
                self._refresh_considering(deck_id, db, fallback_bracket=self._floor(stored.deck))
        return self.settings(deck_id)

    @_guarded
    def mana(self, deck_id: int) -> Json:
        """The deck's mana base against Karsten's numbers, what other lists of its commander run and, below
        bracket 5, how it should change (ADR 0024)."""
        view, plan = self._mana(deck_id)
        if plan is None:
            view["plan"] = None
            return view
        board = read_board(self._stored(deck_id).folder)
        shown = plan_json(plan)
        for swap in cast("list[Json]", shown["swaps"]):
            held = board.find(str(swap["add"]))
            swap["board"] = held.status.value if held is not None else None
        view["plan"] = shown
        return view

    @_guarded
    def previews(self, deck_id: int) -> Json:
        """The upcoming cards that fit the deck and are not on its board, best first. They can be moved to
        Considering (`move_preview`), and from there queued like any card (ADR 0055)."""
        stored = self._stored(deck_id)
        profile = read_profile(stored.folder)
        with self._db() as db:
            main = db.resolve(stored.deck.main_cards)
            fits = self._fitting_previews(stored, main, profile, db)
        return {
            "cards": [
                {
                    "name": fit.card.name,
                    "manaCost": fit.card.mana_cost,
                    "typeLine": fit.card.type_line,
                    "text": fit.card.oracle_text,
                    "image": image_url(fit.card.scryfall_id),
                    "set": fit.card.set_name,
                    "out": fit.card.released_at.isoformat(),
                    "fits": _fits(stored.deck, fit),
                    # The commander a card works against, for its warning; none for most.
                    "against": [stored.deck.short_name] if fit.against_commander else [],
                }
                for fit in fits
            ]
        }

    @_guarded
    def move_preview(self, deck_id: int, name: str) -> Json:
        """Put a card of the previews panel on the board under Considering, with the printing a save adds.
        Only a card the panel offers the deck can be moved."""
        with self._writing("proposal", "move the card", deck_id) as busy:
            if busy:
                return busy
            stored = self._stored(deck_id)
            profile = read_profile(stored.folder)
            wanted = name_keys(name.strip())
            with self._db_or_download(deck_id, "move the card") as db:
                main = db.resolve(stored.deck.main_cards)
                offered = self._fitting_previews(stored, main, profile, db)
                fit = next((f for f in offered if name_keys(f.card.name) & wanted), None)
                if fit is None:
                    raise BoardError(f"{name.strip()!r} is not among the previews that fit this deck")
                fits = " ".join(f"#{tag}" for tag in _fits(stored.deck, fit))
                service = BoardService(stored.folder, stored.deck, db, now=self._now)
                card = service.propose_preview(fit.card, Actor.YOU, reason=f"Upcoming: fits {fits}")
            log.info("board: moved the preview %s to deck %d", card.name, deck_id)
        return {"card": card_json(card)}

    def _fitting_previews(
        self, stored: StoredDeck, main: Sequence[ResolvedCard], profile: Profile, db: CardDb
    ) -> list[PreviewFit]:
        """The previews that fit the deck and are not on its board, kept until its snapshot, profile, the
        names on its board (a card's state or the activity log leaves them alone), the probe's cache, the
        card data, the targets or the local day change."""
        today = local_day(self._now())
        targets = {**DEFAULT_TARGETS, **self._settings.targets, **profile.targets}
        on_board = sorted({card.name for card in read_board(stored.folder).cards})
        stamp = (
            f"{files_stamp(stored.folder, ('deck.json', 'profile.toml'))}|{on_board}"
            f"|{self._previews_stamp()}|{self._card_data_stamp()}"
            f"|{sorted((role.value, n) for role, n in self._settings.targets.items())}"
        )
        known = self._previews.get(stored.deck.id)
        if known is not None and known[0] == stamp:
            return known[1]
        cache = read_previews(self._settings.cache)
        # Between preview seasons the cache is empty, and a deck view costs nothing more.
        fits = (
            fitting_previews(
                stored.deck,
                main,
                profile,
                db,
                cache.cards,
                today=today,
                targets=targets,
                tags=cache.tags,
                roles=cache.roles,
                on_board=on_board,
            )
            if cache.cards
            else []
        )
        self._previews[stored.deck.id] = (stamp, fits)
        return fits

    @_guarded
    def mana_to_board(self, deck_id: int) -> Json:
        """Put the suggested swaps on the board under Considering, each with its cut; the user decides."""
        with self._writing("swaps", "add the swaps", deck_id) as busy:
            if busy:
                return busy
            _, plan = self._mana(deck_id)
            if plan is None:
                return {"error": "bracket 5 decks follow the tournament lists, not Karsten's numbers"}
            board = read_board(self._stored(deck_id).folder)
            added: list[Json] = []
            with self._service(deck_id) as service:
                for swap in plan.swaps:
                    # Like compiled ideas, a card on the board in any state, turned down too, is left alone.
                    if board.find(swap.add) is not None:
                        continue
                    card = service.propose(
                        swap.add,
                        Actor.CMDR,
                        reason=swap.reason,
                        replace_options=(ReplaceOption(swap.cut, swap.reason),),
                        copies=swap.copies,
                    )
                    added.append(card_json(card))
        return {"added": added, "skipped": len(plan.swaps) - len(added)}

    def _mana(self, deck_id: int) -> tuple[Json, ManaPlan | None]:
        """The mana view and its plan, kept until the deck, its profile, the lands its board turned down, the
        cached meta answers, the card data or the day change; the caller adds to its own copy of the view."""
        stored = self._stored(deck_id)
        # Only a deck below bracket 5 gets land suggestions, which skip the lands its board turned down.
        cedh = stored.deck.bracket == CEDH_BRACKET
        turned_down = [] if cedh else sorted(read_board(stored.folder).rejected_names)
        playing = self._effective(stored.deck)
        stamp = (
            f"{files_stamp(stored.folder, ('deck.json', 'profile.toml'))}"
            f"|{self._meta_stamp(playing)}|{self._card_data_stamp()}|{self._now().date()}"
            f"|{playing.bracket}|{turned_down}"
        )
        known = self._manas.get(deck_id)
        if known is None or known[0] != stamp:
            view, plan = self._worked_out_mana(stored)
            known = (stamp, view, plan)
            self._manas[deck_id] = known
        return dict(known[1]), known[2]

    def _worked_out_mana(self, stored: StoredDeck) -> tuple[Json, ManaPlan | None]:
        deck = stored.deck
        pool = self._pool(deck)
        label, lists = comparison_lists(deck, pool)
        cedh = deck.bracket == CEDH_BRACKET
        with self._db() as db:
            # The guard the swaps are judged by, so the tab shows the floor and fetch figures they work to.
            rules = self._deck_rules(stored, db.resolve(deck.main_cards), read_profile(stored.folder), db)
            names = {card.name for card in deck.main_cards} | {name for listed in lists for name in listed}
            cards = db.card_mana(names | set(BASIC_NAMES.values()))
            ids = [info.oracle_id for card in deck.main_cards if (info := cards.get(card.name.casefold()))]
            lineage = db.tag_lineage(ids)
            options, budget = ([], None) if cedh else land_options(db, deck, stored.folder)
        alternative = [
            info.name
            for info in cards.values()
            if lineage.get(info.oracle_id, frozenset()) & ALTERNATIVE_COST_TAGS
        ]
        report = analyse_mana(
            deck, cards, alternative_cost=alternative, comparison=(label, lists) if lists else None
        )
        view = mana_json(report)
        if rules.mana is not None:
            view.update(guard_json(rules.mana))
        view["compareWith"] = label
        if cedh:
            return view, None
        plan = suggest_mana(
            deck, cards, report, alternative_cost=alternative, options=options, budget_cents=budget
        )
        return view, plan

    @_guarded
    def bracket(self, deck_id: int) -> Json:
        """Spellbook's estimate beside the set bracket and the ceiling, and what lifts it (ADR 0021).

        An answer under a week old comes from the cache; otherwise Spellbook is asked, which takes seconds.
        The page asks again after every board change and save, so an answer made from the cache is kept
        until its stamp changes or its estimate turns a week old; one that went to Spellbook is not.
        """
        stored = self._stored(deck_id)
        cache = estimate_cache(self._settings.cache / SPELLBOOK_CACHE_FOLDER)
        stamp = self._bracket_stamp(stored, cache)
        known = self._brackets.get(stored.deck.id)
        if known is not None and known[0] == stamp and timedelta(0) <= self._now() - known[1] < FRESH_FOR:
            return known[2]
        ceiling = read_profile(stored.folder).bracket_ceiling
        with LazyClient(self._client_factory) as http:
            result = estimate_deck(
                stored.deck, SpellbookClient(Fetcher(http)), cache, now=self._now, refresh=False
            )
        answer = self._bracket_answer(stored.deck, ceiling, result)
        if result.source is AnswerSource.CACHED and result.fetched_at is not None:
            self._brackets[stored.deck.id] = (stamp, result.fetched_at, answer)
        return answer

    def _bracket_stamp(self, stored: StoredDeck, cache: DeckCache[BracketEstimate]) -> str:
        """Changes whenever what the bracket panel is made of does: the deck's snapshot (its bracket and the
        cards the estimate is asked for), its profile (the ceiling), the deck's cached estimate or the day.
        Not the card data or the board, which the panel does not read."""
        estimates = cache.file(stored.deck.id)
        return (
            f"{files_stamp(stored.folder, (SNAPSHOT_FILE, PROFILE_FILE))}"
            f"|{files_stamp(estimates.parent, (estimates.name,))}|{self._now().date()}"
        )

    @staticmethod
    def _bracket_answer(deck: Deck, ceiling: int | None, result: EstimateResult) -> Json:
        estimate = result.data
        return {
            "estimate": (
                {"tag": estimate.tag.label, "brackets": estimate_brackets(estimate)} if estimate else None
            ),
            "fetchedAt": result.fetched_at.isoformat() if result.fetched_at else None,
            # Not "error": the page takes that key for a failed call, and the ceiling is still checked.
            "unavailable": result.error,
            # What the panels act on, so the page can tell its deck view is out of date.
            "effectiveBracket": effective_bracket(deck, estimate),
            **check_json(check_bracket(deck.bracket, ceiling, estimate)),
        }

    @_guarded
    def export(self, deck_id: int) -> Json:
        """The saved deck as TopDeck.gg decklist text, for the clipboard."""
        deck = self._stored(deck_id).deck
        return {"text": topdeck_text(deck), "cards": sum(card.quantity for card in deck.main_cards)}

    @_guarded
    def cardmarket_wants(self) -> Json:
        """Every deck's Don't Have cards as Cardmarket wants-list text, for the clipboard."""
        wants = cardmarket_wants_text(stored.deck for stored in self._workspace.load_all())
        return {"text": wants.text, "cards": wants.cards, "skipped": list(wants.skipped)}

    @_guarded
    def buy(self) -> Json:
        """The Buy screen: the cards to buy by deck, the filters and where the scan stands (ADR 0067)."""
        return self._buy.view()

    @_guarded
    def buy_include(self, deck_id: object, included: object) -> Json:
        """Take a deck's cards into the purchase, or leave them out; remembered for the account."""
        return self._buy.include(check_whole_number(deck_id), check_flag(included))

    @_guarded
    def buy_include_card(self, deck_id: object, card: object, included: object) -> Json:
        """Take one of a deck's cards into the purchase, or leave it out; remembered for the account."""
        return self._buy.include_card(check_whole_number(deck_id), card, check_flag(included))

    @_guarded
    def buy_filters(  # noqa: PLR0917 — the page's bridge passes positionals
        self,
        language: str,
        condition: str,
        foil: str,
        countries: list[int],
        delivery: str,
        max_price: str = "",
    ) -> Json:
        """The offer filters; the price cap is the euros as typed, blank for any price."""
        return self._buy.set_filters(language, condition, foil, countries, delivery, max_price=max_price)

    @_guarded
    def buy_countries(self) -> Json:
        """Cardmarket's countries with their ids, for the seller-location filter."""
        return self._buy.countries()

    @_guarded
    def buy_base_sellers(self, count: int) -> Json:
        return self._buy.set_base_sellers(count)

    @_guarded
    def buy_scan(self) -> Json:
        """Start the scan of Cardmarket in the background; buy_status follows it."""
        return self._buy.start()

    @_guarded
    def buy_cancel(self) -> Json:
        return self._buy.cancel()

    @_guarded
    def buy_status(self) -> Json:
        return self._buy.status()

    @_guarded
    def buy_pane(self, left: float, top: float, width: float, height: float, scale: float) -> Json:
        """Where the pane is that the Cardmarket window covers while the owner signs in: CSS pixels and the
        device pixel ratio; a zero width or height when no pane is shown."""
        return self._buy.set_pane(left, top, width, height, scale)

    @_guarded
    def buy_package(self, sellers: object) -> Json:
        return self._buy.package(check_whole_number(sellers))

    @_guarded
    def buy_add_to_cart(self, sellers: object, confirmed: object) -> Json:
        """Put the package of this many sellers in the owner's Cardmarket cart; buy_status follows it. The
        package must be the one `confirmed` describes (the `check` the page was given with it)."""
        return self._buy.add_to_cart(check_whole_number(sellers), confirmed)

    @_guarded
    def search(self, deck_id: int, text: str) -> Json:
        stored = self._stored(deck_id)
        held = {c.name.casefold() for c in stored.deck.main_cards}
        with self._db() as db:
            identity = deck_identity(db.resolve(stored.deck.main_cards))
            found = db.search_names(text, identity if identity is not None else "WUBRG")
        return {
            "cards": [
                {"name": info.name, "manaCost": info.mana_cost, "typeLine": info.type_line}
                for info in found
                if info.name.casefold() not in held
            ]
        }

    @_guarded
    def propose(self, deck_id: int, name: str) -> Json:
        with self._writing("proposal", "propose the card", deck_id) as busy:
            if busy:
                return busy
            with self._service(deck_id) as service:
                card = service.propose(name, Actor.YOU)
            log.info("board: proposed %s on deck %d", card.name, deck_id)
        return {"card": card_json(card)}

    @_guarded
    def decide(  # noqa: PLR0917 — the page passes its arguments by position
        self,
        deck_id: int,
        card_id: str,
        decision: str,
        choice: str | None = None,
        note: str = "",
        category: str | None = None,
    ) -> Json:
        status = _DECISIONS.get(decision)
        if status is None:
            return {"error": f"unknown decision {decision!r}"}
        with self._writing("decision", "decide", deck_id, needs_cards=False) as busy:
            if busy:
                return busy
            stored = self._stored(deck_id)
            board_card = read_board(stored.folder).find(card_id)
            found = (
                self._sample(stored).ideas.of(board_card.name)
                if status is Status.REJECTED and board_card
                else None
            )
            share = found.share if found is not None else None
            with self._service(deck_id, "decide") as service:
                card = service.decide(
                    card_id,
                    status,
                    Actor.YOU,
                    choice=choice or None,
                    note=note,
                    share=share,
                    relabel=self._relabel(stored, board_card) if status is Status.OPEN else None,
                    category=category or None,
                )
            log.info("board: decision %s for %s on deck %d", decision, card.name, deck_id)
        return {"card": card_json(card)}

    @_guarded
    def count(self, deck_id: int, name: str, step: int, category: str | None = None) -> Json:
        """Queue one copy more (step 1) or fewer (step -1) of a deck card: the decklist's + and -. With a
        category outside the deck, - takes the card off it and + puts it back (ADR 0052)."""
        if step not in {1, -1}:
            return {"error": f"a count moves by one copy, not {step!r}"}
        with self._writing("count change", "change the count", deck_id) as busy:
            if busy:
                return busy
            with self._service(deck_id) as service:
                change = service.step_count(name, step, Actor.YOU, category=category or None)
            log.info("board: count %+d for %s (%s) on deck %d", step, name, category or "deck", deck_id)
        return {"change": count_json(change) if change else None}

    @_guarded
    def remove(self, deck_id: int, card_id: str) -> Json:
        with self._writing("removal", "remove the card", deck_id, needs_cards=False) as busy:
            if busy:
                return busy
            held = read_board(self._stored(deck_id).folder).find(card_id)
            with self._service(deck_id, "remove the card") as service:
                service.remove(card_id, Actor.YOU)
            log.info("board: removed %s from deck %d", held.name if held else card_id, deck_id)
        return {"ok": True}

    @_guarded
    def clear_rejected(self, deck_id: int) -> Json:
        """Take every turned-down card off the board, then compile the deck's ideas again with a sync of that
        deck alone, which may offer a cleared card as an idea. `sync` says whether that sync is `started`,
        is `queued` to start when the sync or the other deck's write that runs ends (a running sync, whatever
        it covers, may have merged the deck's board before the clear), or could not start (`none`, also when
        nothing was cleared)."""
        with self._writing("clearing", "clear the list", deck_id, needs_cards=False) as busy:
            if busy:
                return busy
            with self._service(deck_id, "clear the list") as service:
                cleared = service.clear_rejected(Actor.YOU)
            log.info("board: cleared %d turned-down cards from deck %d", len(cleared), deck_id)
        start = _SyncStart.NONE
        if cleared and self._settings.user:
            started = self._start_sync(
                self._settings.user, f"clear of deck {deck_id}", only=frozenset({deck_id})
            )
            if isinstance(started, _SyncStart):
                start = started
        return {"cleared": len(cleared), "sync": start.value}

    @_guarded
    def preview(self, deck_id: int) -> Json:
        stored = self._stored(deck_id)
        user = self._user()
        # Taken before the board is read, so a change made during the preview shows up at the save.
        stamp = board_digest(stored.folder)
        with self._db() as db, self._client_factory() as http:
            fetcher = Fetcher(http)
            auth = ArchidektAuth(fetcher, self._token_store)
            # A preview reads the deck; a public one needs no login, a private one does.
            token = auth.access_token(user) if auth.has_login(user) else None
            preview = preview_board(
                ArchidektEditor(fetcher, token, pacer=self._archidekt_pacer),
                stored,
                db,
                user=user,
                now=self._now,
                estimated=self._floor(stored.deck),
            )
            ceiling = read_profile(stored.folder).bracket_ceiling
            bracket = spellbook_preview(
                preview.resolution, fetcher, self._settings.cache, ceiling=ceiling, now=self._now
            )
        view = _resolution_json(preview.resolution)
        view["done"] = list(preview.done)
        view["nothingToSend"] = preview.nothing_to_send
        view["bracket"] = preview_json(bracket)
        view["stamp"] = stamp
        return view

    @_guarded
    def commit(self, deck_id: int, stamp: str) -> Json:
        """Save the queued cards, if the board is still as the preview with this stamp saw it."""
        with self._writing("save", "save", deck_id) as busy:
            if busy:
                return busy
            stored = self._stored(deck_id)
            user = self._user()
            if board_digest(stored.folder) != stamp:
                log.info("refused the save of deck %d: the board changed after the preview", deck_id)
                return {"error": "The board changed after the preview; open Review again before saving."}
            with self._service_and_db(stored) as (service, db), self._client_factory() as http:
                editor = self._editor(http, user)
                estimated = self._floor(stored.deck)
                saved = save_board(
                    editor,
                    self._workspace,
                    stored,
                    db,
                    service,
                    user=user,
                    actor=Actor.YOU,
                    now=self._now,
                    estimated=estimated,
                )
                if saved.result is not None or saved.applied:
                    self._refresh_considering(deck_id, db, fallback_bracket=estimated)
        result = saved.result
        _log_save(deck_id, saved)
        view = _resolution_json(saved.resolution)
        view["saved"] = result is not None
        view["snapshot"] = result.snapshot if result else None
        view["mismatches"] = list(result.mismatches) if result else []
        view["warnings"] = list(result.warnings) if result else []
        view["applied"] = list(saved.applied)
        return view

    def _refresh_considering(self, deck_id: int, db: CardDb, *, fallback_bracket: int | None = None) -> None:
        """Update Considering from cached meta and peer pools after a deck or profile settings save."""
        try:
            updated = self._stored(deck_id)
            effective = self._effective(updated.deck)
            if effective.bracket is None and fallback_bracket is not None:
                effective = replace(effective, bracket=fallback_bracket)
            current = StoredDeck(updated.folder, effective)
            if not current.deck.commanders:
                board_service = BoardService(current.folder, current.deck, db, now=self._now)
                board_service.close_held()
                board_service.clear_met_counts()
                return
            data = self._sample(current).data
            if data is None:
                return
            with LazyClient(self._client_factory) as http:
                pools = gather_idea_pools(
                    current,
                    db,
                    self._meta_sources(http),
                    self._settings.cache,
                    now=self._now,
                    refresh=False,
                    offline=True,
                    warn=lambda _: None,
                    prune=False,
                )
            merge_deck_ideas(
                current,
                data,
                pools,
                db,
                now=self._now,
                saved_combos=partial(
                    fresh_saved_combos,
                    current.deck,
                    combos_cache(self._settings.cache / COMBOS_CACHE_FOLDER),
                    now=self._now,
                ),
            )
        except (BoardError, ProfileError) as error:
            log.warning("deck %d: ideas not refreshed after save: %s", deck_id, error)

    @_guarded
    def meta(self, deck_id: int) -> Json:
        """The deck's meta report from cached answers only; a sync refreshes them."""
        stored = self._stored(deck_id)
        deck = self._effective(stored.deck)
        # The page asks again after every board change and save: the answer is kept until what it is made
        # of changes, which is the deck, its profile, the cached meta answers, the card data or the day.
        stamp = (
            f"{files_stamp(stored.folder, (SNAPSHOT_FILE, PROFILE_FILE))}|{self._meta_stamp(deck)}"
            f"|{self._card_data_stamp()}|{self._now().date()}|{deck.bracket}"
        )
        known = self._reports.get(stored.deck.id)
        if known is not None and known[0] == stamp:
            return known[1]
        data = self._pool_of(deck)
        with self._db() as db:
            report = analyse(deck, data, read_profile(stored.folder), db, now=self._now)
        why = _unavailable_reason(data)
        if data.lists.data is None and data.field.data is None and data.peers.data is None:
            answer: Json = {"report": None, **why}
        else:
            answer = {
                **why,
                # Whether the most-played commanders and their combos are read: bracket 5 only (ADR 0027).
                "cedh": deck.bracket == CEDH_BRACKET,
                "report": report_json(report),
                "keys": key_card_rows(report.key_cards),
                "stoppers": stopper_rows(report.own_combos, report.threats),
                "untouched": untouched(report.key_cards, report.own_combos, report.threats),
                "comboGroups": combo_groups(report.combos),
                "racing": report.style.races,
            }
        self._reports[stored.deck.id] = (stamp, answer)
        return answer

    def _relabel(self, stored: StoredDeck, card: BoardCard | None) -> Relabel | None:
        """What the cached lists make of a card the user reconsiders; None when it is not one to label."""
        if card is None or card.status is not Status.REJECTED or not card.relabellable:
            return None
        with self._db() as db:
            sample = self._sample(stored)
            labels = idea_labels(stored.deck, sample.data, db, sample.ideas, [card])
        return labels.get(card.id)

    def _sample(self, stored: StoredDeck) -> _Sample:
        """Each card's weighted share of the lists other players run with the deck's commander, from cached
        answers and weighted by the deck's grace cards; empty without any lists. Kept until the cached
        answers or the deck's profile change."""
        deck = stored.deck
        playing = self._effective(deck)
        stamp = (
            f"{files_stamp(stored.folder, ('profile.toml',))}"
            f"|{self._meta_stamp(playing)}|{self._now().date()}|{playing.bracket}|{playing.commanders}"
        )
        known = self._tables.get(deck.id)
        if known is not None and known.stamp == stamp and known.supplemental.current():
            return known
        profile = read_profile(stored.folder)
        data = self._pool_of(playing) if playing.commanders else None
        with logging_reads() as reads:
            if profile.grace and data is not None:
                with LazyClient(self._client_factory) as http:
                    data = gather_grace(
                        playing,
                        data,
                        GraceSearch.for_profile(profile),
                        self._meta_sources(http),
                        self._settings.cache,
                        now=self._now,
                        refresh=False,
                        offline=True,
                    )
        grace = profile.grace_by_key()
        table = weighted_shares(data, now=self._now, grace=grace, isolate=profile.isolate)
        ideas = idea_shares(data, now=self._now, grace=grace, isolate=profile.isolate) if grace else table
        sample = _Sample(stamp, reads.taken(), data, table, ideas)
        self._tables[deck.id] = sample
        return sample

    def _deck_rules(
        self, stored: StoredDeck, main: Sequence[ResolvedCard], profile: Profile, db: CardDb
    ) -> CutRules:
        """The deck's cut rules, kept until its snapshot, its profile, the cached meta answers or the card
        data change; the mana guard in them remembers its answers for as long."""
        estimates = self._settings.cache / SPELLBOOK_CACHE_FOLDER
        sample = self._sample(stored)
        stamp = (
            f"{files_stamp(stored.folder, (SNAPSHOT_FILE,))}"
            f"|{sample.stamp}|{sample.supplemental.key}|{self._card_data_stamp()}"
            f"|{files_stamp(estimates, (f'{stored.deck.id}.json',))}"
        )
        known = self._rules.get(stored.deck.id)
        if known is not None and known[0] == stamp:
            return known[1]
        estimate = cached_estimate(stored.deck, estimate_cache(estimates), now=self._now)
        rules = deck_cut_rules(
            stored.deck,
            main,
            profile,
            db,
            self._pool(stored.deck),
            now=self._now,
            estimate=estimate,
            shares=sample.shares,
        )
        self._rules[stored.deck.id] = (stamp, rules)
        return rules

    def _effective(self, deck: Deck) -> Deck:
        """The deck as the panels act on it (ADR 0051): with no bracket set, its cached estimate's lowest.
        The cache alone, so a view never waits for Spellbook; the sync asks for the estimate."""
        cache = estimate_cache(self._settings.cache / SPELLBOOK_CACHE_FOLDER)
        return cached_effective_deck(deck, cache, now=self._now)

    def _floor(self, deck: Deck) -> int | None:
        """The lowest bracket of the deck's cached estimate, for Review's raises when no bracket is set."""
        cache = estimate_cache(self._settings.cache / SPELLBOOK_CACHE_FOLDER)
        return cached_floor(deck, cache, now=self._now)

    def _card_data_stamp(self) -> str:
        """Changes whenever a sync replaces the card database."""
        card_db = self._settings.card_db
        return files_stamp(card_db.parent, (card_db.name,))

    def _pool(self, deck: Deck) -> MetaData | None:
        """What other players do with the deck's commander, from cache only; None for a deck without one."""
        if not deck.commanders:
            return None
        return self._pool_of(self._effective(deck))

    def _pool_of(self, playing: Deck) -> MetaData:
        """`_pool` for the deck as the panels act on it (`_effective`); the meta panel reads it too. Kept
        until the cached answers or the day change, since the lists read are those of the last window days."""
        return self._pool_entry(playing)[2]

    def _pool_entry(self, playing: Deck) -> tuple[str, FilesRead, MetaData]:
        """The pool with the day, bracket, commanders and meta settings it was read for, and the cache files
        it read: a save of any other file leaves it valid. A read that logged no file is never kept."""
        # The commanders and meta settings choose which cache files the gather asks for: after a commander
        # change, the old commander's files stay current while the new one's are never read.
        stamp = f"{playing.bracket}|{playing.commanders}|{self._settings.meta!r}|{self._now().date()}"
        known = self._pools.get(playing.id)
        if known is not None and known[0] == stamp and known[1].states and known[1].current():
            return known
        with logging_reads() as reads:
            data = self._gather(playing)
        entry = (stamp, reads.taken(), data)
        self._pools[playing.id] = entry
        return entry

    def _meta_stamp(self, playing: Deck) -> str:
        """Changes when a cached answer the deck's pool read does, not for another deck's: the state of
        those files, or of the whole meta folder when the read logged none."""
        if not playing.commanders:
            return "-"
        reads = self._pool_entry(playing)[1]
        return reads.key if reads.states else cache_stamp(self._settings.cache)

    def _gather(self, deck: Deck) -> MetaData:
        """Cached meta answers only: fetching belongs to the sync. The deck is the effective one."""
        with LazyClient(self._client_factory) as http:
            return gather_for(
                deck,
                self._meta_sources(http),
                self._settings.cache,
                now=self._now,
                refresh=False,
                offline=True,
            )

    def _meta_sources(self, http: "httpx.Client | LazyClient") -> MetaSources:
        return meta_sources(
            http,
            self._pacer_factory,
            self._settings.user or "",
            self._settings.meta,
            self._settings.cache,
            archidekt_pacer=self._archidekt_pacer,
        )

    def _stored(self, deck_id: int) -> StoredDeck:
        folder = self._workspace.folder_for(int(deck_id))
        if folder is None:
            raise BoardError(f"deck {deck_id} is not in {self._settings.workspace}; press Sync")
        deck = self._workspace.load_folder(folder)
        if deck is None:  # a damaged or missing deck.json, which the next sync fetches again
            raise BoardError(f"deck {deck_id}'s saved copy is unreadable; press Sync")
        return StoredDeck(folder, deck)

    def _user(self) -> str:
        if not self._settings.user:
            raise ConfigError("Sign in to Archidekt first.")
        return self._settings.user

    def _editor(self, http: "httpx.Client", user: str) -> ArchidektEditor:
        """An Archidekt editor signed in as the user; the sign-in must be on file."""
        fetcher = Fetcher(http)
        return ArchidektEditor(
            fetcher, ArchidektAuth(fetcher, self._token_store).access_token(user), pacer=self._archidekt_pacer
        )

    @contextmanager
    def _db(self) -> Generator[CardDb]:
        with CardDb(self._settings.card_db) as db:
            yield db

    @contextmanager
    def _service(self, deck_id: int, then: str = "try again") -> Generator[BoardService]:
        """The deck's board service over the card data; `then` is what the user does once a card data
        download that is still running has put the missing data in place."""
        stored = self._stored(deck_id)
        with self._db_or_download(deck_id, then) as db:
            yield BoardService(stored.folder, stored.deck, db, now=self._now)

    @contextmanager
    def _db_or_download(self, deck_id: int, then: str) -> Generator[CardDb]:
        """The card data, or, when it is missing or old only because a sync is downloading it, the same
        refusal as a write that looks cards up gets (ADR 0042) in place of the advice to run a sync."""
        try:
            db = CardDb(self._settings.card_db)
        except CardDataError as error:
            with self._sync_lock:
                downloading = self._sync.running and not self._sync.cards_ready
                phase, started_at = self._sync.progress, self._sync.started_at
            if not downloading:
                raise
            log.info(
                "refused the write for deck %d (%s): %s; the sync has run for %s, now at: %s",
                deck_id,
                _Wait.CARDS.value,
                error,
                self._elapsed(started_at),
                phase,
            )
            raise CardDataDownloadingError(self._wait_text(_Wait.CARDS, then, deck_id)) from error
        with db:
            yield db

    @contextmanager
    def _service_and_db(self, stored: StoredDeck) -> Generator[tuple[BoardService, CardDb]]:
        with self._db() as db:
            yield BoardService(stored.folder, stored.deck, db, now=self._now), db


def _card_view(
    card: BoardCard, info: CardInfo | None, text: CardText | None, image: str | None, *, today: date
) -> Json:
    """A board card as the page shows it. One moved from the previews that the card data lacks takes its
    face from the snapshot the board kept; `out` is its release day and `upcoming` whether that is after
    today, which puts "Out <day>" on the tile in place of a share."""
    view = card_json(card)
    view.pop("printing")
    # Only while the card data lacks the card; once it knows it, the card data is the truth.
    kept = card.printing if info is None else None
    view.update(
        manaCost=info.mana_cost if info else kept.mana_cost if kept else "",
        typeLine=info.type_line if info else kept.type_line if kept else "",
        priceCents=info.cheapest_cents if info else None,
        gameChanger=info.game_changer if info else False,
        text=text.text if text else kept.oracle_text if kept else "",
        image=image or (image_url(kept.scryfall_id) if kept else None),
        pool=_pool_json(card),
        out=card.printing.released_at.isoformat() if card.printing else None,
        upcoming=card.printing is not None and card.printing.released_at > today,
    )
    return view


def _type_category(card: BoardCard, info: CardInfo | None) -> str | None:
    """The category a card is filed under by its type, from the card data or else the board's snapshot."""
    if info is not None:
        return default_category(info)
    return type_category(card.printing.type_line) if card.printing else None


def _fits(deck: Deck, fit: PreviewFit) -> list[str]:
    """What a preview fits, as its tile and its board reason say it: the deck tags it matches, the commander
    that wants it (by the deck's short name) and the short roles it fills."""
    return [
        *fit.tags,
        *([deck.short_name] if fit.fits_commander else []),
        *(role.value.capitalize() for role in fit.roles),
    ]


def _pool_json(card: BoardCard) -> Json | None:
    """For an alike or tagged idea, how many of its pool's decks play it, the pool's size and the share it was
    judged by (recency-weighted, ADR 0071; the plain share on boards written before that);
    None for any other card and for one the board holds no pool numbers for (the next sync adds them)."""
    if card.origin_pool is None:
        return None
    pool = card.origin_pool
    return {"count": pool.count, "total": pool.total, "share": round(pool.share, 4)}


def land_options(db: CardDb, deck: Deck, folder: Path) -> tuple[list[LandOption], int | None]:
    """Lands the suggestion may name, and the deck's working budget (ADR 0024, 0025).

    Options are in the commander's identity, neither in the deck nor turned down on its board, and within the
    deck budget's ceiling.
    """
    main = db.resolve(deck.main_cards)
    identity = deck_identity(main) or ""
    budget = resolved_budget(deck.bracket, main, read_profile(folder).max_card_cents)
    skip = {card.name.casefold() for card in deck.main_cards} | {
        name.casefold() for name in read_board(folder).rejected_names
    }
    options = [
        LandOption(mana, cents)
        for mana, cents in db.lands(identity, max_cents=budget.ceiling)
        if mana.name.casefold() not in skip
    ]
    return options, budget.line


def _real_commander_slot(db: CardDb, name: str, *, partner: bool) -> str | None:
    """The card data's spelling of a name in a pair, or None when it may not stand there: the first must be a
    commander, the second (partner) any commander-legal card, because the pair itself is not checked."""
    info = db.card_named(name.strip())
    if info is None or not info.commander_legal:
        return None
    if partner or any(found.oracle_id == info.oracle_id for found in db.search_commanders(info.name)):
        return info.name
    return None


def _grace_from_page(entries: object) -> dict[str, float]:
    """The panel's grace cards, [{name, factor}], by trimmed name; ProfileError for a payload that is not one.

    The bridge hands over whatever the page sent, so the shape and sizes are checked here, before any lookup.
    """
    if not isinstance(entries, list):
        raise ProfileError("the grace cards must be a list of cards with their factors")
    items = cast("list[object]", entries)
    if len(items) > MAX_LIST:
        raise ProfileError(f"the grace holds at most {MAX_LIST} cards")
    found: dict[str, float] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ProfileError("each grace card needs a name and a factor")
        entry = cast("Json", item)
        name, factor = entry.get("name"), entry.get("factor")
        if not isinstance(name, str) or not name.strip():
            raise ProfileError("a grace card needs a name")
        name = name.strip()
        if len(name) > MAX_TEXT:
            raise ProfileError(f"{name[:30]}...: a card name is at most {MAX_TEXT} characters")
        if (
            isinstance(factor, bool)
            or not isinstance(factor, int | float)
            or not math.isfinite(factor)
            or not (1 < factor <= MAX_GRACE)
        ):
            raise ProfileError(f"{name}: the factor must be a number over 1 and at most {MAX_GRACE:g}")
        if name in found:
            raise ProfileError(f"{name} is listed twice in the grace cards")
        found[name] = float(factor)
    return found


def _isolate_from_page(value: object) -> int | None:
    """The panel's isolate setting: a whole number of grace cards, or None for off; ProfileError otherwise.

    The range, 1 to the number of grace cards, is the profile's to check once the cards are known."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProfileError("isolate must be a whole number of grace cards, or empty")
    return value


def _grace_json(profile: Profile, shares: ShareTable) -> Json:
    """The deck's grace cards, how many counted lists hold them and what discovery and isolation did."""
    view: Json = {
        "cards": [{"name": name, "factor": factor} for name, factor in profile.grace.items()],
        "holding": shares.graced,
        "lists": shares.absent.total,
    }
    isolation = shares.isolation
    if isolation:
        view["isolation"] = {
            "minimum": isolation.minimum,
            "matched": isolation.matched,
            "read": isolation.read,
            "applied": isolation.applied,
            "note": isolation.note,
        }
    discovery = shares.discovery
    if discovery is not None:
        view["discovery"] = {
            "minimum": discovery.minimum,
            "matched": discovery.matched,
            "added": discovery.added,
            "windowDays": discovery.window_days,
            "incomplete": discovery.incomplete,
        }
    return view


def _share_json(share: WeightedShare | None) -> Json | None:
    """A card's weighted share, its raw count and each source's part, with the page's wording; None when no
    list was read."""
    if share is None:
        return None
    return {
        **_source_json(share),
        **({"other": _source_json(share.other), "lift": share.lift} if share.other else {}),
        "label": share_label(share),
        "tip": share_tip(share),
        "meta": _source_json(share.meta) if share.meta else None,
        "archidekt": _source_json(share.archidekt) if share.archidekt else None,
    }


def _source_json(part: SourceShare | WeightedShare) -> Json:
    return {"share": round(part.share, 4), "count": part.count, "total": part.total}


def _target_json(target: Target) -> Json:
    return {
        "name": target.name,
        "reason": target.reason,
        "source": target.source.value,
    }


def _unavailable_reason(data: MetaData) -> Json:
    """Why a meta source has nothing to show, when a fetch failed; nothing for one that was never fetched."""
    reasons = {
        answer.error
        for answer in (data.lists, data.field, data.peers)
        if answer.error and answer.error != NOT_FETCHED and answer.error not in NOT_READ
    }
    return {"unavailable": "; ".join(sorted(reasons))[:300]} if reasons else {}


def _log_save(deck_id: int, saved: BoardSave) -> None:
    resolution = saved.resolution
    if saved.result is not None:
        log.info(
            "saved deck %d on Archidekt: %d change(s), %d board card(s) applied",
            deck_id,
            len(resolution.changes),
            len(saved.applied),
        )
        if saved.result.mismatches:
            log.info(
                "deck %d on Archidekt differs from the save: %s", deck_id, "; ".join(saved.result.mismatches)
            )
    elif resolution.problems:
        log.warning("save of deck %d not made: %s", deck_id, "; ".join(resolution.problems))
    else:
        log.info(
            "save of deck %d sent nothing: %d board card(s) already in the deck", deck_id, len(saved.applied)
        )


def _resolution_json(resolution: Resolution) -> Json:
    return {
        "deck": resolution.deck.id,
        "changes": [
            {"kind": c.kind.value, "mark": change_mark(c), "name": c.name, "text": change_text(c)}
            for c in resolution.changes
        ],
        "problems": list(resolution.problems),
        "warnings": list(resolution.warnings),
        "skipped": list(resolution.skipped),
        "before": resolution.main_before,
        "after": resolution.main_after,
    }
