"""Pure-Python contract fixture test for the D-06 WhatsApp read-only guard.

Mirrors the fail-closed ``armReadOnlyGuard`` contract that the
whatsapp-spike-listener flake ``checks.default`` will enforce (Issue #36,
ADR D-06). No live Pi directory, no real session data, no network access:
this is a reference fixture whose behaviour PR B's flake check must match.
Runs cleanly under both ``pytest`` and ``python3 -m unittest``.
"""

from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any

OUTBOUND_METHODS = (
    "sendMessage",
    "relayMessage",
    "sendPresenceUpdate",
    "sendReceipt",
    "groupCreate",
)

VALID_ENV: dict[str, str] = {
    "WHATSAPP_READ_ONLY": "1",
    "ARM_READ_ONLY_GUARD": "1",
}


def _stub_socket() -> dict[str, Any]:
    """Reference in-memory stand-in for a Baileys socket.

    Outbound stubs record invocation attempts in ``outbound_calls`` so tests
    can prove the guard blocks before the underlying stub is ever reached.
    """
    calls: list[str] = []

    def _stub_outbound(name: str) -> Any:
        def _invoke(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return {"blocked": name}

        return _invoke

    sock: dict[str, Any] = {"outbound_calls": calls}
    for method in OUTBOUND_METHODS:
        sock[method] = _stub_outbound(method)

    def ev_on(event: str, handler: Any = None) -> dict[str, Any]:
        return {"registered": event, "handler": handler}

    def ev_off(event: str) -> dict[str, Any]:
        return {"removed": event}

    sock["ev_on"] = ev_on
    sock["ev_off"] = ev_off
    return sock


def arm_read_only_guard(sock: dict[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    """Fail-closed D-06 read-only guard reference fixture.

    Raises ``RuntimeError`` immediately unless BOTH env invariants are
    present and set to ``"1"``. When armed, every method in
    ``OUTBOUND_METHODS`` is wrapped so invoking it raises ``PermissionError``;
    read-only listeners/handlers remain callable and unwrapped.
    """
    if env.get("WHATSAPP_READ_ONLY") != "1" or env.get("ARM_READ_ONLY_GUARD") != "1":
        raise RuntimeError(
            "D-06 read-only guard: refusing to arm without "
            "WHATSAPP_READ_ONLY=1 and ARM_READ_ONLY_GUARD=1"
        )
    guarded = dict(sock)
    for method in OUTBOUND_METHODS:

        def _blocked(*args: Any, _name: str = method, **kwargs: Any) -> Any:
            raise PermissionError("D-06 read-only guard: outbound WhatsApp send blocked")

        guarded[method] = _blocked
    return guarded


class WhatsappReadOnlyGuardTest(unittest.TestCase):
    """Issue #36: armReadOnlyGuard fail-closed contract (fixture mode)."""

    def test_fail_closed_when_env_invariants_missing_or_zero(self) -> None:
        cases: list[tuple[str, dict[str, str]]] = []
        for key in ("WHATSAPP_READ_ONLY", "ARM_READ_ONLY_GUARD"):
            for bad in ("0", ""):
                env = dict(VALID_ENV)
                env[key] = bad
                cases.append((f"{key}_zero_or_empty_{bad!r}", env))
            missing = dict(VALID_ENV)
            del missing[key]
            cases.append((f"{key}_missing", missing))
        cases.append(("both_missing", {}))

        for case_name, env in cases:
            with self.subTest(case=case_name), self.assertRaises(RuntimeError):
                arm_read_only_guard(_stub_socket(), env)

    def test_outbound_methods_blocked_fail_closed(self) -> None:
        sock = _stub_socket()
        guarded = arm_read_only_guard(sock, VALID_ENV)
        for method in OUTBOUND_METHODS:
            with self.subTest(method=method):
                with self.assertRaises(PermissionError) as ctx:
                    guarded[method]({"chat": "fixture"})
                self.assertIn(
                    "D-06 read-only guard: outbound WhatsApp send blocked",
                    str(ctx.exception),
                )
        # The guard blocks before the underlying stub is ever invoked.
        self.assertEqual(sock["outbound_calls"], [])

    def test_read_only_event_handler_preserved(self) -> None:
        sock = _stub_socket()
        guarded = arm_read_only_guard(sock, VALID_ENV)
        # Non-outbound methods remain callable and unwrapped.
        self.assertIs(guarded["ev_on"], sock["ev_on"])
        self.assertIs(guarded["ev_off"], sock["ev_off"])
        registered = guarded["ev_on"]("messages.upsert", lambda msg: msg["id"])
        self.assertEqual(registered["registered"], "messages.upsert")
        self.assertEqual(registered["handler"]({"id": "m1"}), "m1")
        self.assertEqual(guarded["ev_off"]("messages.upsert")["removed"], "messages.upsert")


if __name__ == "__main__":
    unittest.main()
