"""The web front-end: ``zimzilla --web``.

The harness's engine — ``agent.Agent``, ``hunt.run_hunt``, ``pentest``,
``rce``, ``suite``, ``sessions`` — is deliberately free of Textual. This
package is the second front-end over that same engine: an aiohttp server, a
WebSocket protocol, and a single-page client.

Nothing here reimplements a behaviour. Modes, the scope guard, permission
gating, compaction, the findings tracker and the usage ledger all stay in the
modules that already have tests behind them; this layer is transport and
rendering.
"""

from __future__ import annotations

__all__ = ["bus", "harness", "server"]
