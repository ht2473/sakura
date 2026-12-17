"""desktop.core.game_hud — Модуль Game Awareness & Real-Time HUD Tracking для Сакуры."""

from importlib import import_module

from desktop.core.game_hud.types import (
    BarOrientation,
    GameState,
    HudElementConfig,
    HudElementType,
    HudProfile,
    PreprocessMode,
    ReaderType,
)

__all__ = [
    "GameHudDirector",
    "AutoHudMapper",
    "HudTracker",
    "HudProfile",
    "HudElementConfig",
    "GameState",
    "HudElementType",
    "BarOrientation",
    "PreprocessMode",
    "ReaderType",
    "render_debug_frame",
]


# Telemetry and normal agent commands remain available without OpenCV.
_LAZY = {"GameHudDirector": "brain", "render_debug_frame": "debug",
         "AutoHudMapper": "mapper", "HudTracker": "tracker"}


def __getattr__(name):
    if name not in _LAZY:
        raise AttributeError(name)
    value = getattr(import_module("." + _LAZY[name], __name__), name)
    globals()[name] = value
    return value
