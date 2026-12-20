"""The app page's settings dialog, grace cards included: its real scripts run under Node (`pagerun`)."""

from pagerun import Answer, needs_node, page

pytestmark = needs_node

# Shared by the programs: the bridge's settings answer and helpers that read and drive the grace rows.
PRELUDE = """
const answer = (over = {}) => ({
  adjacent: [], ignore: [], tagSearch: false, themes: [], leanings: [], maxAdjacent: 8, maxGrace: 10,
  isolate: null,
  grace: [{ name: "Basalt Monolith", factor: 3 }, { name: "Rings of Brighthearth", factor: 2.5 }], ...over,
});
let refreshed = 0;
refresh = async () => { refreshed++; };
state.current = 1;
$("deck-short").textContent = "Magda";
setupSettings();
const open = async (over) => {
  stub.settings = async () => answer(over);
  await openSettings();
};
const rows = () => [...$("settings-grace").children].map((li) => ({
  name: li.querySelector(".grace-name").textContent,
  factor: li.querySelector("input").value,
  factorLabel: li.querySelector("input").getAttribute("aria-label"),
  removeLabel: li.querySelector("button").getAttribute("aria-label"),
}));
const saves = () => calls.filter((c) => c[0] === "save_settings");
const type = async (node, value) => { node.value = value; await fire(node, "input"); };
const add = async (name, factor) => {
  await type($("settings-grace-name"), name);
  await type($("settings-grace-factor"), factor);
  await fire($("settings-grace-add"), "click");
};
"""


def run(program: str) -> Answer:
    return page(PRELUDE + program)


def test_the_dialog_lists_each_grace_card_with_its_factor() -> None:
    seen = run("""
    await open();
    return { rows: rows(), open: $("settings-dialog").open, name: $("settings-grace-name").value,
      factor: $("settings-grace-factor").value };
    """)
    assert seen["open"] is True
    assert seen["rows"] == [
        {
            "name": "Basalt Monolith",
            "factor": "3",
            "factorLabel": "Factor for Basalt Monolith",
            "removeLabel": "Remove Basalt Monolith",
        },
        {
            "name": "Rings of Brighthearth",
            "factor": "2.5",
            "factorLabel": "Factor for Rings of Brighthearth",
            "removeLabel": "Remove Rings of Brighthearth",
        },
    ]
    assert (seen["name"], seen["factor"]) == ("", "3")


def test_settings_shows_the_current_decks_search_even_without_isolation() -> None:
    seen = run("""
    state.view = { id: 1, grace: { lists: 42, discovery: {
      matched: 7, minimum: 2, windowDays: 180, added: 3, incomplete: false
    } }, ideaGrace: { isolation: { minimum: 2, applied: true, matched: 7, read: 42 } } };
    await open();
    const summary = $("settings-grace-summary");
    const text = summary.textContent;
    $("settings-dialog").close();
    state.current = 2;
    await open();
    return { text, hidden: summary.hidden };
    """)
    assert seen["text"] == (
        "Found 7 lists with 2+ grace cards in 180 days · 3 added · 42 lists counted"
        " · Considering uses 7 of 42 lists with 2+ grace cards."
    )
    assert seen["hidden"] is True


def test_a_deck_without_grace_cards_lists_none() -> None:
    assert run("await open({ grace: [] }); return rows();") == []


def test_adding_changing_and_removing_cards_save_as_one_payload_on_the_save_button() -> None:
    seen = run("""
    stub.save_settings = async () => answer();
    await open();
    await add("  Sol Ring ", "4");
    const added = rows();
    await type($("settings-grace").children[1].querySelector("input"), "6");
    await fire($("settings-grace").children[0].querySelector("button"), "click");
    const beforeSave = saves().length;
    await fire($("settings-save"), "click");
    return { added, beforeSave, saves: saves(), after: { name: $("settings-grace-name").value,
      factor: $("settings-grace-factor").value }, closed: !$("settings-dialog").open, refreshed };
    """)
    assert [r["name"] for r in seen["added"]] == ["Basalt Monolith", "Rings of Brighthearth", "Sol Ring"]
    assert seen["added"][2]["factor"] == "4"
    assert seen["beforeSave"] == 0
    assert seen["saves"] == [
        [
            "save_settings",
            1,
            [],
            [],
            False,
            [{"name": "Rings of Brighthearth", "factor": 6}, {"name": "Sol Ring", "factor": 4}],
            None,
        ]
    ]
    assert seen["after"] == {"name": "", "factor": "3"}
    assert seen["closed"] is True
    assert seen["refreshed"] == 1


