"""MCP tool — assign a preset to a cue's values, with built-in verification.

Motivation (live incidents, 14 déc. 2026, show thk 2027 - v2, OUTSIDE seq
3500 c.16): chaining ``Fixture <ids>`` → ``preset <T>.<N>`` → ``Store Cue
...`` → ``ClearAll`` was accepted by the console WITHOUT any error, yet the
re-export showed nothing written — a silent no-op. Three failure modes
confirmed live:

1. The BARE ``preset T.N`` form loads nothing over telnet (upstream #92,
   re-confirmed on 3.9.63: ``preset 2.7`` echoed without error, store
   merged, zero writes). This tool uses the explicit ``at preset T.N``
   form — the one :func:`apply_preset` validated.
2. The store can skip values already identical to the cue without writing
   a preset reference, or a preset can load nothing into the programmer.
3. Pre-existing references to OTHER presets (e.g. COLORRGB 4.6, ZOOM 6.19)
   made the old "goal state" verdict read ``written`` although the
   ASSIGNED preset's reference was never written — false positive.

This tool runs the chain but VERIFIES the outcome: it exports the sequence
before and after the store (import_export pattern + file_bridge), parses
the target cue's CueData, and reports per fixture/attribute what changed —
value and preset reference before vs after — plus a verdict anchored on
the REQUESTED assignment (``written`` / ``no_op`` / ``partial``), the
assigned preset's reference matched by name in the export, and, for a
no-op, a diagnosis.
"""

# ruff: noqa: E501

import json
import os
import re
import xml.etree.ElementTree as ET

import src.server as _srv
from src.auth import OAuthScope, require_scope
from src.commands import (
    export_object as build_export_object,
    store_cue as build_store_cue,
)
from src.execution import run_verified_sequence
from src.mcp_tools.cue_values import parse_cue_ref
from src.mcp_tools.file_bridge import read_console_file, remove_console_file
from src.mcp_tools.import_export import _GMA2_DATA_ROOT
from src.mcp_tools.macro_xml import MA, type_folder
from src.server import (
    _MAX_COMMAND_CHARS,
    _handle_errors,
    mcp,
)

# ============================================================
# Pure helpers (no console dependency — unit-testable)
# ============================================================

_PRESET_REF_RE = re.compile(r"^\d+\.\d+$")
_SINGLE_TOKEN_RE = re.compile(r"^\d+$")
_THRU_TOKEN_RE = re.compile(r"^(\d+)\s*thru\s*(\d+)$", re.IGNORECASE)
# "61.2 Thru 72.2" — MA2 refuses sub-fixture RANGES (Error #19 ILLEGAL RANGE).
_SUB_RANGE_RE = re.compile(r"\d+\.\d+[^+]*\bthru\b|\bthru\b[^+]*\d+\.\d+", re.IGNORECASE)

# Same empty-slot markers as composite.py _slot_missing (diagnostic only here).
_MISSING_MARKERS = ("NOT FOUND", "EMPTY", "NO OBJECT", "DOES NOT EXIST")

# Max fixtures detailed in the report (the rest is counted, not listed).
_MAX_REPORTED_FIXTURES = 60

_BEFORE_NAME = "mcp_preset_assign_before"
_AFTER_NAME = "mcp_preset_assign_after"


def _slot_missing(raw: str) -> bool:
    """True when an Info response indicates the pool slot holds nothing."""
    upper = raw.upper()
    return any(marker in upper for marker in _MISSING_MARKERS)


def _preset_ref_in_name(name: str, preset_ref: str) -> bool:
    """True when an exported ``<Preset name>`` carries the assigned preset.

    MA2 writes ``"<label> T.N"`` (e.g. "Spot open wide 6.3", "TILT 0 2.7"),
    so the reference is the last whitespace-separated token. The FULL token
    is compared — a label ending in another number ("… 12.7" vs "2.7")
    cannot collide.
    """
    if not name:
        return False
    return name.rsplit(None, 1)[-1] == preset_ref


