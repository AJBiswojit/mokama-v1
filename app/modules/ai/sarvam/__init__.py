"""Offline-tested Sarvam HTTP adapters (Prompt 19, Batch 19B).

Speech-to-text (Saaras v4), text-to-speech (Bulbul v3) and the language model (Sarvam-105B). The
adapters are production-capable but are exercised only through injected transports and synthetic
credentials. No real inference is authorised, and nothing in this package selects a model
automatically.
"""
