"""MCP tools — programmer state. Live read-only view of the programmer.

Tool registers on ``src.server.mcp`` at import.

Background — the 14 déc. 2026 live incident: after ``Fixture 105 + 110`` then
``Preset 6.3``, a ``Store Cue 3 Sequence 3500 /merge /noconfirm`` wrote nothing
(silent no-op) and there was no way to see what the programmer actually held.
This tool closes that gap with the two telnet commands that DO expose programmer
state, both verified live on 3.9.63 (show ``thk 2027 - v2``) on 2026-12-14:

  * ``ListVar``   — system variables, incl. ``$SELECTEDFIXTURESCOUNT``,
    ``$PRESET``, ``$FEATURE``, ``$ATTRIBUTE`` (selection count + active
    encoder context). ``ListVar $VAR`` also echoes the expanded value.
  * ``ListOops``  — the oops/undo stack: a chronological log of programmer
    actions ("Selection Changed", "Changed Programmer", "Clear All Values",
    "Storing Sequ X, Cue Y", "Delete PresetPool ..."). This is the only
    telnet-visible trace of what happened in the programmer. The stack is
    per telnet session (verified 2026-12-14): the MCP server session sees
    the actions made through it, a fresh connection sees none.

What is NOT readable over telnet (verified 2026-12-14 — see LIMITATIONS in the
tool output): selected fixture IDs (count only), active attribute values,
releases. ``Info Fixture <id>`` returns user-info text only; ``list fixture``
returns pool data. No command exposes the programmer's live values.
"""

# ruff: noqa: E501

import json
import re

import src.server as _srv
from src.auth import OAuthScope, require_scope
from src.server import (
    _handle_errors,
    mcp,
)
from src.telnet_client import hold_connection

# ---------------------------------------------------------------------------
# Parsing helpers (pure functions — unit-tested)
# ---------------------------------------------------------------------------

# ListVar reply lines look like: "Global : $SHOWFILE = thk 2027 - v2"
# (same format as src/console_state._parse_listvar_raw, kept local so this
# module stays self-contained and testable).
def parse_listvar(raw: str) -> dict[str, str]:
    """Parse ListVar telnet output: '$Global : $NAME = VALUE' → {'$NAME': 'VALUE'}."""
    variables: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if "=" not in line or line.startswith("["):
            continue
        if " : " in line:
            _, _, line = line.partition(" : ")
            line = line.strip()
        name, _, value = line.partition("=")
        name = name.strip().lstrip("$")
        value = value.strip()
        if name:
            variables[f"${name}"] = value
    return variables


# ListOops reply (live-verified 2026-12-14, v3.9.63):
#   "79 undos on stack:"
#   "   0:24:57s: Storing Sequ 3500 'OUTSIDE',Cue 3 'MOOG SOLO 2' (1 objects)"
# or, when this telnet session has done nothing yet:
#   "No more undos available"
# Timestamps are ELAPSED time since the event (H:MM:SSs), not wall clock —
# they grow uniformly as time passes. The list is ordered oldest → newest.
# The stack is PER TELNET SESSION: a fresh connection sees an empty stack even
# when another session has undos (verified 2026-12-14 — the MCP server session
# kept its 79 events while a probe connection saw none).
_OOPS_HEADER_RE = re.compile(r"(\d+)\s+undo(?:s)?\s+on\s+stack", re.IGNORECASE)
_OOPS_EMPTY_RE = re.compile(r"no more undos available", re.IGNORECASE)
_OOPS_LINE_RE = re.compile(
    r"^((?:\d+:){2}\d+s?)\s*:\s*(.+?)(?:\s*\((\d+)\s+objects?\))?$",
    re.IGNORECASE,
)