def test_adding_a_card_already_listed_changes_its_factor_instead_of_adding_a_row() -> None:
    seen = run("""
    await open();
    await add("basalt monolith", "7.5");
    return rows().map((r) => [r.name, r.factor]);
    """)
    assert seen == [["Basalt Monolith", "7.5"], ["Rings of Brighthearth", "2.5"]]


def test_the_name_field_takes_enter_and_a_blank_name_adds_nothing() -> None:
    seen = run("""
    await open({ grace: [] });
    await fire($("settings-grace-add"), "click");
    const blank = rows().length;
    $("settings-grace-name").value = "Sol Ring";
    await fire($("settings-grace-name"), "keydown", { key: "Enter" });
    return { blank, rows: rows().map((r) => [r.name, r.factor]) };
    """)
    assert seen == {"blank": 0, "rows": [["Sol Ring", "3"]]}


def test_a_factor_outside_the_range_is_refused_in_the_dialog_and_adds_nothing() -> None:
    seen = run("""
    await open({ grace: [] });
    const refusals = [];
    for (const factor of ["1", "0.5", "11", "", "abc"]) {
      await add("Sol Ring", factor);
      refusals.push([$("settings-error").hidden, $("settings-error").textContent, rows().length]);
    }
    await add("Sol Ring", "2");
    return { refusals, rows: rows().length, hidden: $("settings-error").hidden };
    """)
    assert seen["refusals"] == [[False, "Enter a factor over 1 and at most 10.", 0]] * 5
    assert (seen["rows"], seen["hidden"]) == (1, True)


def test_a_refusal_from_the_save_shows_in_the_dialog_and_keeps_it_open_with_the_edits() -> None:
    seen = run("""
    stub.save_settings = async () => ({ error: "No card named 'Nonesuch Relic' (check the spelling)" });
    await open();
    await add("Nonesuch Relic", "3");
    await fire($("settings-save"), "click");
    return { text: $("settings-error").textContent, hidden: $("settings-error").hidden,
      open: $("settings-dialog").open, rows: rows().length, refreshed };
    """)
    assert seen == {
        "text": "No card named 'Nonesuch Relic' (check the spelling)",
        "hidden": False,
        "open": True,
        "rows": 3,
        "refreshed": 0,
    }


def test_a_cleared_factor_sets_the_row_to_null_rather_than_zero() -> None:
    seen = run("""
    await open();
    await type($("settings-grace").children[0].querySelector("input"), "");
    return settingsState.grace;
    """)
    assert seen == [
        {"name": "Basalt Monolith", "factor": None},
        {"name": "Rings of Brighthearth", "factor": 2.5},
    ]


def test_a_card_name_is_shown_as_text_never_as_markup() -> None:
    seen = run("""
    await open({ grace: [{ name: "<img src=x onerror=boom()> & <b>Sol</b>", factor: 2 }] });
    const row = $("settings-grace").children[0];
    return { tags: [...row.children].map((c) => c.tagName),
      name: row.querySelector(".grace-name").textContent,
      nested: row.querySelector(".grace-name").children.length };
    """)
    assert seen["tags"] == ["SPAN", "INPUT", "BUTTON"]
    assert seen["name"] == "<img src=x onerror=boom()> & <b>Sol</b>"
    assert seen["nested"] == 0


def test_reopening_the_dialog_shows_the_saved_cards_not_the_discarded_edits() -> None:
    seen = run("""
    await open();
    await add("Sol Ring", "4");
    await fire($("settings-cancel"), "click");
    await open();
    return rows().map((r) => r.name);
    """)
    assert seen == ["Basalt Monolith", "Rings of Brighthearth"]


def test_a_rows_factor_input_takes_any_number_over_one() -> None:
    seen = run("""
    await open();
    const field = $("settings-grace").children[0].querySelector("input");
    return [field.getAttribute("min"), field.getAttribute("max"), field.getAttribute("step")];
    """)
    assert seen == ["1", "10", "any"]


