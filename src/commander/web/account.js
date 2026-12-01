"use strict";

/* Account: who is signed in, signing in and out, and the app's sync (ADR 0023) */

// `active` is whether the page shows an account: it is false until a sign-in succeeds, and again after any way
// out of the sign-in dialog without one. It is the page's own state; the bridge keeps the config's account.
// `epoch` counts the changes of that, so a deck answer that outlives its account is dropped.
const accountState = { user: null, signedIn: false, syncing: false, active: false, epoch: 0 };

// Each sync button with the line under it that says why it cannot be pressed, or what the sync is doing.
const SYNC_ROWS = [["sync-decks", "sync-status"], ["no-decks-sync", "no-decks-note"]];
const SYNC_TIP = "Pull your decks, then refresh the meta and ideas";
const NO_ACCOUNT_NOTE = "Sign in to sync";
const ACCOUNT_FAILED_NOTE = "Could not read the account; see the log";

// Context for the currently open sign-in dialog: whether closing or signing back in as the same user
// keeps the current view intact, what to run on success, and the initial username for unsaved-input checks.
const signInContext = { keepSession: false, onSignedIn: null, initialUser: "", opener: null };

function hasUnsavedSignIn() {
  return $("signin-password").value !== "" || $("signin-user").value !== signInContext.initialUser;
}

function setupAccount() {
  $("sign-in").addEventListener("click", () => openSignIn());
  $("sign-out").addEventListener("click", signOut);
  $("sync-decks").addEventListener("click", startSync);
  $("no-decks-sync").addEventListener("click", startSync);
  $("signin-cancel").addEventListener("click", () => $("signin-dialog").close());
  $("signed-out-sign-in").addEventListener("click", () => openSignIn());
  // Not now, Escape and every other way out land here: without a sign-in the page shows no one,
  // unless the dialog was opened over an active session (expired token / re-auth from Review).
  $("signin-dialog").addEventListener("close", () => {
    const { keepSession, opener } = signInContext;
    Object.assign(signInContext, { keepSession: false, onSignedIn: null, opener: null });
    if (accountState.active && (accountState.signedIn || keepSession)) {
      if (opener && opener.isConnected) opener.focus();
      return;
    }
    showSignedOut();
    $("signed-out-sign-in").focus();
  });
  closeOnBackdrop($("signin-dialog"), () => !$("signin-submit").disabled && !hasUnsavedSignIn());
  $("signin-form").addEventListener("submit", (event) => {
    event.preventDefault();
    signIn();
  });
}

// Verifies the saved Archidekt login at startup without blocking local decks or failing offline.
async function checkStartupLogin() {
  const epoch = accountState.epoch;
  try {
    const answer = await window.pywebview.api.check_login();
    if (pageUserGone(epoch) || !answer || answer.error || !answer.expired) return;
    if (document.querySelector("dialog[open]")) return;
    openSignIn({ reason: answer.reason || "Your Archidekt login has expired.", keepSession: true });
  } catch { /* startup check is advisory; offline or missing bridge leaves local decks usable */ }
}

async function loadAccount() {
  const answer = await window.pywebview.api.account();
  if (answer.error) {
    paintSync(false, true, ACCOUNT_FAILED_NOTE);
    return null;
  }
  renderAccount(answer);
  return answer;
}

function renderAccount(a) {
  const wasSyncing = accountState.syncing;
  Object.assign(accountState, { user: a.user, signedIn: a.signedIn, syncing: a.sync.running });
  paintFetchStates(a.sync.running ? a.sync.decks : {});
  syncMetaUpdating();
  if (!accountState.active) {
    paintSignedOut();
    return;
  }
  const name = $("account-name");
  name.textContent = a.user || "";
  name.title = !a.user ? "" : a.signedIn ? `Signed in to Archidekt as ${a.user}` : `${a.user}, not signed in`;
  $("sign-in").hidden = Boolean(a.user && a.signedIn);
  $("sign-out").hidden = !a.user;
  paintSync(a.sync.running, !a.user, a.sync.running ? a.sync.progress : a.user ? "" : NO_ACCOUNT_NOTE);
  if (wasSyncing && !a.sync.running && a.sync.summary) {
    showStatus(a.sync.summary, a.sync.failed);
    reloadAfterSync();
  }
}

// The foot of the deck list while the page has no account: no name, Sync off with its note, Sign in offered.
function paintSignedOut() {
  const name = $("account-name");
  name.textContent = "";
  name.title = "";
  $("sign-in").hidden = false;
  $("sign-out").hidden = true;
  paintSync(false, true, NO_ACCOUNT_NOTE);
}

