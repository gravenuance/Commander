# 0071: Recency weights in the alike and tagged pools

**Status:** Accepted · **Date:** 2026-12-03 · Amends [ADR 0028](0028-ideas-from-four-sources.md) (the pool rule
of adjacent and tagged ideas); uses the decay of [ADR 0026](0026-one-weighted-share-per-card.md)

## Context

The commander's own decks and lists weigh half as much for every 30 days since they were played or updated
(ADR 0026). The pools of the alike commanders' decks and of a tag's decks did not: every deck inside the
search window counted one, so a card three older decks played beat one the two newest decks played, though a
list from last week says more about what the commanders play now than one from three months ago.

## Decision

- **Same decay, same code.** A pooled deck weighs `weightedshare.deck_weight`, `0.5 ** (age / 30 days)` from
  its `updated_at`, the function the commander's own Archidekt and Moxfield decks use. There is no second
  formula; `meta` imports it from `weightedshare`, which does not import `meta`.
- **Weighted share, plain bars.** For these two pools a card's share is the weight of the decks holding it
  over the weight of all the decks. The bar stays half (`PEER_STAPLE_SHARE`) of that share, and the pool still
  needs at least `MIN_PEER_LISTS` (3) decks, counted plainly. The idea's score is the weighted share, times the
  play-style weight as before.
- **One judge for compiling and re-judging.** `pool_staples` (compiling) and `pool_staple_keys` (the re-judge
  of stored ideas) both take `now` and compute the share the same way, so an idea that was compiled is not
  turned down by the next sync for a different reason.
- **Counts stay honest.** `peer_lists` and the stored `OriginPool` count and total are the plain count of
  decks holding the card. A card can now pass with under half the decks, so the reason says so only then: "in
  4 of 9 recent *X* decks, newer ones counting more". When the plain count is half or more the reason reads
  as before.
- **The pill shows the share the card was judged by.** `OriginPool` also stores the weighted share
  (`weighted` in board.json), and the app's pill shows and sorts by it, so a card that passed at 84% does not
  show 40% and sort below cards it outranks. A board written before this has no weighted share and shows
  the plain one until the idea is proposed again.
- **Not changed.** The commander's own staples, `cmdr meta` (its peer column and its "half the Archidekt decks"
  bar) and `missing_staples` for every other caller keep the plain share; the weighting enters `missing_staples`
  only as an optional list of deck weights.

## Consequences

- Pools of decks that were all updated the same day behave as before, down to the reason text.
- A pool of old decks is judged by its newest ones: a card only the oldest decks play can fall out, and a
  stored idea of it is turned down at the next sync (the usual "no longer makes the cut").
- The weights are not scaled: a pool of old decks has the same shares as that pool alone would, so only the
  mix of ages matters, not how old the whole pool is.
- The Wilson bound of ADR 0026 is still not used for pools; the owner chose the plain half in ADR 0028.
