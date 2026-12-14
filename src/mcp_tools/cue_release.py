"""MCP tools — cue release. New module; registers on ``src.server.mcp`` at import.

Implements the cue-release pattern validated live on grandMA2 v3.9
("thk 2027 - v2", 14 Dec 2026): select the fixtures, put the attributes in
release, store the cue once — the console then writes ``<Value>Release</Value>``
for every released attribute of every selected fixture in that cue.

Known console traps handled here (all verified 14 Dec 2026):
    - ``Fixture 61.2 Thru 72.2`` → ``Error #19: ILLEGAL RANGE``. Sub-fixture
      ranges must be expanded to the explicit ``61.2 + 62.2 + ...`` form —
      see :func:`expand_subfixture_range`.
    - ``Store Cue <N> Sequence <S>`` targets the sequence directly; no
      executor selection needed.
    - Multiple ``Release Attribute`` commands accumulate in the programmer;
      one ``Store Cue`` then writes them all.
"""

# ruff: noqa: E501

import json
import os
import xml.etree.ElementTree as ET

import src.server as _srv
from src.auth import OAuthScope, require_scope
from src.commands import (
    clear_all as build_clear_all,
    export_object as build_export_object,
)
from src.execution import run_verified_sequence
from src.mcp_tools.cue_values import parse_cue_ref
from src.mcp_tools.file_bridge import read_console_file, remove_console_file
from src.mcp_tools.import_export import _GMA2_DATA_ROOT
from src.mcp_tools.macro_xml import type_folder
from src.server import (
    _handle_errors,
    mcp,
)

# Filename of the verify re-export (MA2 appends .xml; removed after the check).
_VERIFY_FILENAME = "mcp_cue_release_verify"

_MA_NS = "http://schemas.malighting.de/grandma2/xml/MA"


# ============================================================
# Helpers
# ============================================================


def expand_subfixture_range(base_sub: int, start: int, end: int) -> str:
    """Expand a sub-fixture range into the explicit '+' list MA2 accepts.

    ``Fixture 61.2 Thru 72.2`` is rejected by the console
    (``Error #19: ILLEGAL RANGE``); the explicit form works::

        Fixture 61.2 + 62.2 + ... + 72.2

    Args:
        base_sub: Sub-fixture number kept constant across the range (e.g. 2).
        start: First fixture ID (inclusive).
        end: Last fixture ID (inclusive).

    Returns:
        str: e.g. ``"61.2 + 62.2 + ... + 72.2"`` — ready to pass as the
        ``fixtures`` argument of :func:`release_in_cue` (or to any Fixture
        command).

    Raises:
        ValueError: If start > end or any number is < 1.

    Examples:
        >>> expand_subfixture_range(2, 61, 63)
        '61.2 + 62.2 + 63.2'
        >>> expand_subfixture_range(2, 61, 61)
        '61.2'
    """
    if start < 1 or end < 1 or base_sub < 1:
        raise ValueError("Fixture IDs and sub-fixture numbers must be >= 1")
    if start > end:
        raise ValueError(f"start ({start}) must be <= end ({end})")
    return " + ".join(f"{fid}.{base_sub}" for fid in range(start, end + 1))


def _parse_fixture_ref(token: str) -> tuple[int, int | None] | None:
    """Parse one fixture reference: '102' -> (102, None); '61.2' -> (61, 2)."""
    parts = token.split(".")
    if len(parts) > 2 or not parts[0]:
        return None
    try:
        fid = int(parts[0])
        sub = int(parts[1]) if len(parts) == 2 else None
    except ValueError:
        return None
    if fid < 1 or (sub is not None and sub < 1):
        return None
    return fid, sub