def test_removing_a_card_moves_focus_to_the_next_rows_factor_or_to_the_add_field() -> None:
    seen = run("""
    await open({ grace: [{ name: "A", factor: 2 }, { name: "B", factor: 3 }, { name: "C", factor: 4 }] });
    const remove = (index) => fire($("settings-grace").children[index].querySelector("button"), "click");
    const input = (index) => $("settings-grace").children[index].querySelector("input");
    await remove(1);
    const middle = [rows().map((r) => r.name), document.activeElement === input(1)];
    await remove(1);
    const last = [rows().map((r) => r.name), document.activeElement === $("settings-grace-name")];
    await remove(0);
    return { middle, last, empty: [rows().length, document.activeElement === $("settings-grace-name")] };
    """)
    assert seen == {"middle": [["A", "C"], True], "last": [["A"], True], "empty": [0, True]}


# Typing into the commander box and letting its debounce timer run, as the combobox does after a pause.
SEARCH_PRELUDE = """
const finds = () => calls.filter((c) => c[0] === "find_commanders");
const search = async (text) => {
  const box = $("settings-adjacent-input");
  box.focus();
  box.value = text;
  await fire(box, "input");
  await timers.at(-1).fn();
  return [...$("settings-adjacent-results").children].map((li) => li.children[0].textContent);
};
stub.find_commanders = async (text, partner) => ({
  names: partner ? [`${text} (any card)`] : [`${text} (commander)`],
});
"""


def test_the_first_commander_is_searched_among_commanders_only() -> None:
    seen = run(
        SEARCH_PRELUDE
        + """
    await open();
    const names = await search("tymna");
    return { names, finds: finds() };
    """
    )
    assert seen["names"] == ["tymna (commander)"]
    assert seen["finds"] == [["find_commanders", "tymna", False]]


def test_the_partner_slot_searches_any_card_and_takes_the_pick_as_the_second_name() -> None:
    seen = run(
        SEARCH_PRELUDE
        + """
    await open({ adjacent: [["Tymna the Weaver"]] });
    await fire($("settings-adjacent").querySelector(".chip-pair"), "click");
    const names = await search("raised");
    await fire($("settings-adjacent-results").children[0], "mousedown");
    return { names, finds: finds(), adjacent: settingsState.adjacent };
    """
    )
    assert seen["names"] == ["raised (any card)"]
    assert seen["finds"] == [["find_commanders", "raised", True]]
    assert seen["adjacent"] == [["Tymna the Weaver", "raised (any card)"]]


def test_the_name_after_a_plus_is_searched_as_a_partner_and_the_first_name_is_kept() -> None:
    seen = run(
        SEARCH_PRELUDE
        + """
    await open();
    const names = await search("Tymna the Weaver + raised");
    await fire($("settings-adjacent-results").children[0], "mousedown");
    return { names, finds: finds(), adjacent: settingsState.adjacent };
    """
    )
    assert seen["finds"] == [["find_commanders", "raised", True]]
    assert seen["adjacent"] == [["Tymna the Weaver", "raised (any card)"]]


def test_every_remove_button_of_the_settings_has_a_tooltip_as_well_as_a_name() -> None:
    seen = run("""
    await open({ adjacent: [["Rhys"]], ignore: ["Mountain"] });
    return [...$("settings-dialog").querySelectorAll(".chip-remove")]
      .map((button) => [button.getAttribute("aria-label"), button.getAttribute("title")]);
    """)
    assert seen == [
        ["Remove Rhys", "Remove Rhys"],
        ["Remove Mountain", "Remove Mountain"],
        ["Remove Basalt Monolith", "Remove Basalt Monolith"],
        ["Remove Rings of Brighthearth", "Remove Rings of Brighthearth"],
    ]


def test_saving_refuses_an_edited_row_with_an_out_of_range_or_cleared_factor() -> None:
    seen = run("""
    stub.save_settings = async () => answer();
    await open();
    const outcomes = [];
    for (const bad of ["1", "0.5", "11", ""]) {
      await type($("settings-grace").children[0].querySelector("input"), bad);
      await fire($("settings-save"), "click");
      outcomes.push([
        saves().length,
        $("settings-error").hidden,
        $("settings-error").textContent,
        $("settings-dialog").open,
      ]);
    }
    return outcomes;
    """)
    assert seen == [[0, False, "Basalt Monolith: enter a factor over 1 and at most 10.", True]] * 4


