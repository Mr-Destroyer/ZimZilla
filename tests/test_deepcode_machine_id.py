"""Regression tests for DeepAI Code's machine-id resolution.

The switch path (/zim-zimthegoat) hard-failed on hosts with no
/etc/machine-id (Android, some containers) because load_machine_id()
returned None and the command refused to proceed even with a valid api key.
load_machine_id() now always returns a value: a system id when present,
else a persistent per-install fallback under the ZimZilla home, else a
constant — so the X-DeepAI-Code-Machine header is always sent.

Run:  python tests/test_deepcode_machine_id.py   (from an activated venv)
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from zimzilla import deepcode as D  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


def test_load_machine_id_always_returns_a_value() -> None:
    """The header must never be absent — the switch must not hard-fail."""
    mid = D.load_machine_id()
    check("machine id: always returns a value", mid is not None and mid != "",
          repr(mid))
    check("machine id: is a hex digest", len(mid) == 64 and all(
        c in "0123456789abcdef" for c in mid), repr(mid))


def test_load_machine_id_is_stable() -> None:
    """Same value across calls — the header must not rotate per request."""
    a = D.load_machine_id()
    b = D.load_machine_id()
    check("machine id: stable across calls", a == b, f"{a!r} vs {b!r}")


def test_machine_id_fallback_path_is_under_home() -> None:
    check("fallback path: under ZIMZILLA_HOME",
          str(D.MACHINE_ID_FALLBACK).startswith(str(D.ZIMZILLA_HOME)),
          str(D.MACHINE_ID_FALLBACK))


def test_env_machine_id_wins() -> None:
    import os
    os.environ["DEEPAI_MACHINE_ID"] = "forced-env-id"
    try:
        mid = D.load_machine_id()
        # The env value is returned directly, not hashed.
        check("machine id: env var wins", mid == "forced-env-id", repr(mid))
    finally:
        del os.environ["DEEPAI_MACHINE_ID"]


def main() -> int:
    test_load_machine_id_always_returns_a_value()
    test_load_machine_id_is_stable()
    test_machine_id_fallback_path_is_under_home()
    test_env_machine_id_wins()

    failed = [n for n, ok, _ in RESULTS if not ok]
    print()
    if failed:
        print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} passed — FAILED: "
              + ", ".join(failed))
        return 1
    print(f"{len(RESULTS)}/{len(RESULTS)} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
