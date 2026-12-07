"""Can a person power the gaming machine off right now without cutting the relay's own work?

    scripts/mac/winrun.sh --py scripts/mac/lib/poweroff_ok.py

Asks the relay's own busy check (relay/ark_relay/features/busy.py, the one every shutdown
guard asks): prints 「空闲」 and exits 0, or one 「忙：…」 line per reason and exits 1.
Why a hand power-off needs it (2026-10-22, ledger #110): see busy.JUST_OFF_GRACE.
"""
from __future__ import annotations

import sys

from relay_code import DATA, use_relay_code
use_relay_code()

from ark_relay.features import busy  # noqa: E402

if __name__ == "__main__":
    sys.exit(busy.main(DATA / "state", ["--games", "--holds"]))