def expand_fixture_ids(fixtures: str) -> list[int] | None:
    """Expand a raw fixture selection string into a list of IDs.

    Handles "105 + 110" and "201 thru 212" (both directions). Returns None
    when the string is not fully enumerable (open-ended "201 thru", a
    sub-fixture like "61.2", a name, ...) — callers then diff every fixture
    present in the cue instead of a targeted subset.
    """
    ids: list[int] = []
    for token in fixtures.split("+"):
        token = token.strip()
        if not token:
            continue
        m = _THRU_TOKEN_RE.match(token)
        if m:
            start, end = int(m.group(1)), int(m.group(2))
            step = 1 if end >= start else -1
            ids.extend(range(start, end + step, step))
            continue
        if _SINGLE_TOKEN_RE.match(token):
            ids.append(int(token))
            continue
        return None
    seen: set[int] = set()
    out: list[int] = []
    for fid in ids:
        if fid not in seen:
            seen.add(fid)
            out.append(fid)
    return out


def has_subfixture_range(fixtures: str) -> bool:
    """True when the string ranges over sub-fixtures ("61.2 Thru 72.2").

    MA2 refuses that with Error #19 ILLEGAL RANGE; only explicit lists
    ("61.2 + 62.2 + ...") pass. Used for an early, friendly rejection.
    """
    return bool(_SUB_RANGE_RE.search(fixtures))


def parse_cue_snapshot(xml_text: str, cue: str) -> dict[int, dict[str, dict]]:
    """Parse a Sequence export XML into {fixture_id: {attr: {value, preset}}}.

    Only the cue whose <Number number= sub_number=> matches ``cue``
    ("3" or "3.5") is returned; an unknown cue gives {}. Sub_number matching
    uses :func:`src.mcp_tools.cue_values.parse_cue_ref` — the MA2 XML
    thousandths encoding, ``sub = decimal fraction × 1000`` with exact
    integer scaling ("3.5" → 500, "16.001" → 1, "1.101" → 101; "7.10" →
    100 ≡ "7.1" — the console parses a decimal fraction, NOT a positional
    subcue index). A raw string comparison ("5" vs "500") would miss every
    subcue. A malformed reference raises ValueError (the tool's gate rejects
    those earlier with a friendly error). Each CueData entry contributes its
    Channel fixture_id/attribute_name, its <Value> text and the optional
    <Preset name="..."> child (the preset reference MA2 writes when a cue
    value comes from a preset). Duplicate (fixture, attribute) entries:
    last one wins.
    """
    if xml_text.startswith("\ufeff"):
        xml_text = xml_text.lstrip("\ufeff")
    root = ET.fromstring(xml_text)
    parsed = parse_cue_ref(cue)
    if parsed is None:
        raise ValueError(
            f"Malformed cue reference {cue!r} — expected 'N' or 'N.dd' "
            "(max 3 decimals; the XML encodes sub_number in thousandths)."
        )
    want_num, want_sub_enc = parsed
    for cue_el in root.iter(f"{MA}Cue"):
        num_el = cue_el.find(f"{MA}Number")
        if num_el is None:
            continue
        try:
            xml_sub = int(num_el.get("sub_number", "0") or 0)
        except ValueError:
            xml_sub = -1
        if num_el.get("number") != str(want_num) or xml_sub != want_sub_enc:
            continue
        snapshot: dict[int, dict[str, dict]] = {}
        for data in cue_el.iter(f"{MA}CueData"):
            ch = data.find(f"{MA}Channel")
            if ch is None:
                continue
            try:
                fid = int(ch.get("fixture_id", "0"))
            except ValueError:
                continue
            attr = ch.get("attribute_name", "")
            val_el = data.find(f"{MA}Value")
            preset_el = data.find(f"{MA}Preset")
            snapshot.setdefault(fid, {})[attr] = {
                "value": val_el.text if val_el is not None else None,
                "preset": preset_el.get("name") if preset_el is not None else None,
            }
        return snapshot
    return {}


