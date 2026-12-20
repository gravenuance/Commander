# 0074. Choosing ideas for a strategy

**Status:** Accepted · **Date:** 2026-12-20 · Amends ADRs 0026, 0028, 0070 and 0073.

## Context

Grace discovery can find a minority strategy while the full sample still favours general staples.
In a replay of a deck using Protean Hulk, discovery alone left every open suggestion unchanged.

## Options

- Require an explicit minimum. This also changes deck percentages and cut targets.
- Use the matching lists for ideas. A staple played everywhere can still outrank a strategy card.
- Use the matching lists for ideas and compare each card with the other lists when ordering them.

## Decision

Use the third option. Apply the discovery minimum automatically to Considering. An explicit minimum
also applies to deck percentages and cuts. Keep the existing weighting and confidence test within
the selected group. Below five matches, warn and fall back to the full weighted sample.

For ranking, subtract the fraction of other lists playing the card from the fraction of matching
lists playing it. Use raw counts so the comparison can be checked in the breakdown. Keep the budget
preference. When every list matches, there is no comparison and the usual share ordering applies.

## Consequences

Considering and the deck grid can show different percentages. The breakdown identifies the sample.
Alike and tagged decks cannot independently qualify an idea during isolation. Sync and profile saves
recheck automatic ideas against the selected group. User choices retain their existing protections.