// A sync button is disabled while a sync runs, and without an account to sync; the note says which.
function paintSync(running, blocked, note) {
  for (const [buttonId, noteId] of SYNC_ROWS) {
    const button = $(buttonId);
    button.hidden = false;
    button.disabled = running || blocked;
    button.title = note || SYNC_TIP;
    if (running) button.setAttribute("aria-busy", "true");
    else button.removeAttribute("aria-busy");
    button.querySelector(".spinner").hidden = !running;
    $(noteId).textContent = note;
  }
}

async function reloadAfterSync() {
  try {
    await refresh();
  } catch (error) { noteFailure(error); }
}

// True when an answer asked for under `epoch` belongs to an account the page no longer shows.
function pageUserGone(epoch) {
  return epoch !== accountState.epoch || !accountState.active;
}

// The page shows this account from now on; the caller loads its decks. `answer` is null when it could not be read.
function enterAccount(answer) {
  accountState.epoch++;
  accountState.active = true;
  $("signed-out").hidden = true;
  if (answer) renderAccount(answer);
}

// Empties the page of the account's decks: the list, the deck, the rail panels and the name, then offers Sign in.
function showSignedOut() {
  accountState.epoch++;
  accountState.active = false;
  state.decks = [];
  state.current = null;
  state.view = null;
  state.stamps = {};
  renderDecks();
  renderActivity([]);
  resetMana();
  showRailFor(false);
  $("deck").hidden = true;
  $("loading").hidden = true;
  $("no-decks").hidden = true;
  $("copy-to-buy").hidden = true;
  $("buy-open").hidden = true;
  buyForget();
  $("signed-out").hidden = false;
  paintSignedOut();
}

function openSignIn({ reason = "", keepSession = false, onSignedIn = null } = {}) {
  const initialUser = accountState.user || "";
  Object.assign(signInContext, {
    keepSession,
    onSignedIn,
    initialUser,
    opener: keepSession ? document.activeElement : null,
  });
  $("signin-user").value = initialUser;
  $("signin-password").value = "";
  $("signin-error").textContent = reason;
  $("signin-error").hidden = !reason;
  $("signin-dialog").showModal();
  (initialUser ? $("signin-password") : $("signin-user")).focus();
}

async function signIn() {
  const submit = $("signin-submit");
  const password = $("signin-password");
  submit.disabled = true;
  $("signin-error").hidden = true;
  const previousUser = accountState.user;
  const { keepSession, onSignedIn } = signInContext;
  try {
    const answer = await window.pywebview.api.sign_in($("signin-user").value, password.value);
    if (answer.error) {
      $("signin-error").textContent = answer.error;
      $("signin-error").hidden = false;
      password.focus();
      return;
    }
    const sameUser = Boolean(
      keepSession && previousUser && answer.user && answer.user.toLowerCase() === previousUser.toLowerCase(),
    );
    // Clear opener before close so the close handler does not steal focus from the retry or deck list.
    signInContext.opener = null;
    if (sameUser) {
      accountState.active = true;
      $("signed-out").hidden = true;
      renderAccount(answer);
      $("signin-dialog").close();
      if (onSignedIn) await onSignedIn(true);
      return;
    }
    enterAccount(answer);
    $("signin-dialog").close();
    if (onSignedIn) await onSignedIn(false);
    await showAccountDecks();
    // The dialog's opener is hidden by now, so focus would fall to the page body.
    ($("deck-list").querySelector(".deck-button") ?? $("sync-decks")).focus();
  } catch {
    $("signin-error").textContent = "Signing in failed; the details are in the log.";
    $("signin-error").hidden = false;
  } finally {
    // The password leaves the page however the call ends: a retry types it again.
    password.value = "";
    submit.disabled = false;
  }
}

// The page starts over with the account's decks, which may live in another folder than the last ones.
async function showAccountDecks() {
  buyForget();
  state.current = null;
  state.view = null;
  state.stamps = {};
  $("deck").hidden = true;
  showRailFor(false);
  $("loading").hidden = false;
  try {
    await loadDecks();
  } finally {
    $("loading").hidden = true;
  }
}

async function signOut() {
  try {
    const answer = await api("sign_out");
    showSignedOut();
    renderAccount(answer);
    openSignIn();
  } catch (error) { noteFailure(error); }
}

// True while a click on Sync is sent, until the buttons show the sync running; a second click is ignored.
let syncRequested = false;

async function startSync() {
  if (syncRequested) return;
  syncRequested = true;
  try {
    await api("sync");
    await loadAccount();
  } catch (error) { noteFailure(error); } finally {
    syncRequested = false;
  }
}
