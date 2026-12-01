"use strict";

// A save changes the deck on Archidekt; its confirmation stays long enough to be noticed.
const SAVED_MS = 12000;

/* Review and save */

// Which review step failed with an expired login ("preview" or "save"), to retry after signing in again.
let reviewRetry = null;

function setupReview() {
  const dialog = $("review-dialog");
  $("review").addEventListener("click", openReview);
  $("review-cancel").addEventListener("click", () => dialog.close());
  $("review-signin").addEventListener("click", signInAndRetryReview);
  $("review-save").addEventListener("click", saveChanges);
  dialog.addEventListener("cancel", (event) => { if (state.busy) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    reviewRetry = null;
    $("review").focus();
  });
  closeOnBackdrop(dialog, () => !state.busy);
}

function busy(text) {
  state.busy = Boolean(text);
  $("review-busy").hidden = !text;
  $("review-busy-text").textContent = text || "";
  $("review-save").disabled = state.busy;
  $("review-signin").disabled = state.busy;
  $("review-cancel").disabled = state.busy;
}

// The modal dialog covers the status line, so a refusal is repeated inside it.
function showReviewError(error, retryAction = null) {
  const problem = $("review-error");
  problem.textContent = error instanceof Error ? error.message : String(error);
  problem.hidden = false;
  const needsSignIn = Boolean(retryAction && error && error.signInRequired);
  reviewRetry = needsSignIn ? retryAction : null;
  $("review-signin").hidden = !needsSignIn;
  $("review-save").hidden = needsSignIn;
  if (needsSignIn) $("review-signin").focus();
}

function clearReviewSignIn() {
  reviewRetry = null;
  $("review-signin").hidden = true;
  $("review-save").hidden = false;
}

function signInAndRetryReview() {
  openSignIn({
    keepSession: true,
    onSignedIn: async (sameUser) => {
      const action = reviewRetry;
      clearReviewSignIn();
      if (!sameUser) {
        $("review-dialog").close();
        return;
      }
      if (action === "preview") await loadReviewPreview();
      else if (action === "save") await saveChanges();
    },
  });
}

function showResolution(result) {
  $("review-size").textContent = result.before === result.after
    ? `${result.after} cards in the deck`
    : `${result.before} → ${result.after} cards in the deck`;
  $("review-changes").replaceChildren(...result.changes.map((c) => el("li", { class: c.mark === "+" ? "add" : "cut", text: c.text.replace(/^[+-] /, "") })));
  $("review-problems").replaceChildren(...result.problems.map((text) => el("li", { text })));
  const warnings = [...result.warnings, ...bracketWarnings(result.bracket)];
  $("review-warnings").replaceChildren(...warnings.map((text) => el("li", { text })));
  // Queued changes the deck on Archidekt already holds, or that leave it as it is.
  $("review-notes").replaceChildren(...result.skipped.map((text) => el("li", { text })));
  const empty = $("review-empty");
  empty.textContent = result.nothingToSend || "";
  empty.hidden = !result.nothingToSend;
  showReviewBracket(result.bracket);
}

// Spellbook's estimate for the deck once the changes are saved; absent when nothing counted changes.
function showReviewBracket(bracket) {
  const line = $("review-bracket");
  line.hidden = !bracket;
  if (!bracket) return;
  const now = bracket.before && bracket.before !== bracket.after ? `, now ${bracket.before}` : "";
  line.textContent = bracket.after
    ? `Bracket after saving: ${bracket.after} (${bracket.afterLabel})${now}`
    : "Bracket after saving: unknown, Commander Spellbook didn't answer";
  line.title = bracket.unavailable || "";
  line.classList.toggle("warn", bracket.check.notes.length > 0);
}

function bracketWarnings(bracket) {
  if (!bracket) return [];
  const causes = bracket.check.causes.map((c) => `${c.tag}: ${c.reason}: ${c.cards.join(" + ")}`);
  return [...bracket.check.notes, ...causes];
}

async function openReview() {
  const dialog = $("review-dialog");
  $("review-deck").textContent = state.view.short;
  showResolution({ before: 0, after: 0, changes: [], problems: [], warnings: [], skipped: [], nothingToSend: null });
  $("review-size").textContent = "";
  const save = $("review-save");
  save.textContent = "Save to Archidekt";
  clearReviewSignIn();
  $("review-error").hidden = true;
  dialog.showModal();
  await loadReviewPreview();
}

async function loadReviewPreview() {
  const save = $("review-save");
  clearReviewSignIn();
  $("review-error").hidden = true;
  busy("Checking the deck on Archidekt…");
  try {
    const result = await api("preview", state.current);
    showResolution(result);
    save.dataset.stamp = result.stamp;
    busy("");
    const count = result.changes.length;
    const done = result.done.length;
    // With nothing to send, a save only marks the queued cards the deck already holds as applied.
    save.textContent = count === 0 && done > 0
      ? `Mark ${done} card${done === 1 ? "" : "s"} applied`
      : `Save ${count} change${count === 1 ? "" : "s"} to Archidekt`;
    save.disabled = (count === 0 && done === 0) || result.problems.length > 0;
    (save.disabled ? $("review-cancel") : save).focus();
  } catch (error) {
    busy("");
    save.disabled = true;
    showReviewError(error, "preview");
  }
}

async function saveChanges() {
  clearReviewSignIn();
  $("review-error").hidden = true;
  busy("Saving to Archidekt…");
  try {
    const result = await api("commit", state.current, $("review-save").dataset.stamp);
    busy("");
    if (!result.saved && result.applied.length) {
      $("review-dialog").close();
      const one = result.applied.length === 1;
      showStatus(`Marked ${result.applied.join(", ")} applied: the deck on Archidekt already had ${one ? "it" : "them"}, so nothing was sent.`, false, SAVED_MS);
      await refresh();
      return;
    }
    if (!result.saved) {
      showResolution(result);
      $("review-save").disabled = true;
      return;
    }
    $("review-dialog").close();
    const count = result.changes.length;
    const saved = `Saved ${count} change${count === 1 ? "" : "s"} to Archidekt`;
    // A warning (the label read fell back) stays on screen like a difference does.
    const problems = [...result.warnings];
    if (result.mismatches.length) problems.unshift(`Archidekt differs: ${result.mismatches.join("; ")}`);
    if (problems.length) showStatus(`${saved}, but ${problems.join("; ")}`, true);
    else showStatus(`${saved}. Restore point in Activity.`, false, SAVED_MS);
    await refresh();
  } catch (error) {
    busy("");
    showReviewError(error, "save");
  }
}
