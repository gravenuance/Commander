"use strict";

// Every DOM node is built with textContent, never innerHTML: board text comes from people and Claude.
//
// Shared by the page scripts: the open deck's state and the helpers every area uses.
const SEARCH_DELAY_MS = 150;
const STATUS_MS = 6000;
// A deck's brackets are its effective ones (ADR 0051): the bracket set on Archidekt, else its estimate's lowest.
// Decks at these read the commander's tournament lists, so they have a Meta panel.
const META_BRACKETS = [4, 5];
// The bracket whose tournament lists are cEDH: its mana base follows them, not Karsten's numbers.
const CEDH_BRACKET = 5;
// Grace cards a tooltip names before counting the rest.
const GRACE_TIP_CARDS = 2;

const state = {
  decks: [],
  current: null,
  view: null,
  stamps: {},
  metaStamp: null,
  previewsStamp: null,
  tiles: new Map(),
  groups: new Map(),
  gridCards: new Map(),
  collapsed: new Set(),
  tagsKey: null,
  leaningsKey: null,
  activityKey: null,
  selected: null,
  hovered: null,
  busy: false,
};

const $ = (id) => document.getElementById(id);

// Closes a modal <dialog> on a click outside its box (its backdrop), unless `canClose` says not to
// (running work or unsaved input).
function closeOnBackdrop(dialog, canClose = () => true) {
  dialog.addEventListener("click", (event) => {
    if (event.target !== dialog || !canClose()) return;
    const rect = dialog.getBoundingClientRect();
    const hasBox = rect.width > 0 && rect.height > 0;
    const inside = hasBox
      && event.clientX >= rect.left && event.clientX <= rect.right
      && event.clientY >= rect.top && event.clientY <= rect.bottom;
    if (!inside) dialog.close();
  });
}

// Moves a node only when it is out of place, so focus inside an unchanged node survives a refresh.
function place(list, node, index) {
  if (list.children[index] !== node) list.insertBefore(node, list.children[index] || null);
}

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children) if (child) node.append(child);
  return node;
}

const SVG_NS = "http://www.w3.org/2000/svg";

// The square holding a chevron that turns over while the [aria-expanded="true"] element around it is open;
// the one disclosure marker of the group rows, side panels and meta sections (app.css, .knob).
function knob() {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 14 14");
  const path = document.createElementNS(SVG_NS, "path");
  path.setAttribute("d", "M3 5.5l4 4 4-4");
  svg.append(path);
  return el("span", { class: "knob", "aria-hidden": "true" }, svg);
}

async function api(name, ...args) {
  return checkAnswer(await window.pywebview.api[name](...args));
}

// Returns a bridge answer, or shows its refusal and throws it. A caller that may drop a stale answer checks it
// first, so a refusal nobody wants is not shown.
function checkAnswer(answer) {
  if (answer && answer.error) {
    showStatus(answer.error, true);
    const refusal = new Error(answer.error);
    // The status line shows it and the app's log has it, so it is not a page error.
    refusal.fromBridge = true;
    refusal.signInRequired = Boolean(answer.signInRequired);
    throw refusal;
  }
  return answer;
}

// Errors the page's scripts raise go to the app's log, each distinct one once and a few per session, so a
// tester's log shows what broke. A failing report is dropped: reporting must never raise another error.
const MAX_PAGE_ERRORS = 20;
const pageErrorsSent = new Set();
function reportPageError(message, source, line, stack) {
  const bridge = window.pywebview && window.pywebview.api;
  const key = `${message}|${source}|${line}`;
  if (!bridge || pageErrorsSent.has(key) || pageErrorsSent.size >= MAX_PAGE_ERRORS) return;
  pageErrorsSent.add(key);
  try {
    const sent = bridge.log_page_error(String(message), String(source || ""), Number(line) || 0, String(stack || ""));
    if (sent && sent.catch) sent.catch(() => {});
  } catch { /* nothing more can be done when the bridge itself fails */ }
}
// For a catch that leaves a bridge error to the status line: any other error is a bug in a script, so it goes
// to the app's log instead of vanishing.
function noteFailure(error) {
  if (error && error.fromBridge) return;
  reportPageError(error instanceof Error ? error.message : String(error), "caught", 0, error && error.stack);
}
window.addEventListener("error", (event) => {
  reportPageError(event.message, event.filename, event.lineno, event.error && event.error.stack);
});
window.addEventListener("unhandledrejection", (event) => {
  const reason = event.reason;
  if (reason && reason.fromBridge) return;
  reportPageError(reason instanceof Error ? reason.message : String(reason), "unhandledrejection", 0, reason && reason.stack);
});

