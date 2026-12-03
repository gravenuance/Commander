# 0070: Isolate the lists holding the grace cards

**Status:** Accepted · **Date:** 2026-12-03 · Amends [ADR 0039](0039-grace-cards-weight-the-lists-like-yours.md)
(grace cards weight the lists like yours); the setting lives in the deck profile of
[ADR 0005](0005-deck-profiles.md)

## Context

A grace card multiplies the weight of the lists holding it, and the product is capped at `MAX_GRACE = 10`
(ADR 0039). That works when the deck's line is a good part of the lists read, and fails for a minority build.
Glarb has 7 Protean Hulk lists among the 147 it reads: even at the cap of x10 they weigh 70 against 140, about
33% of the total, so the percentages still describe the other builds. Naming more grace cards changes
nothing once the cap is reached. The player cannot get the shares of lists built like their deck.

## Options

1. **Raise `MAX_GRACE`.** A list could then outweigh the rest, and a single list could become the whole
   sample; the cap exists to prevent that.
2. **Replace the soft weights by a filter.** ADR 0039 rejected a hard cut as the only mechanism: a missing
   card puts a list out and the sample collapses. It is still the right tool when the soft weight cannot reach
   the deck's line, so it is offered next to the soft weights, not instead of them.
3. **An opt-in isolate setting on top of the soft weights.** The profile says how many grace cards a list must
   hold to count; when too few lists qualify the soft weights stay in force, visibly.

## Decision

Option 3.

- **A separate table, not a key in `[grace]`.** `[grace]` maps a card name to a factor, so any key in it is a
  card name, and Isolate is a real card. The setting is `grace_cards` in its own table:
  ```toml
  [isolate]
  grace_cards = 2    # count only lists holding at least 2 grace cards; off when missing
  ```
  A top-level key was rejected too: in TOML it must sit above the first table header, and the app appends to
  the file's tables rather than rewrite their order.
- **Validation.** A whole number (not a flag, text or fraction) from 1 to the number of grace cards; with no
  grace card the setting is an error, because there is nothing to hold. The profile names the file and the key,
  as for every other key. The Settings dialog checks the same range before it saves, and the bridge refuses a
  payload that is not a whole number or empty.
- **Counted lists.** Both sources, tournament lists and peer decks, are filtered by the same rule: a list counts
  when it holds at least `grace_cards` distinct grace cards (names match by `card_key`, as in ADR 0039). The
  grace factors still multiply the weights of the lists that are kept, and each source's weights are scaled to a
  mean of one afterwards, so the pooling by list counts is unchanged. A source with no kept list drops out of the
  breakdown.
- **A minimum, and a visible fallback.** `MIN_ISOLATED_LISTS = 5`: under five lists one list moves a share by
  20 points or more, and a card is "in 2 of 3 lists" at best. It sits between `meta.MIN_PEER_LISTS` (3) and
  `meta.THIN_LISTS` (10), the minimums the app already uses for a pool; `weightedshare` cannot import `meta`
  (a cycle), and ten would have refused the 7 Hulk lists that raised this. When fewer lists qualify, every list
  counts with the soft weights of ADR 0039, and the fallback is never silent:
  - `ShareTable.isolation` (`minimum`, `matched`, `read`, `applied`, and a `note` when not applied) says what
    happened; it is `None` when the profile does not ask for isolation.
  - `weighted_shares` logs the note as a warning.
  - `cmdr sync` adds it to its warnings for the deck, so the command line shows it.
  - The app's breakdown line carries it ("Counting only lists with 2+ of ...: 9 of 30 lists" when applied, the
    soft line plus the note when not) and the deck view's `grace.isolation` holds the numbers.
- **Everywhere the grace is used.** The deck's percentages and Considering pills, the cut targets and the
  ideas `sync` compiles and re-judges read the setting with the grace cards; the meta breakdown still does not
  (ADR 0039).
- **Edited in the file or in Settings.** The *Grace cards* section of the dialog gets a number box, empty for
  off, saved with the rest on *Save settings*; `save_settings` writes or removes `[isolate] grace_cards`
  while it writes `[grace]` and keeps the comments. A save that shrinks the grace below the setting is
  refused until the setting goes too. `cmdr profile` shows it (and `--json` as `isolate`).

## Consequences

- A minority build gets the shares of lists like its own: the Glarb case with 7 Hulk lists of 147 reads those 7
  (plus whatever else holds the chosen cards), at the price of a small sample. The Kish effective sample size
  and the Wilson bound that decide ideas (ADR 0026) absorb it: fewer lists make every idea harder to pass.
- With no `[isolate]` table nothing changes; the shares and the ideas are exactly those of ADR 0039.
- A deck that isolates but whose grace cards few lists hold keeps working on the soft weights, and says so in
  the app, the sync output and the log instead of showing a thin sample as if it were the intended one.
- The minimum is a constant, not a setting: a player who wants a smaller sample lowers `grace_cards` or names
  more common grace cards.
