"""Headless Anime Games Launcher (AGL) integration for NAS Game Updater.

This package talks to the community ``game-integrations`` catalog and runs
published Luau game integrations through a small pinned headless runner built
from the upstream Anime Games Launcher crates.
"""

from .catalog import (
    DEFAULT_AGL_REGISTRY_URL,
    HOYO_GAMES,
    AglGame,
    fetch_catalog,
    find_agl_game,
    is_hoyo_game,
)
from .engine import AglNasEngine
from .runner import AglLayout, AglRunner, AglRunnerError

__all__ = [
    "DEFAULT_AGL_REGISTRY_URL",
    "HOYO_GAMES",
    "AglGame",
    "AglLayout",
    "AglNasEngine",
    "AglRunner",
    "AglRunnerError",
    "fetch_catalog",
    "find_agl_game",
    "is_hoyo_game",
]