def _parse_fixture_refs(fixtures: str) -> list[tuple[int, int | None]] | None:
    """Expand a raw Fixture string into (fixture_id, subfixture_id|None) refs.

    Understands the forms that work over telnet: explicit '+' lists
    (``"61.2 + 62.2"``) and single ``Thru`` ranges (``"102 Thru 114"``,
    ``"61.2 Thru 72.2"`` — same sub on both ends). Mixed-sub ranges
    (``"61.1 Thru 62.2"``) are not expandable and return None.
    """
    refs: list[tuple[int, int | None]] = []
    for token in fixtures.split("+"):
        token = token.strip()
        if not token:
            return None
        words = token.split()
        if len(words) == 1:
            ref = _parse_fixture_ref(words[0])
            if ref is None:
                return None
            refs.append(ref)
        elif len(words) == 3 and words[1].lower() == "thru":
            start = _parse_fixture_ref(words[0])
            end = _parse_fixture_ref(words[2])
            if start is None or end is None:
                return None
            (s_fid, s_sub), (e_fid, e_sub) = start, end
            if s_sub != e_sub or s_fid > e_fid:
                return None
            refs.extend((fid, s_sub) for fid in range(s_fid, e_fid + 1))
        else:
            return None
    return refs or None


def _find_cue_entries(
    xml_text: str,
    sequence_id: int,
    number: int,
    sub_number: int,
) -> list[tuple[int | str, int | None, str, str]] | None:
    """Collect the cue's stored values from a sequence export XML.

    Returns ``[(fixture_id, subfixture_id|None, attribute_name_upper, value)]``
    for the cue matching (number, sub_number) in sequence ``sequence_id``
    (pool id = XML ``index`` + 1), or None when the sequence/cue is absent.
    ``sub_number`` uses the MA2 XML thousandths encoding (200 = ".2"), as
    produced by :func:`~src.mcp_tools.cue_values.parse_cue_ref`.
    """
    root = ET.fromstring(xml_text)
    seq_index = str(sequence_id - 1)  # pool id = XML index + 1 (verified on anchors)
    for sequ in root.iter(f"{{{_MA_NS}}}Sequ"):
        if sequ.get("index") != seq_index:
            continue
        for cue in sequ.findall(f"{{{_MA_NS}}}Cue"):
            num_el = cue.find(f"{{{_MA_NS}}}Number")
            if num_el is None:
                continue  # <Cue xsi:nil="true" /> placeholder
            try:
                if int(num_el.get("number", "-1")) != number:
                    continue
                if int(num_el.get("sub_number", "0")) != sub_number:
                    continue
            except ValueError:
                continue
            entries: list[tuple[int | str, int | None, str, str]] = []
            for cue_data in cue.iter(f"{{{_MA_NS}}}CueData"):
                channel = cue_data.find(f"{{{_MA_NS}}}Channel")
                if channel is None:
                    continue
                value_el = cue_data.find(f"{{{_MA_NS}}}Value")
                fid_raw = channel.get("fixture_id") or ""
                sub_raw = channel.get("subfixture_id")
                entries.append((
                    int(fid_raw) if fid_raw.isdigit() else fid_raw,
                    int(sub_raw) if sub_raw and sub_raw.isdigit() else None,
                    (channel.get("attribute_name") or "").upper(),
                    (value_el.text or "").strip() if value_el is not None else "",
                ))
            return entries
    return None


