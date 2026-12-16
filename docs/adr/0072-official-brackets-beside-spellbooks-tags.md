# 0072: Official brackets beside Spellbook's tags

**Status:** Proposed · **Date:** 2026-12-17 · Amends [ADR 0021](0021-bracket-discrepancy-causes.md) (which
bracket a cause lifts the deck to)

## Context

The Commander Brackets update of 2026-12-14
([announcement](https://magic.wizards.com/en/news/announcements/commander-brackets-beta-update-december-14-2026))
renamed the brackets (Exhibition, Battlecruiser, Clash, High-Power, Unlimited), merged the old brackets 4 and 5
into a new bracket 5 with no restrictions, and made bracket 4 a tier of its own: up to six game changers, at
most three of them from the new "Permanent Fast Mana" list, extra turns and two-card combos allowed, no mass
land denial. Bracket 3 now allows no two-card combo at all (the "before turn six" wording is gone) and no
fast-mana game changer. Tutors are limited nowhere.

Commander Spellbook's `estimate_bracket` (`backend/spellbook/models/variant.py`, read 2026-12-16, last changed
2026-12-11) still tags by the older rules, and its tags' brackets (Ruthless 4+, Powerful 3+ and so on) come
from its syntax guide. A Powerful deck with a two-card combo is therefore bracket 4 now, and a Ruthless deck
with mass land denial bracket 5, though the tag says 3+ and 4+.

## Decision

The causes still mirror Spellbook's rules, so they still explain its tag. Each cause also carries the lowest
official bracket that allows it (`Cause.bracket`): bracket 4 for a two-card combo that wins (Powerful or Core
by Spellbook) or a fast-mana game changer; bracket 5 for more than six game changers, more than three
fast-mana ones, or mass land denial, by card or combo. Every other cause keeps its tag's lowest bracket. The
estimate's lowest bracket (`lowest_bracket`) is the highest of these and the tag's own.

The check's notes, its causes (now ordered by that bracket, highest first), `setBelowEstimate` and
`minimumBracket` go by it, as do the brackets the page and `cmdr bracket` print beside each cause and the
estimate's own brackets wherever they show (`cmdr bracket`, the app's Estimate chip, the preview before a
save); the tag's name still shows beside them. The marks `suggest` and `apply` put on an add follow the same
limits.

The deck view of an unset deck (ADR 0051) and the bracket a combo piece lifts a deck to still go by
Spellbook's tag: the first decides bracket-5-only behaviour that assumes bracket 5 means cEDH, and the second
has no two-card data in Spellbook's combo search. Both wait on the owner.

## Consequences

When Spellbook adopts the new rules, its tags will agree with these brackets and the overrides can go. The
fast-mana list is kept by name in `bracketcheck`, since no data source flags it; a change to the official list
needs it changed too.
