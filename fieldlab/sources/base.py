from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable


FrameCallback = Callable[[Path], None]


class FrameSource(ABC):
    """Abstract input source that emits newly captured photo paths."""

    @abstractmethod
    def start(self) -> None:
        """Start listening for incoming photos in a background thread."""

    @abstractmethod
    def stop(self) -> None:
        """Stop listening cleanly."""

    @abstractmethod
    def status_dict(self) -> dict:
        """Return live source connection status for UI/telemetry."""
