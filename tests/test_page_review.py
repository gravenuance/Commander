"""The app page's save flow: its real scripts run under Node (`pagerun`)."""

from pagerun import Answer, needs_node, page

pytestmark = needs_node

WARNING = "could not read your card labels (HTTP 500); labelling in Archidekt's default colours"


def saved(mismatches: str = "[]", warnings: str = "[]") -> Answer:
    """The status line after a save the bridge answered with these mismatches and warnings."""
    return page(f"""
    state.current = null;
    stub.decks = async () => ({{ decks: [] }});
    stub.commit = async () => ({{ saved: true, changes: [1, 2], mismatches: {mismatches},
      warnings: {warnings}, applied: [] }});
    $("review-save").dataset.stamp = "stamp";
    await saveChanges();
    const status = $("status");
    return {{ text: $("status-text").textContent, error: status.classList.contains("error"),
      shown: !status.hidden, dialogError: !$("review-error").hidden }};
    """)


def test_a_clean_save_confirms_and_points_to_the_restore_point() -> None:
    assert saved() == {
        "text": "Saved 2 changes to Archidekt. Restore point in Activity.",
        "error": False,
        "shown": True,
        "dialogError": False,
    }


def test_a_save_whose_label_read_failed_keeps_the_warning_on_screen_until_dismissed() -> None:
    status = saved(warnings=f'["{WARNING}"]')

    assert status["text"] == f"Saved 2 changes to Archidekt, but {WARNING}"
    assert status["error"] is True


def test_a_save_that_differs_on_archidekt_says_how() -> None:
    status = saved(mismatches='["Arcane Signet is missing"]')

    assert status["text"] == "Saved 2 changes to Archidekt, but Archidekt differs: Arcane Signet is missing"
    assert status["error"] is True


def test_a_save_with_both_a_difference_and_a_warning_says_both() -> None:
    status = saved(mismatches='["Arcane Signet is missing"]', warnings=f'["{WARNING}"]')

    assert status["text"] == (
        f"Saved 2 changes to Archidekt, but Archidekt differs: Arcane Signet is missing; {WARNING}"
    )


def reviewed(answer: str) -> Answer:
    """The review dialog once the bridge answered the preview with this resolution."""
    return page(f"""
    state.current = 1;
    state.view = {{ short: "Kraum & Tymna" }};
    stub.preview = async () => ({{ deck: 1, problems: [], warnings: [], before: 100, after: 100,
      bracket: null, stamp: "s", {answer} }});
    await openReview();
    const empty = $("review-empty");
    return {{ empty: empty.hidden ? null : empty.textContent,
      notes: [...$("review-notes").children].map((li) => li.textContent),
      save: $("review-save").textContent, disabled: $("review-save").disabled }};
    """)


ALREADY = (
    "Arcane Signet: already in the deck on Archidekt, so its cut Disruptor Flute stays;"
    " saving marks it applied"
)
NOTHING = "Nothing to send to Archidekt: the deck there already has Arcane Signet."


def test_a_preview_with_nothing_to_send_says_why_and_offers_to_mark_the_card_applied() -> None:
    answer = reviewed(
        f'changes: [], skipped: ["{ALREADY}"], done: ["Arcane Signet"], nothingToSend: "{NOTHING}"'
    )

    assert answer == {
        "empty": NOTHING,
        "notes": [ALREADY],
        "save": "Mark 1 card applied",
        "disabled": False,
    }


def test_a_preview_with_nothing_to_send_and_nothing_done_says_why_and_offers_no_save() -> None:
    reason = "Nothing to send to Archidekt: remove Mountain: not in the deck"
    answer = reviewed(
        f'changes: [], skipped: ["remove Mountain: not in the deck"], done: [], nothingToSend: "{reason}"'
    )

    assert (answer["empty"], answer["disabled"]) == (reason, True)


def test_a_preview_with_changes_shows_no_empty_reason() -> None:
    answer = reviewed(
        'changes: [{ kind: "add", mark: "+", name: "Arcane Signet", text: "+ Arcane Signet" }],'
        " skipped: [], done: [], nothingToSend: null"
    )

    assert answer == {"empty": None, "notes": [], "save": "Save 1 change to Archidekt", "disabled": False}


def test_marking_cards_applied_closes_the_review_and_says_nothing_was_sent() -> None:
    answer = page("""
    state.current = null;
    stub.decks = async () => ({ decks: [] });
    stub.commit = async () => ({ saved: false, changes: [], problems: [], warnings: [], skipped: [],
      mismatches: [], applied: ["Arcane Signet"], before: 100, after: 100 });
    $("review-dialog").showModal();
    $("review-save").dataset.stamp = "stamp";
    await saveChanges();
    return { text: $("status-text").textContent, open: $("review-dialog").open };
    """)

    assert answer == {
        "text": "Marked Arcane Signet applied: the deck on Archidekt already had it, so nothing was sent.",
        "open": False,
    }


