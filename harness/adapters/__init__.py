"""Normalized adapters for Google AI Pro toolchain."""

from .antigravity import AntigravityCLIAdapter
from .colab_drive import ColabDriveQueueAdapter
from .gemini_cdp import DeepResearchCDPAdapter, GeminiWebCDPAdapter
from .gemini_cooper import GeminiCooperAdapter
from .mock_adapter import MockToolAdapter
from .notebooklm_mcp import NotebookLMMCPAdapter

__all__ = [
    "AntigravityCLIAdapter",
    "ColabDriveQueueAdapter",
    "DeepResearchCDPAdapter",
    "GeminiWebCDPAdapter",
    "GeminiCooperAdapter",
    "MockToolAdapter",
    "NotebookLMMCPAdapter",
]