def parse_oops(raw: str) -> tuple[int | None, list[dict[str, object]]]:
    """Parse ListOops output → (stack_size, events oldest→newest).

    Each event: {"age": "0:24:57s", "event": "...", "objects": int | None}.
    Lines that do not match (prompts, "Executing :" echo) are skipped.
    "No more undos available" → stack_size 0, no events.
    """
    header = _OOPS_HEADER_RE.search(raw)
    stack_size = int(header.group(1)) if header else None
    if stack_size is None and _OOPS_EMPTY_RE.search(raw):
        stack_size = 0
    events: list[dict[str, object]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        match = _OOPS_LINE_RE.match(line)
        if not match:
            continue
        events.append({
            "age": match.group(1),
            "event": match.group(2).strip(),
            "objects": int(match.group(3)) if match.group(3) is not None else None,
        })
    return stack_size, events


def _parse_int(val: str | None, default: int = 0) -> int:
    try:
        return int((val or "").strip())
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# MCP tool
# ---------------------------------------------------------------------------

# Number of recent oops events included in the default (non-verbose) output.
_RECENT_EVENTS_LIMIT = 15

# What telnet cannot tell you about the programmer (live-verified 2026-12-14).
_LIMITATIONS = [
    "Selected fixture IDs are NOT readable over telnet — only the count "
    "($SELECTEDFIXTURESCOUNT). To inspect a selection, re-select it in a "
    "macro or read the console UI.",
    "Active attribute VALUES are NOT readable — no telnet command exposes the "
    "programmer's live values (Info returns user-info text only; List returns "
    "pool data). Use oops events to infer what changed.",
    "Releases are NOT readable directly — infer them from oops events "
    "('Clear All Values', 'Changed Programmer').",
    "Active World/Filter/MAtricks state is not in ListVar — for that context "
    "(snapshot-based), use detect_programmer_contamination().",
    "The oops stack is PER TELNET SESSION: this tool (running in the MCP "
    "server) only sees actions performed through the server's session — "
    "exactly the ones made by earlier tool calls. Actions done on the "
    "physical console or another session are invisible here.",
]


@mcp.tool()
@require_scope(OAuthScope.STATE_READ)
@_handle_errors
async def get_programmer_state(verbose: bool = False) -> str:
    """
    Live read-only view of the grandMA2 programmer (SAFE_READ).

    Sends two SAFE_READ commands on one held connection:

    - ``ListVar``  — selection count ($SELECTEDFIXTURESCOUNT), active encoder
      context ($PRESET / $FEATURE / $ATTRIBUTE), selected executor, show/user.
    - ``ListOops`` — the oops/undo stack: a chronological log of programmer
      actions ("Selection Changed", "Changed Programmer", "Clear All Values",
      "Storing Sequ X, Cue Y", ...). Oldest→newest on the console; returned
      here newest-first. Ages are elapsed time since the event (H:MM:SSs).
      The stack is PER TELNET SESSION — this tool sees the actions made
      through the MCP server's session (i.e. earlier tool calls), not those
      done on the physical console.

    Use it to diagnose silent no-ops: e.g. after ``Fixture 105 + 110`` +
    ``Preset 6.3``, a ``Store Cue ... /merge`` that wrote nothing — check
    ``selected_fixture_count`` (0 means the selection was lost) and the oops
    events (a missing "Storing" entry means the store never fired).

    LIMITATIONS (live-verified 2026-12-14, v3.9.63): selected fixture IDs,
    active attribute values and releases are NOT readable over telnet — only
    the count, the encoder context and the oops history are. See the
    ``limitations`` field in the output.

    Args:
        verbose: When True, include all parsed system variables, the full
            oops event list, and the raw console responses.

    Returns:
        str: JSON with programmer, context, recent_programmer_events,
            oops_stack_size, diagnosis, limitations, risk_tier.

    Examples:
        - Quick check: get_programmer_state()
        - Full dump for debugging: get_programmer_state(verbose=True)
    """
    client = await _srv.get_client()

    async with hold_connection(client):
        listvar_raw = await client.send_command_with_response("ListVar")
        oops_raw = ""
        warnings: list[str] = []
        try:
            oops_raw = await client.send_command_with_response("ListOops")
        except Exception as exc:  # degrade gracefully — ListVar data still valid
            warnings.append(f"ListOops failed: {exc}")

    variables = parse_listvar(listvar_raw)
    g = variables.get

    selected_count = _parse_int(g("$SELECTEDFIXTURESCOUNT"))
    stack_size, events = parse_oops(oops_raw) if oops_raw else (None, [])
    newest_first = events[::-1]

    diagnosis: list[str] = []
    if selected_count == 0:
        diagnosis.append(
            "No fixtures selected — a Store/preset recall right now would be "
            "a no-op."
        )
    for event in newest_first:
        if event["event"].lower().startswith("storing"):
            diagnosis.append(
                f"Last store event: {event['event']} ({event['age']} ago)."
            )
            break

    result: dict[str, object] = {
        "programmer": {
            "selected_fixture_count": selected_count,
            "active_preset_type": g("$PRESET", ""),
            "active_feature": g("$FEATURE", ""),
            "active_attribute": g("$ATTRIBUTE", ""),
            "selected_exec": g("$SELECTEDEXEC", ""),
            "selected_exec_cue": g("$SELECTEDEXECCUE", ""),
        },
        "context": {
            "showfile": g("$SHOWFILE", ""),
            "user": g("$USER", ""),
            "userrights": g("$USERRIGHTS", ""),
            "version": g("$VERSION", ""),
            "fader_page": _parse_int(g("$FADERPAGE"), 1),
            "userprofile": g("$USERPROFILE", ""),
        },
        "recent_programmer_events": newest_first[:_RECENT_EVENTS_LIMIT],
        "oops_stack_size": stack_size,
        "diagnosis": diagnosis,
        "limitations": _LIMITATIONS,
        "risk_tier": "SAFE_READ",
    }

    if warnings:
        result["warnings"] = warnings

    if verbose:
        result["all_variables"] = variables
        result["oops_events_all"] = newest_first
        result["raw_responses"] = {
            "ListVar": listvar_raw,
            "ListOops": oops_raw,
        }

    return json.dumps(result, indent=2)
