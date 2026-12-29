"""An opt-in merge queue (#315): reviewed changes are put together, checked once and landed.

A part of `box team` (lib/sbteam.py lists them); the contract between the parts is docs/team-work.md. What it adds to the
folded board: state["merge"]. Stdlib only, runs as the calling user, and never imports sbteam: run() gets a Context."""

TYPES = ()


def fold(state, ev):
    """Apply one event to the board's state."""


def check(state, ev):
    """Why this event may not be added now (asked under the board's lock), or None."""


def arguments(sub, commands):
    """Add this part's commands to argparse's subparsers, and its options to the ones in `commands` (task, claim)."""


def fields(a, ctx):
    """What this part's options add to the event of an ordinary command."""
    return {}


def run(a, ctx):
    """Do the command if it is this part's: its exit code. None: not mine."""