def test_a_save_that_empties_the_queue_does_not_leave_focus_on_the_disabled_review_button() -> None:
    seen = page("""
    const view = (pending) => ({
      id: 1, short: "D", name: "Deck", url: "https://archidekt.com/decks/1", bracket: null,
      effectiveBracket: null, archetype: "", tags: [], leanings: [], pending, stats: null, grid: [],
      cards: [], activity: [], stamp: "s" });
    state.current = 1;
    state.view = view(2);
    renderDeck();
    $("review").focus();
    state.view = view(0);
    renderDeck();
    return { focus: document.activeElement.id, disabled: $("review").disabled };
    """)
    assert seen == {"focus": "main", "disabled": True}


def test_review_dialog_closes_on_backdrop_click_only_when_idle_and_outside_its_box() -> None:
    seen = page("""
    setupReview();
    const dialog = $("review-dialog");
    const rect = { left: 100, top: 100, right: 400, bottom: 300, width: 300, height: 200 };
    dialog.getBoundingClientRect = () => rect;
    dialog.showModal();
    state.busy = true;
    await fire(dialog, "click", { clientX: 10, clientY: 10 });
    const whileBusy = dialog.open;
    state.busy = false;
    await fire(dialog, "click", { clientX: 200, clientY: 200 });
    const insideBox = dialog.open;
    await fire(dialog, "click", { clientX: 10, clientY: 10 });
    return { whileBusy, insideBox, onBackdrop: dialog.open };
    """)
    assert seen == {"whileBusy": True, "insideBox": True, "onBackdrop": False}


def test_expired_login_during_preview_offers_sign_in_again_and_retries_without_losing_the_deck() -> None:
    seen = page("""
    setupAccount();
    setupReview();
    accountState.active = true;
    accountState.user = "TESTER";
    accountState.signedIn = true;
    state.current = 42;
    state.view = { short: "Magda" };
    let attempts = 0;
    stub.preview = async () => {
      attempts++;
      if (attempts === 1) {
        return {
          error: "the saved Archidekt login has expired. Sign in to Archidekt.",
          signInRequired: true,
        };
      }
      return { deck: 42, changes: [{ mark: "+", text: "+ Arcane Signet" }], problems: [], warnings: [],
        skipped: [], done: [], nothingToSend: null, before: 100, after: 100, bracket: null, stamp: "fresh" };
    };
    stub.sign_in = async (user, password) => ({
      user, signedIn: true, sync: { running: false, progress: "", summary: "", failed: false, decks: {} },
    });
    await openReview();
    const onError = {
      signInHidden: $("review-signin").hidden,
      saveHidden: $("review-save").hidden,
      error: $("review-error").textContent,
    };
    await fire($("review-signin"), "click");
    const signInOpened = $("signin-dialog").open;
    $("signin-password").value = "pw";
    await fire($("signin-form"), "submit");
    await settle();
    return {
      onError,
      signInOpened,
      signInClosed: !$("signin-dialog").open,
      current: state.current,
      attempts,
      saveText: $("review-save").textContent,
      saveHidden: $("review-save").hidden,
      signInHidden: $("review-signin").hidden,
      stamp: $("review-save").dataset.stamp,
    };
    """)
    assert seen == {
        "onError": {
            "signInHidden": False,
            "saveHidden": True,
            "error": "the saved Archidekt login has expired. Sign in to Archidekt.",
        },
        "signInOpened": True,
        "signInClosed": True,
        "current": 42,
        "attempts": 2,
        "saveText": "Save 1 change to Archidekt",
        "saveHidden": False,
        "signInHidden": True,
        "stamp": "fresh",
    }


def test_expired_login_during_commit_offers_sign_in_again_and_retries_the_save() -> None:
    seen = page("""
    setupAccount();
    setupReview();
    accountState.active = true;
    accountState.user = "TESTER";
    accountState.signedIn = true;
    state.current = 42;
    state.view = { short: "Magda" };
    let saves = 0;
    stub.commit = async () => {
      saves++;
      if (saves === 1) {
        return {
          error: "the saved Archidekt login has expired. Sign in to Archidekt.",
          signInRequired: true,
        };
      }
      return { saved: true, changes: [1], mismatches: [], warnings: [], applied: ["Arcane Signet"] };
    };
    stub.sign_in = async (user) => ({
      user, signedIn: true, sync: { running: false, progress: "", summary: "", failed: false, decks: {} },
    });
    stub.decks = async () => ({ decks: [{ id: 42, short: "Magda", name: "Magda", queued: 0 }] });
    stub.deck = async () => ({ id: 42, short: "Magda", name: "Magda", url: "https://archidekt.com/decks/42",
      bracket: null, effectiveBracket: null, archetype: "", tags: [], leanings: [], pending: 0, stats: null,
      grid: [], cards: [], activity: [], stamp: "s", previews: 0 });
    $("review-dialog").showModal();
    $("review-save").dataset.stamp = "stamp";
    await saveChanges();
    const offered = !$("review-signin").hidden && $("review-save").hidden;
    await fire($("review-signin"), "click");
    $("signin-password").value = "pw";
    await fire($("signin-form"), "submit");
    await settle();
    return {
      offered,
      saves,
      current: state.current,
      reviewClosed: !$("review-dialog").open,
      status: $("status-text").textContent,
    };
    """)
    assert seen == {
        "offered": True,
        "saves": 2,
        "current": 42,
        "reviewClosed": True,
        "status": "Saved 1 change to Archidekt. Restore point in Activity.",
    }
