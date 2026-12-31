"""The fog-of-war rule for everything the co-pilot shows.

The co-pilot helps a person who is playing the game themselves, so by
default it shows only what that player has revealed or can currently see.

``FULL_KNOWLEDGE`` is the one switch for a later "gloves off" mode in which
the co-pilot may use everything the game knows. It is off, nothing sets it,
and there is deliberately no environment variable for it yet: turning it on
is a product decision, not a debugging aid. Code that filters by fog asks
``full_knowledge()`` and passes the answer down to the Lua builders, so
this file is the only place to change.

What "revealed" allows is taken from the game's own UI: it shows the banner
of any city on a revealed plot and reports the current owner of any revealed
plot, so the mini-map does the same and no more (see
``queries.build_map_query``).

Today only the mini-map query honours the switch. The threat scan and the
turn checks are fog-correct by construction and have no full-knowledge
variant.
"""

from __future__ import annotations

FULL_KNOWLEDGE = False


def full_knowledge() -> bool:
    """True when the co-pilot may show what the player has not seen."""
    return FULL_KNOWLEDGE