def test_saving_commits_a_typed_grace_card_even_without_pressing_add() -> None:
    seen = run("""
    stub.save_settings = async () => answer();
    await open({ grace: [] });
    await type($("settings-grace-name"), "Protean Hulk");
    await type($("settings-grace-factor"), "10");
    await fire($("settings-save"), "click");
    return { saves: saves(), closed: !$("settings-dialog").open };
    """)
    assert seen["saves"] == [
        ["save_settings", 1, [], [], False, [{"name": "Protean Hulk", "factor": 10}], None]
    ]
    assert seen["closed"] is True


def test_the_isolate_box_shows_the_profiles_setting_and_saves_with_the_rest() -> None:
    seen = run("""
    stub.save_settings = async () => answer();
    await open({ isolate: 2 });
    const shown = $("settings-isolate").value;
    const label = $("settings-isolate").getAttribute("aria-label");
    await type($("settings-isolate"), "1");
    await fire($("settings-save"), "click");
    await open({ isolate: 2 });
    await type($("settings-isolate"), "");
    await fire($("settings-save"), "click");
    return { shown, label, saves: saves().map((c) => c[6]), closed: !$("settings-dialog").open };
    """)
    assert seen["shown"] == "2"
    assert seen["label"] == "Minimum grace cards. Leave blank for automatic isolation in Considering only."
    assert seen["saves"] == [1, None]
    assert seen["closed"] is True


def test_text_the_isolate_box_cannot_read_is_refused_not_saved_as_off() -> None:
    # A browser's number box reports "" with validity.badInput for text like "2e".
    seen = run("""
    stub.save_settings = async () => answer();
    await open({ isolate: 2 });
    $("settings-isolate").validity = { badInput: true };
    await type($("settings-isolate"), "");
    await fire($("settings-save"), "click");
    return [saves().length, $("settings-error").textContent, $("settings-dialog").open];
    """)
    assert seen == [0, "Isolate: enter a whole number from 1 to 2.", True]


def test_a_deck_without_the_setting_leaves_the_isolate_box_empty() -> None:
    assert run("await open(); return $('settings-isolate').value;") == ""


def test_an_isolate_the_grace_cards_cannot_meet_is_refused_in_the_dialog() -> None:
    seen = run("""
    stub.save_settings = async () => answer();
    await open();
    const outcomes = [];
    for (const bad of ["3", "0", "1.5", "-1"]) {
      await type($("settings-isolate"), bad);
      await fire($("settings-save"), "click");
      outcomes.push([saves().length, $("settings-error").hidden, $("settings-error").textContent]);
    }
    // Without grace cards there is nothing to isolate on.
    await open({ grace: [] });
    await type($("settings-isolate"), "1");
    await fire($("settings-save"), "click");
    outcomes.push([saves().length, $("settings-error").textContent]);
    return outcomes;
    """)
    assert seen == [
        [0, False, "Isolate: enter a whole number from 1 to 2."],
        [0, False, "Isolate: enter a whole number from 1 to 2."],
        [0, False, "Isolate: enter a whole number from 1 to 2."],
        [0, False, "Isolate: enter a whole number from 1 to 2."],
        [0, "Isolate: add a grace card first."],
    ]


def test_changing_the_isolate_box_counts_as_an_unsaved_change() -> None:
    seen = run("""
    await open();
    await type($("settings-isolate"), "2");
    await fire($("settings-dialog"), "click");
    return $("settings-dialog").open;
    """)
    assert seen is True


def test_settings_dialog_closes_on_backdrop_click_only_when_untouched() -> None:
    seen = run("""
    await open();
    await fire($("settings-dialog"), "click");
    const whenClean = $("settings-dialog").open;
    await open();
    await type($("settings-grace-name"), "Sol Ring");
    await fire($("settings-dialog"), "click");
    const withTypedName = $("settings-dialog").open;
    await type($("settings-grace-name"), "");
    $("settings-tag-search").checked = true;
    await fire($("settings-tag-search"), "change");
    await fire($("settings-dialog"), "click");
    const withChangedToggle = $("settings-dialog").open;
    return { whenClean, withTypedName, withChangedToggle };
    """)
    assert seen == {"whenClean": False, "withTypedName": True, "withChangedToggle": True}
