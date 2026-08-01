"""Otto — a multi-agent AI marketing assistant for the terminal."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _version

try:
    __version__ = _version("otto-marketing")
except PackageNotFoundError:  # pragma: no cover — running from a source tree
    __version__ = "0.0.0.dev0"

__all__ = ["__version__"]
