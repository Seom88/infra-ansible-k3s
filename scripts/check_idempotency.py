#!/usr/bin/env python3
"""Evaluate an ansible-playbook run for idempotency drift.

The script reads a captured ansible-playbook log and sums ``changed``,
``failed`` and ``unreachable`` over every host line in every ``PLAY RECAP``
block. A second ``site.yml`` run with ``changed > 0`` means at least one task
is not idempotent.

Exit codes:
    0  no drift/failure (or drift/failure in warn-only mode)
    1  drift (``changed > 0``) or a failed/unreachable host in strict mode
       (``--strict`` or ``IDEMPOTENCY_STRICT=true``)
    2  no PLAY RECAP host lines were found (the run did not complete, the
       log is missing/empty, or the log path cannot be read)

Warnings/errors are printed as GitHub Actions annotations so they surface on
the workflow summary, while the log path is included for debugging.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

RECAP_LINE = re.compile(r"^\s*(?P<host>\S+)\s*:\s*(?P<metrics>.*)$")
METRIC = re.compile(r"\b(?P<key>ok|changed|unreachable|failed|skipped|rescued|ignored)=(?P<value>\d+)\b")
REQUIRED_METRICS = {"ok", "changed", "unreachable", "failed"}
TRUTHY = {"1", "true", "yes", "on"}


@dataclass
class Recap:
    """Aggregated counters from every host line in the captured log."""

    ok: int = 0
    changed: int = 0
    failed: int = 0
    unreachable: int = 0
    host_lines: int = 0

    def add(self, metrics: dict[str, int]) -> None:
        self.ok += metrics["ok"]
        self.changed += metrics["changed"]
        self.failed += metrics["failed"]
        self.unreachable += metrics["unreachable"]
        self.host_lines += 1

    def summary(self) -> str:
        return (
            f"changed={self.changed} failed={self.failed} "
            f"unreachable={self.unreachable}"
        )


def parse_recap(text: str) -> Recap:
    """Sum the recap counters from every host line in *text*.

    ansible-playbook emits one ``PLAY RECAP`` block per play/re-run in the log.
    Every block is scanned, so callers can pass a log containing more than one
    recap without the counters being overwritten.
    """
    recap = Recap()
    for line in text.splitlines():
        match = RECAP_LINE.match(line)
        if not match:
            continue

        metrics = {
            metric["key"]: int(metric["value"])
            for metric in METRIC.finditer(match.group("metrics"))
        }
        # A host recap line always carries all four core counters. This guard
        # ignores unrelated log lines that happen to contain key=value pairs.
        if not REQUIRED_METRICS.issubset(metrics):
            continue

        recap.add(metrics)

    return recap


def strict_enabled(value: str | None) -> bool:
    """Accept the common truthy spellings used by workflow variables."""
    return (value or "").strip().lower() in TRUTHY


def _read_log(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    return Path(path).read_text(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "log",
        nargs="?",
        default="-",
        help="ansible-playbook log file, or '-' to read stdin (default: stdin)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 when changed > 0 or failed/unreachable > 0 (also enabled by IDEMPOTENCY_STRICT=true)",
    )
    args = parser.parse_args(argv)

    strict = args.strict or strict_enabled(os.environ.get("IDEMPOTENCY_STRICT"))
    try:
        recap = parse_recap(_read_log(args.log))
    except OSError as exc:
        print(
            f"::error file={args.log}::Could not read the second-run log "
            f"({exc.strerror or exc}); treating it as an incomplete run.",
        )
        return 2

    if recap.host_lines == 0:
        print(
            f"::error file={args.log}::No PLAY RECAP host lines found in the log; "
            "the run did not complete or the log is truncated.",
        )
        return 2

    print(f"Idempotency recap: {recap.summary()} across {recap.host_lines} host line(s)")

    has_failure = recap.failed > 0 or recap.unreachable > 0

    if has_failure:
        level = "error" if strict else "warning"
        print(
            f"::{level} file={args.log}::Second run reported "
            f"failed={recap.failed} unreachable={recap.unreachable}; "
            "check the ansible output."
        )
        if strict:
            return 1

    if recap.changed == 0:
        if has_failure:
            return 0
        print("Idempotency OK: the second run reported no changed tasks.")
        return 0

    level = "error" if strict else "warning"
    print(
        f"::{level} file={args.log}::Idempotency drift: the second run changed "
        f"{recap.changed} task(s) ({recap.summary()}). Log: {args.log}"
    )
    return 1 if strict else 0


if __name__ == "__main__":
    sys.exit(main())