// Disables the controls while work runs, so a second click or Enter cannot send a second request.
async function whileBusy(controls, work) {
  if (controls.some((control) => control.disabled)) return;
  const focused = controls.find((control) => control === document.activeElement);
  for (const control of controls) {
    control.disabled = true;
    control.setAttribute("aria-busy", "true");
  }
  try {
    await work();
  } finally {
    for (const control of controls) {
      control.disabled = false;
      control.removeAttribute("aria-busy");
    }
    const lost = !document.activeElement || document.activeElement === document.body;
    if (focused?.isConnected && lost) focused.focus();
  }
}

// Confirmations fade after ms; errors stay, announced at once, until dismissed.
let statusTimer = 0;
function showStatus(text, error = false, ms = STATUS_MS) {
  const box = $("status");
  const line = $("status-text");
  line.setAttribute("aria-live", error ? "assertive" : "polite");
  line.textContent = text;
  box.classList.toggle("error", error);
  box.hidden = false;
  clearTimeout(statusTimer);
  if (!error) statusTimer = setTimeout(hideStatus, ms);
}

function hideStatus() {
  clearTimeout(statusTimer);
  $("status").hidden = true;
}

// Release days are calendar dates, so they are shown as written, never shifted by the viewer's time zone.
const OUT_DATE = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
const outLabel = (day) => `Out ${OUT_DATE.format(new Date(`${day}T00:00:00Z`))}`;

const times = (copies, name) => (copies > 1 ? `${copies} × ${name}` : name);
const euro = (cents) => (cents === null || cents === undefined ? "" : `€${(cents / 100).toFixed(2)}`);
const pct = (share) => `${Math.round(share * 100)}%`;

// How the deck's grace cards (profile.toml [grace]) weigh the shares; "" when it has none. A tooltip passes
// a limit, which names that many cards and counts the rest.
function graceLine(grace, limit = Infinity) {
  if (!grace || !grace.cards.length) return "";
  const named = grace.cards.slice(0, limit).map((c) => `${c.name} ×${c.factor}`).join(", ");
  const rest = grace.cards.length - limit;
  const names = rest > 0 ? `${named} +${rest} more` : named;
  const isolation = grace.isolation;
  const weighted = `Weighted toward lists with ${names}: ${grace.holding} of ${grace.lists} ${grace.holding === 1 ? "holds" : "hold"} one`;
  const line = isolation?.applied
    ? `Counting only lists with ${isolation.minimum}+ of ${names}: ${isolation.matched} of ${isolation.read} lists`
    : weighted + (isolation ? ` (${isolation.note})` : "");
  return [line, discoveryLine(grace)].filter(Boolean).join(" · ");
}

function ideaSampleLine(grace) {
  const sample = grace?.isolation;
  if (!sample) return grace?.cards?.length && !grace.lists ? "No lists yet. Sync to find matching lists." : "";
  if (sample.applied) return `Considering uses ${sample.matched} of ${sample.read} lists with ${sample.minimum}+ grace cards.`;
  const matches = sample.matched === 1 ? "1 match" : `${sample.matched} matches`;
  const lists = sample.read === 1 ? "1 weighted list" : `all ${sample.read} weighted lists`;
  return `Only ${matches}. Considering uses ${lists}.`;
}