def _pair_status(before: dict | None, after: dict | None) -> str:
    """Classify one (fixture, attribute) entry across the two snapshots."""
    if before is not None and after is None:
        return "removed"
    if before is None and after is not None:
        return "added"
    assert before is not None and after is not None
    bp, ap = before.get("preset"), after.get("preset")
    if bp is None and ap is not None:
        return "preset_added"
    if bp is not None and ap is None:
        return "preset_removed"
    if bp != ap:
        return "preset_changed"
    if before.get("value") != after.get("value"):
        return "value_changed"
    return "unchanged"


def _diff_cues(
    before: dict[int, dict[str, dict]],
    after: dict[int, dict[str, dict]],
    target_ids: list[int] | None,
    preset_ref: str | None = None,
) -> dict:
    """Compare the two cue snapshots for the targeted fixtures.

    Verdict semantics — anchored on the REQUESTED assignment (live false
    positive, 14 déc. 2026 c.16: pre-existing references to OTHER presets
    read as "written" although the assigned preset never landed):
      changed == 0  → no_op, ALWAYS — even when the cue already carries
                      preset references (they may belong to other presets;
                      ``preset_ref_preexisting`` flags that separately);
      changed > 0   → written when every observed targeted fixture carries
                      the ASSIGNED preset's reference (name match on the
                      exported "<label> T.N"), partial when only some do;
                      when no assigned reference is visible by name, any
                      NEW reference counts instead (none → no_op).
    A fixture is "observed" when it has cue data before or after; targeted
    fixtures with no data in either snapshot are reported as missing.
    """
    if target_ids is not None:
        observed = [f for f in target_ids if f in before or f in after]
        missing = [f for f in target_ids if f not in before and f not in after]
    else:
        observed = sorted(set(before) | set(after))
        missing = []

    fixtures_out: list[dict] = []
    referenced = 0
    assigned = 0
    new_refs = 0
    changed = 0
    for fid in observed:
        b_attrs = before.get(fid, {})
        a_attrs = after.get(fid, {})
        attrs_out: dict[str, dict] = {}
        fixture_changed = False
        fixture_referenced = False
        fixture_assigned = False
        fixture_new_ref = False
        for attr in sorted(set(b_attrs) | set(a_attrs)):
            b_entry = b_attrs.get(attr)
            a_entry = a_attrs.get(attr)
            status = _pair_status(b_entry, a_entry)
            if status != "unchanged":
                fixture_changed = True
            a_preset = a_entry.get("preset") if a_entry else None
            if a_preset:
                fixture_referenced = True
                if preset_ref and _preset_ref_in_name(a_preset, preset_ref):
                    fixture_assigned = True
            if status in ("preset_added", "preset_changed"):
                fixture_new_ref = True
            attrs_out[attr] = {
                "before": (
                    {"value": b_entry["value"], "preset": b_entry["preset"]}
                    if b_entry is not None else None
                ),
                "after": (
                    {"value": a_entry["value"], "preset": a_entry["preset"]}
                    if a_entry is not None else None
                ),
                "status": status,
            }
        if fixture_referenced:
            referenced += 1
        if fixture_assigned:
            assigned += 1
        if fixture_new_ref:
            new_refs += 1
        if fixture_changed:
            changed += 1
        fixtures_out.append({
            "fixture": fid,
            "verdict": "changed" if fixture_changed else "unchanged",
            "preset_referenced": fixture_referenced,
            "preset_assigned": fixture_assigned,
            "attributes": attrs_out,
        })

    n_observed = len(observed)
    if changed == 0:
        verdict = "no_op"
    elif assigned > 0:
        verdict = "written" if assigned == n_observed else "partial"
    elif referenced == 0:
        verdict = "no_op"
    elif new_refs == n_observed:
        verdict = "written"
    elif new_refs == 0:
        # Values moved, only pre-existing (other-preset) refs — the
        # assigned preset wrote nothing.
        verdict = "no_op"
    else:
        verdict = "partial"

    return {
        "verdict": verdict,
        "counts": {
            "observed": n_observed,
            "referenced": referenced,
            "assigned": assigned,
            "changed": changed,
            "not_referenced": n_observed - referenced,
        },
        "missing_fixtures": missing,
        "fixtures": fixtures_out,
    }