async def _verify_release(
    client,
    sequence_id: int,
    cue: str,
    cue_number: tuple[int, int],
    fixtures: str,
    attributes: list[str],
) -> dict:
    """Re-export the sequence and check the target cue carries the releases.

    Exports ``Sequence <id>`` through the console (file lands in the data
    root, pulled via the file bridge when the console runs in a VM), reads
    it back, and reports per (fixture, attribute) whether the cue stores
    ``Release``. The temp export file is removed afterwards (best effort).
    The export command is reported in the summary ("export_command"), not
    in the caller's commands_sent — the verify re-export is not part of the
    release pattern itself.
    """
    export_cmd = build_export_object(
        "Sequence", sequence_id, _VERIFY_FILENAME, overwrite=True, noconfirm=True
    )
    export_raw = await client.send_command_with_response(export_cmd)

    summary: dict = {"export_command": export_cmd, "export_response": export_raw}
    export_path = os.path.join(
        _GMA2_DATA_ROOT, type_folder("sequence"), _VERIFY_FILENAME + ".xml"
    )
    try:
        xml_text = await read_console_file(export_path)
    except (FileNotFoundError, RuntimeError) as exc:
        summary["verified"] = False
        if "error" in export_raw.lower():
            summary["error"] = (
                f"Verify export rejected by the console: {export_raw.strip()}"
            )
        else:
            summary["error"] = f"Verify export not readable: {export_path} ({exc})"
        return summary

    try:
        entries = _find_cue_entries(xml_text, sequence_id, *cue_number)
    except ET.ParseError as exc:
        await remove_console_file(export_path)
        summary["verified"] = False
        summary["error"] = f"Verify export is not valid XML: {exc}"
        return summary

    if entries is None:
        summary["verified"] = False
        summary["error"] = (
            f"Sequence {sequence_id} cue {cue} not found in the verify export"
        )
    else:
        refs = _parse_fixture_refs(fixtures)
        if refs is None:
            summary["verified"] = False
            summary["error"] = f"Cannot expand fixtures '{fixtures}' for verification"
        else:
            checks = []
            for fid, sub_ref in refs:
                for attr in attributes:
                    # A ref with a sub matches exactly that subfixture; a plain
                    # fixture ref matches every entry of that fixture (parent
                    # and sub entries), like a whole-fixture selection.
                    matched = [
                        e for e in entries
                        if e[0] == fid
                        and e[2] == attr.upper()
                        and (sub_ref is None or e[1] == sub_ref)
                    ]
                    if not matched:
                        status = "missing"
                    elif all(e[3].lower() == "release" for e in matched):
                        status = "released"
                    else:
                        status = "not_released"
                    checks.append({
                        "fixture": f"{fid}.{sub_ref}" if sub_ref is not None else str(fid),
                        "attribute": attr,
                        "status": status,
                        "matches": len(matched),
                        "values": sorted({e[3] for e in matched}),
                    })
            released = sum(1 for c in checks if c["status"] == "released")
            summary.update({
                "verified": released == len(checks),
                "checks": checks,
                "released_count": released,
                "missing_count": sum(1 for c in checks if c["status"] == "missing"),
                "not_released_count": sum(
                    1 for c in checks if c["status"] == "not_released"
                ),
            })

    await remove_console_file(export_path)
    return summary


# ============================================================
# MCP tool
# ============================================================


