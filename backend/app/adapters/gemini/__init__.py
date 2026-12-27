"""Gemini REST API 可插拔适配器（零硬依赖 · 仅限常规/午夜影视域）。"""
from .client import (
    DEFAULT_GEMINI_BASE_URL,
    DEFAULT_GEMINI_MODEL,
    PRESET_GEMINI_MODELS,
    GeminiApiError,
    GeminiClient,
    reset_gemini_circuit,
)

__all__ = [
    "DEFAULT_GEMINI_BASE_URL",
    "DEFAULT_GEMINI_MODEL",
    "PRESET_GEMINI_MODELS",
    "GeminiApiError",
    "GeminiClient",
    "reset_gemini_circuit",
]
