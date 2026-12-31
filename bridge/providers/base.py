"""Contract for optional stream sources. PCM is signed 16-bit stereo at 48 kHz."""
from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import Any


class StreamProvider(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        """Stable provider identifier."""

    @property
    @abstractmethod
    def capabilities(self) -> frozenset[str]:
        """Supported features such as metadata, cover, and pcm."""

    @abstractmethod
    def fetch_metadata(self) -> dict[str, Any]:
        """Return current track or station metadata."""

    @abstractmethod
    def fetch_cover(self) -> bytes | None:
        """Return cover image bytes, or None when unavailable."""

    @abstractmethod
    def stream_pcm_48k(self) -> Iterator[bytes]:
        """Yield signed 16-bit little-endian stereo PCM at 48 kHz."""

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """Return source health and diagnostic status."""