@mcp.tool()
@require_scope(OAuthScope.CUE_STORE)
@_handle_errors
async def release_in_cue(
    sequence_id: int,
    cue: str,
    fixtures: str,
    attributes: list[str],
    merge: bool = True,
    noconfirm: bool = True,
    verify: bool = False,
    confirm_destructive: bool = False,
) -> str:
    """
    Turn cue values into releases for the selected fixtures (DESTRUCTIVE).

    Runs the pattern validated live on grandMA2 v3.9 (14 Dec 2026):
    ``ClearAll`` → ``Fixture <ids>`` → one ``Release Attribute "<attr>"`` per
    attribute → ``Store Cue <N> Sequence <S> /merge /noconfirm`` → ``ClearAll``.
    The console writes ``<Value>Release</Value>`` for every released attribute
    of every selected fixture in that cue.

    The command sequence is verified: it aborts at the first rejected command
    (e.g. a bad fixture range), so the store never runs against whatever
    selection a failed selection left behind. The final ``ClearAll`` cleanup
    always runs, so no release values are left in the programmer.

    TRAP — sub-fixture ranges: ``Fixture 61.2 Thru 72.2`` is rejected
    (``Error #19: ILLEGAL RANGE``). Pass the explicit form
    ``"61.2 + 62.2 + ... + 72.2"`` — build it with
    :func:`expand_subfixture_range`.

    Args:
        sequence_id: Sequence pool id to store into (targeted directly — no
            executor selection needed).
        cue: Cue number, partial cues allowed ("7.1"). Parsed with
            :func:`~src.mcp_tools.cue_values.parse_cue_ref` — the MA2 XML
            thousandths encoding ("7.1" → sub_number 100, "7.2" → 200,
            up to 3 decimals: "1.101" → 101, "16.001" → 1). Edge case
            "7.10": read as the decimal 0.10 → (7, 100), identical to
            "7.1" (encoding confirmed against thk 2027 - v2 exports:
            sub_number = fraction × 1000 over 3000+ real cues).
        fixtures: Raw Fixture selection string, e.g. "102 Thru 114" or the
            explicit sub-fixture list "61.2 + 62.2 + 63.2".
        attributes: Attribute names to release, e.g. ["SHUTTER", "GOBO1"].
        merge: Add /merge to the store (default True).
        noconfirm: Add /noconfirm to the store (default True).
        verify: After the store, re-export the sequence (via the file bridge
            when the console runs in a VM), check the target cue carries
            Release for every (fixture, attribute), and clean up the temp
            export. Adds "verified" and "verification" to the result.
        confirm_destructive: Must be True to execute (DESTRUCTIVE operation).

    Returns:
        str: JSON with commands_sent, console responses, status
        ("stored"/"aborted"), risk_tier; on abort also error/error_code/
        error_text/failed_command; with verify=True also verified and a
        per-(fixture, attribute) verification summary.

    Examples:
        - Release SHUTTER on fixtures 102-114 in cue 7.1 of sequence 2500:
          release_in_cue(2500, "7.1", "102 Thru 114", ["SHUTTER"], confirm_destructive=True)
        - Sub-fixture release with verification:
          release_in_cue(2500, "7.1", expand_subfixture_range(2, 61, 72), ["SHUTTER"], verify=True, confirm_destructive=True)
    """
    if not confirm_destructive:
        return json.dumps({
            "blocked": True,
            "error": (
                "release_in_cue stores cue values (DESTRUCTIVE). "
                "Set confirm_destructive=True to proceed."
            ),
            "detail": (
                f"Would select {fixtures!r}, release {attributes!r} and store "
                f"cue {cue} of sequence {sequence_id}."
            ),
            "risk_tier": "DESTRUCTIVE",
        }, indent=2)

    # --- Input validation (before anything touches the console) ---
    if sequence_id < 1:
        return json.dumps({
            "blocked": True,
            "error": f"sequence_id must be >= 1, got {sequence_id}",
        }, indent=2)

    cue_number = parse_cue_ref(cue)
    if cue_number is None:
        return json.dumps({
            "blocked": True,
            "error": f"cue must be a cue number like '7' or '7.1', got {cue!r}",
        }, indent=2)

    fixtures = fixtures.strip()
    if not fixtures:
        return json.dumps({
            "blocked": True,
            "error": "fixtures must not be empty",
        }, indent=2)
    if any(ch in fixtures for ch in "\r\n"):
        return json.dumps({
            "blocked": True,
            "error": "fixtures must not contain line breaks",
        }, indent=2)

    attrs = [a.strip() for a in attributes]
    if not attrs or any(not a for a in attrs):
        return json.dumps({
            "blocked": True,
            "error": "attributes must be a non-empty list of attribute names",
        }, indent=2)
    if any(
        '"' in a or ";" in a or any(ch in a for ch in "\r\n") for a in attrs
    ):
        return json.dumps({
            "blocked": True,
            "error": "attribute names must not contain quotes, semicolons or line breaks",
        }, indent=2)

    # --- Build the validated command sequence ---
    store_cmd = f"Store Cue {cue} Sequence {sequence_id}"
    if merge:
        store_cmd += " /merge"
    if noconfirm:
        store_cmd += " /noconfirm"

    commands = [
        build_clear_all(),                          # clean programmer first
        f"Fixture {fixtures}",                      # select the targets
        *[f'Release Attribute "{a}"' for a in attrs],  # accumulate releases
        store_cmd,                                  # one store writes them all
    ]

    client = await _srv.get_client()
    seq = await run_verified_sequence(client, commands)

    # Best-effort cleanup: never leave release values in the programmer,
    # even when the sequence aborted.
    cleanup_cmd = build_clear_all()
    cleanup_raw = await client.send_command_with_response(cleanup_cmd)

    data: dict = {
        "sequence_id": sequence_id,
        "cue": cue,
        "fixtures": fixtures,
        "attributes": attrs,
        "commands_sent": [*seq.commands_sent, cleanup_cmd],
        "responses": [step.result.echo for step in seq.steps] + [cleanup_raw],
        "risk_tier": "DESTRUCTIVE",
    }

    failed = seq.failed
    if failed is not None:
        data["status"] = "aborted"
        data["error"] = f"Aborted at '{failed.command}': {failed.result.summary()}"
        data["error_code"] = failed.result.error_code
        data["error_text"] = failed.result.error_text
        data["failed_command"] = failed.command
        return json.dumps(data, indent=2)

    data["status"] = "stored"

    if verify:
        data["verification"] = await _verify_release(
            client, sequence_id, cue, cue_number, fixtures, attrs
        )
        data["verified"] = data["verification"].get("verified")

    return json.dumps(data, indent=2)
