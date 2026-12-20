# 0073: Finding lists that share a deck's grace cards

**Status:** Accepted · **Date:** 2026-12-19 · Amends ADRs 0039, 0047, 0050 and 0070.

## Context

Popular lists can obscure a minority build. One ×10 card used to exhaust the whole list's allowance,
giving a list with one match the same bonus as one with four. Isolation helps only when enough lists
qualify. Peer search results give us the title before we open the list. TopDeck supplies entire events.

## Options

- Raising weights alone is cheap but cannot bring in missing lists.
- Expanding every search would spend more requests even for well represented decks and change Meta.
- A second pass for sparse builds preserves the ordinary comparison and limits the extra work.

## Decision

Use the second pass for shares, cuts and ideas. Multiply the factors up to ten per distinct match,
with a ceiling of forty. Count matches at the isolation minimum, otherwise two or the sole grace card.
Below ten matches, double the window up to 180 days. Add verified matches before applying isolation.
Keep the five-list fallback. Show the search totals separately from the counted sample.

Read missing TopDeck weeks back from the edge of coverage. Save each contiguous extension so a retry
can resume. Keep at most 180 days of history on subsequent refreshes. The normal window still controls
the field and the Meta report. Check every eligible tournament entry before capping the matching results.

Each peer site can spend two more pages per bracket and up to ten extra reads, bounded by the configured
deck limit. Use the existing clients and pacing. Rank titles by how many card names share a word of at
least four characters, then by views. Verify commander and card names after reading. Exclude ordinary
decks and count cross-posts once. No grace names go to a service.

## Consequences

Initial discovery takes longer. Sparse samples still depend on which decks appear in the bounded pages.
Supplemental answers have separate cache keys. An offline view can reuse them, and a settings change
can invalidate them without changing the general Meta cache. A failed refresh can use stale answers
and flags the incomplete search. The displayed percentages describe the selected sample.
