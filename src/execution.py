"""
Verified Execution Core — structured outcome of grandMA2 commands.

grandMA2 reports command failures inline in the Telnet reply (``Error #66
CANNOT ASSIGN``, ``ERROR #72 : COMMAND NOT EXECUTED``), not as a transport
failure. This module turns a raw Telnet reply into a structured
:class:`ExecutionResult` so multi-command tools can report the console's
actual outcome instead of fabricating success.

Ported from chienchuanw/gma2-mcp@a906bce (``ExecutionResult`` /
``build_result`` shape). The upstream ``detect_error`` is deliberately NOT
ported: its regex is case-sensitive and requires the colon glued to the
number, so it misses the real console formats ``Error #66 CANNOT ASSIGN``
and ``ERROR #72 : COMMAND NOT EXECUTED`` (documented in
:mod:`src.console_feedback`). Detection reuses the fork's
:func:`src.console_feedback.find_console_errors` — the single source of
truth for ``ok``. Tools never set ``ok`` themselves; the central
:func:`src.console_feedback.annotate_tool_result` layer owns that field.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.console_feedback import find_console_errors, strip_ansi

if TYPE_CHECKING:
    from src.telnet_client import GMA2TelnetClient


@dataclass(frozen=True)
class ExecutionResult:
    """Structured outcome of a single grandMA2 command.

    Attributes:
        ok: True when :func:`find_console_errors` found no rejection in the
            reply. Owned by detection, never asserted by callers.
        echo: ANSI-stripped, per-line-rstripped console output.
        error_code: grandMA2 error number (e.g. 66), or None on success or
            when the console rejected without a number (bare phrase).
        error_text: grandMA2 error reason (e.g. "CANNOT ASSIGN"), or None.
            When several errors are present, the first one is reported here;
            the full list comes from ``find_console_errors``.
        raw: the original, unmodified Telnet reply.
    """

    ok: bool
    echo: str
    error_code: int | None
    error_text: str | None
    raw: str

    def summary(self) -> str:
        """A concise, truthful one-line summary for an MCP tool to return."""
        if self.ok:
            return self.echo.strip() or "OK"
        if self.error_code is None:
            return f"Error: {self.error_text}"
        return f"Error #{self.error_code}: {self.error_text}"


def build_result(command: str, raw: str) -> ExecutionResult:
    """Build an :class:`ExecutionResult` from a command and its Telnet reply.

    Pure function (no network) so it is fully unit-testable. Detection is the
    fork's :func:`find_console_errors` (echo-aware, case-insensitive, handles
    the real console formats with or without the colon). The per-line rstrip
    the upstream ``strip_ansi`` used to do lives here, not in the shared
    helper — the fork's ``strip_ansi`` stays a plain sub() (it also strips
    private params like ``\\x1b[?25l``, which the upstream regex misses).
    """
    errors = find_console_errors(raw, command)
    echo = "\n".join(line.rstrip() for line in strip_ansi(raw).split("\n")).strip()
    if not errors:
        return ExecutionResult(
            ok=True, echo=echo, error_code=None, error_text=None, raw=raw
        )
    first = errors[0]
    return ExecutionResult(
        ok=False,
        echo=echo,
        error_code=first.code,
        error_text=first.message,
        raw=raw,
    )


async def send_verified(
    client: "GMA2TelnetClient", command: str, **kwargs
) -> ExecutionResult:
    """Send one command and return its verified, structured result.

    Reuses ``client.send_command_with_response`` unchanged — same read
    strategy, same timeout defaults; ``timeout``, ``delay``,
    ``subsequent_timeout`` and ``until_prompt`` pass through as kwargs —
    then applies :func:`build_result`.
    """
    raw = await client.send_command_with_response(command, **kwargs)
    return build_result(command, raw)


@dataclass(frozen=True)
class SequenceStep:
    """One command of a verified sequence and its structured outcome."""

    command: str
    result: ExecutionResult


@dataclass(frozen=True)
class SequenceResult:
    """Outcome of a verified command sequence, aborted at the first failure.

    ``steps`` holds every command actually sent, in order — including the
    failed one. Commands after the first failure were never sent: a later
    command must not run against whatever selection the failed one left
    behind.
    """

    steps: tuple[SequenceStep, ...]

    @property
    def ok(self) -> bool:
        return all(step.result.ok for step in self.steps)

    @property
    def failed(self) -> SequenceStep | None:
        """The first failed step (there is at most one — the sequence aborts)."""
        return next((s for s in self.steps if not s.result.ok), None)

    @property
    def commands_sent(self) -> list[str]:
        return [s.command for s in self.steps]

    @property
    def last(self) -> SequenceStep | None:
        return self.steps[-1] if self.steps else None


async def run_verified_sequence(
    client: "GMA2TelnetClient", commands: Sequence[str], **kwargs
) -> SequenceResult:
    """Send commands in order, aborting at the first rejected one.

    Each command goes through :func:`send_verified`; as soon as one is
    rejected by the console, the remaining commands are NOT sent and the
    failure is reported through the returned :class:`SequenceResult`.
    """
    steps: list[SequenceStep] = []
    for command in commands:
        result = await send_verified(client, command, **kwargs)
        steps.append(SequenceStep(command=command, result=result))
        if not result.ok:
            break
    return SequenceResult(steps=tuple(steps))