# ============================================================
# MCP tool
# ============================================================


@mcp.tool()
@require_scope(OAuthScope.CUE_STORE)
@_handle_errors
async def assign_preset_to_cue(
    sequence_id: int,
    cue: str,
    fixtures: str,
    preset: str,
    merge: bool = True,
    noconfirm: bool = True,
    effects: bool | None = None,
    confirm_destructive: bool = False,
) -> str:
    """
    Assign a preset to fixtures inside a cue — and VERIFY it landed (DESTRUCTIVE).

    Runs the live-validated chain ``ClearAll`` → ``fixture <fixtures>`` →
    ``at preset <T>.<N>`` → ``store cue <cue> sequence <sequence_id>`` →
    ``ClearAll`` as a verified sequence (aborts at the first console
    rejection), then re-exports the sequence before/after comparison is
    possible and diffs the target cue's CueData per fixture/attribute.

    The ``at preset`` form is MANDATORY here: the bare ``preset T.N`` form
    fails silently over telnet (upstream #92, re-confirmed live on
    3.9.63 — OUTSIDE seq 3500 c.16: ``preset 2.7`` echoed without error,
    the store merged, and NOTHING was written).

    WHY THIS TOOL EXISTS: on 2026-12-14 the same chain was accepted by the
    console without error but wrote NOTHING (no preset reference in the
    cue) — a silent no-op. This tool detects that case: ``no_op`` means the
    store produced no change attributable to the assigned preset, and
    ``diagnostics`` explains the likely cause. Pre-existing references to
    OTHER presets never yield ``written`` on their own (live false
    positive, same day c.16).

    Commands sent (lowercase — MA2 is case-insensitive):
      clearall / fixture <fixtures> / at preset <preset> /
      store cue <cue> sequence <sequence_id> [/merge] [/effects=false] /noconfirm /
      clearall

    Verdict semantics (anchored on the REQUESTED assignment):
      changed == 0 — nothing moved between the before/after snapshots →
                     ``no_op``, ALWAYS, even when the cue already carries
                     preset references (they may belong to OTHER presets;
                     the ``preset_ref_preexisting`` signal says so);
      changed > 0  — ``written`` when every observed targeted fixture
                     carries the ASSIGNED preset's reference (matched by
                     the "<label> T.N" name in the export), ``partial``
                     when only some do; when no assigned reference is
                     visible by name, any NEW reference counts instead.
      ``no_op`` diagnostics distinguish "values already present / preset
      loaded nothing" from "values changed but no reference written".
    A fixture is "observed" when it has cue data before or after the store;
    targeted fixtures with no data anywhere are listed under
    ``missing_fixtures``. Note: a preset only covers its own attributes —
    fixtures whose cue data the preset does not touch drag the verdict
    toward ``partial``; inspect ``fixtures_detail[].attributes[].status``
    to judge. Explicit sub-fixture lists ("61.2 + 62.2") are NOT enumerable
    by this tool — the diff then covers every fixture present in the cue,
    not just the targeted subfixtures.

    SAFETY: DESTRUCTIVE (Store Cue). Requires confirm_destructive=True.
    The chain aborts at the first rejected command — a rejected Store means
    nothing was written; a rejection AFTER the store (e.g. the trailing
    ClearAll) is reported with store_applied=True.

    Args:
        sequence_id: Target sequence pool ID (e.g. 3500).
        cue: Cue number as a string — "3" or a sub-cue "3.5".
        fixtures: Raw fixture selection string, e.g. "105 + 110" or
            "201 thru 212". WARNING: MA2 refuses sub-fixture RANGES —
            "61.2 Thru 72.2" gives Error #19 ILLEGAL RANGE; only explicit
            lists ("61.2 + 62.2 + ... + 72.2") pass. This tool pre-rejects
            ranged sub-fixtures with an explanatory error.
        preset: Preset reference "T.N" (type.slot), e.g. "6.3" for Focus 3.
            Types: 1=Dimmer 2=Position 3=Gobo 4=Color 5=Beam 6=Focus
            7=Control 8=Shapers 9=Video.
        merge: Store with /merge (default True) — merge into the cue.
        noconfirm: Store with /noconfirm (default True) — no pop-up.
        effects: None = no flag; False = /effects=false (protects the
            effect layer from the store); True = /effects=true.
        confirm_destructive: Must be True to execute (safety gate).

    Returns:
        str: JSON. On success: verdict, counts, missing_fixtures,
        fixtures_detail[] (per attribute: before/after value+preset and
        status), commands_sent, preset_response, store_response,
        preset_slot_exists, diagnostics, risk_tier. On a console-rejected
        chain: error, blocked, store_applied, commands_sent and
        error_code/error_text. Validation pre-rejects (missing confirm, bad
        preset/cue/fixtures, oversized selection) return error + blocked
        only — commands_sent is NOT present on those (nothing was sent).

    Examples:
        - Assign Focus preset 6.3 to fixtures 105+110 in cue 3 of seq 3500:
          sequence_id=3500, cue="3", fixtures="105 + 110", preset="6.3",
          confirm_destructive=True
        - Same, protecting the effect layer: effects=False
    """
    if not confirm_destructive:
        return json.dumps({
            "blocked": True,
            "error": (
                "assign_preset_to_cue stores into a cue (DESTRUCTIVE). "
                "Pass confirm_destructive=True to proceed."
            ),
            "risk_tier": "DESTRUCTIVE",
        }, indent=2)

    preset = (preset or "").strip()
    if not _PRESET_REF_RE.match(preset):
        return json.dumps({
            "blocked": True,
            "error": (
                f"Invalid preset '{preset}'. Expected 'T.N' (type.slot), "
                'e.g. "6.3" for Focus 3.'
            ),
            "risk_tier": "DESTRUCTIVE",
        }, indent=2)

    cue = (cue or "").strip()
    if parse_cue_ref(cue) is None:
        return json.dumps({
            "blocked": True,
            "error": (
                f"Invalid cue '{cue}'. Expected a cue number like '3' or a "
                "sub-cue '3.5' (max 3 decimals — the XML encodes sub_number "
                "in thousandths)."
            ),
            "risk_tier": "DESTRUCTIVE",
        }, indent=2)

    fixtures = (fixtures or "").strip()
    if not fixtures:
        return json.dumps({
            "blocked": True,
            "error": "fixtures is empty — give a selection like '105 + 110' or '201 thru 212'.",
            "risk_tier": "DESTRUCTIVE",
        }, indent=2)
    if "\r" in fixtures or "\n" in fixtures:
        return json.dumps({
            "blocked": True,
            "error": "fixtures contains line breaks — remove them and retry.",
            "risk_tier": "DESTRUCTIVE",
        }, indent=2)
    if has_subfixture_range(fixtures):
        return json.dumps({
            "blocked": True,
            "error": (
                f"Sub-fixture ranges are rejected by MA2 (Error #19 ILLEGAL "
                f"RANGE): '{fixtures}'. Use an explicit list instead, e.g. "
                "'61.2 + 62.2 + ... + 72.2'."
            ),
            "risk_tier": "DESTRUCTIVE",
        }, indent=2)

    client = await _srv.get_client()

    seq_dir = os.path.join(_GMA2_DATA_ROOT, type_folder("sequence"))
    before_path = os.path.join(seq_dir, f"{_BEFORE_NAME}.xml")
    after_path = os.path.join(seq_dir, f"{_AFTER_NAME}.xml")

    async def _cleanup() -> None:
        for path in (before_path, after_path):
            await remove_console_file(path)

    # B1: everything from the first export to the after-snapshot lives in a
    # try/finally — _cleanup() must run on EVERY exit path (return, console
    # rejection, ET.ParseError on a corrupt export, unexpected exception),
    # or mcp_preset_assign_{before,after}.xml are left behind on the console.
    try:
        # --- Pre-checks (diagnostic only — never abort on these) --------------
        preset_info_raw = await client.send_command_with_response(f"info preset {preset}")
        preset_slot_exists = not _slot_missing(preset_info_raw)

        seq_info_raw = await client.send_command_with_response(f"info sequence {sequence_id}")
        seq_exists = not _slot_missing(seq_info_raw)

        # --- Export BEFORE (best effort — a missing sequence is not fatal) ----
        notes: list[str] = []
        before_snapshot: dict[int, dict[str, dict]] = {}
        cmd = build_export_object(
            "Sequence", sequence_id, _BEFORE_NAME, overwrite=True, noconfirm=True,
        )
        await client.send_command_with_response(cmd)
        try:
            before_xml = await read_console_file(before_path)
            before_snapshot = parse_cue_snapshot(before_xml, cue)
            if not before_snapshot:
                notes.append(
                    f"Cue '{cue}' not found in the pre-store export "
                    "(sequence or cue missing) — 'before' is empty."
                )
        except (FileNotFoundError, RuntimeError) as exc:
            notes.append(
                f"Pre-store export not readable ({exc}) — sequence {sequence_id} "
                "may not exist yet; 'before' is empty."
            )
        except ET.ParseError as exc:
            notes.append(
                f"Pre-store export is not valid XML ({exc}) — 'before' is empty."
            )

        # --- The chain (verified: aborts at the first rejection) --------------
        # The cue passes through as the validated STRING — exactly as typed
        # ("store cue 3.10 …" stays literal). No float round-trip: the
        # console parses "3.10" the same way as "3.1" (sub_number 100), so
        # the literal form is faithful to the input and equivalent on the
        # console side.
        store_cmd = build_store_cue(
            cue_id=cue, sequence_id=sequence_id,
            merge=merge, noconfirm=noconfirm, effects=effects,
        )
        commands = [
            "clearall",
            f"fixture {fixtures}",
            # "at preset" — the bare "preset T.N" form fails silently over
            # telnet (upstream #92, re-confirmed live 14 déc. 2026 c.16).
            f"at preset {preset}",
            store_cmd,
            "clearall",
        ]
        sel_cmd_len = len(commands[1])
        if sel_cmd_len > _MAX_COMMAND_CHARS:
            return json.dumps({
                "blocked": True,
                "error": (
                    f"The fixture selection command is {sel_cmd_len} characters; "
                    f"the console truncates at {_MAX_COMMAND_CHARS}. Split into "
                    "smaller calls."
                ),
                "risk_tier": "DESTRUCTIVE",
            }, indent=2)

        seq_result = await run_verified_sequence(client, commands)
        commands_sent = seq_result.commands_sent
        failed = seq_result.failed

        def _response_of(target: str) -> str:
            for step in seq_result.steps:
                if step.command == target:
                    return step.result.raw
            return ""

        if failed is not None:
            # Positional comparison — "clearall" appears twice, list.index()
            # would find the wrong occurrence.
            failed_idx = next(
                i for i, s in enumerate(seq_result.steps) if not s.result.ok
            )
            store_idx = commands.index(store_cmd)
            store_applied = failed_idx > store_idx
            return json.dumps({
                "error": f"Console rejected '{failed.command}': {failed.result.summary()}",
                "error_code": failed.result.error_code,
                "error_text": failed.result.error_text,
                "blocked": True,
                "store_applied": store_applied,
                "commands_sent": commands_sent,
                "preset_response": _response_of(f"at preset {preset}"),
                "risk_tier": "DESTRUCTIVE",
            }, indent=2)

        # --- Export AFTER + verify --------------------------------------------
        cmd = build_export_object(
            "Sequence", sequence_id, _AFTER_NAME, overwrite=True, noconfirm=True,
        )
        await client.send_command_with_response(cmd)
        try:
            after_xml = await read_console_file(after_path)
        except (FileNotFoundError, RuntimeError) as exc:
            return json.dumps({
                "error": (
                    f"Post-store export not readable at {after_path}: {exc} — "
                    "verification impossible (MA2 may have failed silently, or "
                    "the VM file bridge is not configured)."
                ),
                "store_applied": True,
                "commands_sent": commands_sent,
                "risk_tier": "DESTRUCTIVE",
            }, indent=2)

        try:
            after_snapshot = parse_cue_snapshot(after_xml, cue)
        except ET.ParseError as exc:
            return json.dumps({
                "error": (
                    f"Post-store export is not valid XML ({exc}) — "
                    "verification impossible (corrupt export); the store was "
                    "applied but its effect could not be confirmed."
                ),
                "store_applied": True,
                "commands_sent": commands_sent,
                "risk_tier": "DESTRUCTIVE",
            }, indent=2)
    finally:
        await _cleanup()

    target_ids = expand_fixture_ids(fixtures)
    diff = _diff_cues(before_snapshot, after_snapshot, target_ids, preset_ref=preset)
    verdict = diff["verdict"]

    # --- Diagnostics (always present; the text matters on no_op) ----------
    values_moved = any(
        entry["status"] in ("value_changed", "preset_changed", "added", "removed")
        for f in diff["fixtures"]
        for entry in f["attributes"].values()
    )
    counts = diff["counts"]
    diagnosis = ""
    suggestions: list[str] = []
    if verdict == "no_op":
        if counts["observed"] == 0:
            diagnosis = (
                "No cue data observed for the targeted fixtures before or "
                "after the store — the store wrote nothing visible."
            )
        elif counts["changed"] == 0:
            # The live c.16 case: the store ran, nothing moved.
            diagnosis = (
                f"Nothing changed — the assigned preset's values were either "
                f"already present in the cue (no new reference written) or "
                f"the preset loaded nothing into the programmer. The console "
                f"accepted 'at preset {preset}' and the store without error."
            )
        else:
            diagnosis = (
                "Cue values changed but NO new preset reference was written — "
                "the store baked values without attaching the preset (or only "
                "pre-existing references to other presets are present)."
            )
        if not preset_slot_exists:
            suggestions.append(
                f"Preset slot {preset} looks empty/missing (Info response) — "
                "there was nothing to load."
            )
        suggestions.extend([
            "If 'at preset' + store changed nothing, the cue values are "
            "likely already identical to the preset's (MA2 may skip them "
            "without writing a reference), or the preset does not cover the "
            "cue's attributes — verify on the console.",
            "Retry with effects=False to rule out effect-layer interference.",
        ])
    # B2 (secondary signal, honest wording): pre-existing references with
    # changed == 0 — the refs may belong to OTHER presets, which is NOT the
    # goal state. The verdict is already no_op in that case (changed == 0).
    ref_preexisting = counts["referenced"] > 0 and counts["changed"] == 0
    if ref_preexisting:
        suggestions.append(
            "Preset references were already present before the store and "
            "nothing changed — if they belong to other presets, the assigned "
            f"preset's reference (T.N ending '{preset}') is NOT in the cue."
        )
    if not seq_exists:
        notes.append(
            f"Info Sequence {sequence_id} reported the slot empty before the "
            "store — the sequence may have been created by this call."
        )

    fixtures_detail = diff["fixtures"][:_MAX_REPORTED_FIXTURES]
    if len(diff["fixtures"]) > _MAX_REPORTED_FIXTURES:
        notes.append(
            f"fixtures[] truncated to {_MAX_REPORTED_FIXTURES} of "
            f"{len(diff['fixtures'])} entries."
        )

    result: dict = {
        "sequence_id": sequence_id,
        "cue": cue,
        "fixtures": fixtures,
        "preset": preset,
        "verdict": verdict,
        "counts": diff["counts"],
        "missing_fixtures": diff["missing_fixtures"],
        "fixtures_detail": fixtures_detail,
        "commands_sent": commands_sent,
        "preset_response": _response_of(f"at preset {preset}"),
        "store_response": _response_of(store_cmd),
        "preset_slot_exists": preset_slot_exists,
        "diagnostics": {
            "values_changed_without_preset_ref": bool(values_moved and diff["counts"]["referenced"] == 0),
            "preset_ref_preexisting": ref_preexisting,
            "diagnosis": diagnosis,
            "suggestions": suggestions,
        },
        "notes": notes,
        "risk_tier": "DESTRUCTIVE",
    }
    return json.dumps(result, indent=2)