function discoveryLine(grace) {
  const discovery = grace?.discovery;
  if (!discovery) return "";
  const found = `${discovery.matched} ${discovery.matched === 1 ? "list" : "lists"}`;
  const counted = `${grace.lists} ${grace.lists === 1 ? "list" : "lists"}`;
  return [
    `Found ${found} with ${discovery.minimum}+ grace cards in ${discovery.windowDays} days`,
    discovery.added ? `${discovery.added} added` : "",
    `${counted} counted`,
    discovery.incomplete ? "Search incomplete" : "",
  ].filter(Boolean).join(" · ");
}

// A panel that loads an answer for the open deck and draws it. `load()` drops an answer that arrives after
// the deck changed or a newer request was sent; `render(deck, answer)` skips one the panel already shows. The renderer is called with
// (deck, answer, fresh), fresh meaning this deck was not on show before. `wanted` says when a request is
// worth sending; `keyOf` decides which answers count as the same.
function panel(loader, renderer, { wanted = () => true, keyOf = JSON.stringify } = {}) {
  const shown = { deck: null, key: null };
  function render(deck, answer) {
    const key = keyOf(answer);
    if (shown.deck === deck && shown.key === key) return;
    const fresh = shown.deck !== deck;
    shown.deck = deck;
    shown.key = key;
    renderer(deck, answer, fresh);
  }
  let sent = 0;
  async function load() {
    if (state.current === null || !wanted()) return;
    const deck = state.current;
    const mine = ++sent;
    try {
      const answer = await loader(deck);
      if (deck === state.current && mine === sent) render(deck, answer);
    } catch (error) { noteFailure(error); }
  }
  // Drops what is shown, so the next answer draws even for the deck that was on show.
  function forget() {
    shown.deck = null;
    shown.key = null;
  }
  return { load, render, forget };
}

// A text box that offers matches as you type, as an ARIA combobox over a listbox: arrows move through the
// matches, Enter takes the highlighted one or the typed text, Escape closes the list. `find(text)` answers
// [{ label, value, hint? }] and `pick(value)` takes the choice. An answer that a newer keystroke has
// superseded, or that arrives after the box lost focus, is dropped.
function combobox(input, list, find, pick) {
  let timer = 0;
  let sent = 0;
  let items = [];
  let active = -1;
  const close = () => {
    items = [];
    active = -1;
    list.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  };
  const mark = (index) => {
    active = index;
    [...list.children].forEach((item, i) => item.setAttribute("aria-selected", String(i === index)));
    input.setAttribute("aria-activedescendant", list.children[index].id);
    list.children[index].scrollIntoView({ block: "nearest" });
  };
  input.addEventListener("input", () => {
    clearTimeout(timer);
    const mine = ++sent;
    timer = setTimeout(async () => {
      let found = [];
      try { found = await find(input.value); } catch (error) { noteFailure(error); }
      if (mine !== sent) return;
      if (document.activeElement !== input) { close(); return; }
      items = found;
      active = -1;
      input.removeAttribute("aria-activedescendant");
      list.replaceChildren(...items.map((item, index) => el("li", {
        role: "option", id: `${list.id}-option-${index}`, "aria-selected": "false",
        onmousedown: (event) => { event.preventDefault(); close(); pick(item.value); },
      }, el("span", { text: item.label }), item.hint ? el("span", { class: "type", text: item.hint }) : null)));
      list.hidden = items.length === 0;
      input.setAttribute("aria-expanded", String(!list.hidden));
    }, SEARCH_DELAY_MS);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" && items.length) { event.preventDefault(); mark((active + 1) % items.length); }
    else if (event.key === "ArrowUp" && items.length) { event.preventDefault(); mark((active - 1 + items.length) % items.length); }
    else if (event.key === "Enter") {
      event.preventDefault();
      const value = active >= 0 ? items[active].value : input.value.trim();
      sent++;
      close();
      if (value) pick(value);
    } else if (event.key === "Escape" && !list.hidden) { event.preventDefault(); event.stopPropagation(); close(); }
  });
  input.addEventListener("blur", () => setTimeout(close, 150));
}
