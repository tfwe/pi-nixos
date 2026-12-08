"""Local Supermemory: a zero-dependency memory provider plugin.

Registers ``LocalSupermemoryProvider`` (a Hermes ``MemoryProvider``) that talks to a
self-hosted supermemory server (the ``drive-ai-memory`` container) over plain stdlib
HTTP -- no pip SDK, no cloud API. Activate it with ``memory.provider:
local-supermemory`` in the Hermes config; the provider then exposes the native
``supermemory_search`` / ``supermemory_save`` tools and pre-turn recall prefetch.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register(ctx) -> None:
    try:
        from .provider import LocalSupermemoryProvider
    except ModuleNotFoundError as exc:
        if exc.name != "agent.memory_provider":
            raise
        logger.warning(
            "local-supermemory needs a Hermes core with memory providers "
            "(agent.memory_provider); update Hermes. The plugin is inactive until then.")
        return
    ctx.register_memory_provider(LocalSupermemoryProvider())
