"""MCP tools — cue values. Structured read of a single cue (SAFE_READ).

Replaces the manual "export sequence → pull from the VM → parse the XML →
diff" loop used to verify cue edits (SHUTTER/GOBO releases, preset
assignments, effect flags).

Flow (same pattern as find_object_refs):
  1. 'list sequence' — confirm the pool ID exists before exporting.
  2. Export Sequence <id> "<unique temp name>" /overwrite /noconfirm —
     the file lands in importexport/ under the data root.
  3. read_console_file() pulls it through the VM bridge (retrying the MA2
     write race) and removes the staging copy.
  4. Parse the MA-namespace XML and extract the requested cue's CueData
     lines as JSON.
  5. remove_console_file() deletes the temp file on the console side, so
     nothing is left behind in importexport/.

Key MA2 XML facts (verified on thk 2027 - v2 sequence exports, 3.9.63):
- <Sequ index="N"> — pool ID = N + 1 (0-based indexing).
- <Cue index="K"> holds <Number number="N" sub_number="S"/>; sub_number is
  in thousandths (200 → subcue ".2", 101 → ".101", 990 → ".99"; 3-decimal
  subcues exist in the real show, e.g. ATILLI "1.101", SUNRISE "16.001").
  Empty slots export as <Cue xsi:nil="true"/> (no Number child) — skipped.
- Each <CueData> line carries: <Channel fixture_id="61" subfixture_id="2"
  attribute_name="SHUTTER"/>, <Value> (text — numeric or "Release"),
  optional <Preset name="..."> / <Effect name="..."> references, and
  <EffectFlags .../> attributes. An empty <Effect /> means "no effect on
  this line"; effect_flags are only reported when an effect is present.
"""

# ruff: noqa: E501

import json
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET

import src.server as _srv
from src.auth import OAuthScope, require_scope
from src.commands import export_object as build_export_object
from src.mcp_tools.file_bridge import read_console_file, remove_console_file
from src.mcp_tools.import_export import _GMA2_DATA_ROOT
from src.server import (
    _handle_errors,
    mcp,
)

MA_NS = "http://schemas.malighting.de/grandma2/xml/MA"
MA = f"{{{MA_NS}}}"

# Cue reference: "7", "7.2", "7.99" — and 3-decimal subcues that exist in the
# real show (ATILLI seq 2700 "1.101"-"1.114", SUNRISE seq 2200 "16.001"-
# "16.005"). sub_number is thousandths, so max ".999" (3 decimals).
_CUE_REF_RE = re.compile(r"^(\d+)(?:\.(\d{1,3}))?$")

# Cap for the available-cue list returned on "cue not found" errors.
_MAX_AVAILABLE_CUES = 200


# ============================================================
# Pure helpers (no console dependency — unit-testable)
# ============================================================

def parse_cue_ref(cue: str) -> tuple[int, int] | None:
    """Parse a cue reference into (number, sub_number).

    sub_number uses the MA2 XML thousandths encoding —
    ``sub = round(decimal × 1000)``, verified on 3000+ real cues:
    "7.2" → (7, 200), "7.99" → (7, 990), "1.101" → (1, 101),
    "16.001" → (16, 1), "7" → (7, 0). 1 to 3 decimals are accepted;
    "7.10" → (7, 100), identical to "7.1" (0.10 ≡ 0.1 under ×1000 —
    the trailing zero is not a literal subcue encoding). 4+ decimals
    ("7.1234") and sub > 999 are rejected (None).
    """
    match = _CUE_REF_RE.match((cue or "").strip())
    if match is None:
        return None
    number = int(match.group(1))
    sub = match.group(2)
    # Exact integer scaling — no float rounding: "01" → 10, "101" → 101.
    sub_number = int(sub) * (1000 // 10 ** len(sub)) if sub else 0
    return number, sub_number


def format_cue(number: int, sub_number: int) -> str:
    """Inverse of parse_cue_ref for display: (7, 200) → "7.2".

    sub_number is thousandths, valid range 0-999. The 3-digit decimal is
    trailing-zero-stripped for readability ("7.2", "7.99", "1.101",
    "16.001", "35.01"); stripping never changes the decimal value, so the
    result re-parses to the same sub_number (round-trip verified for all
    0-999). Note "1.101" keeps its zeros — rstrip only cuts trailing ones.
    """
    if sub_number <= 0:
        return str(number)
    frac = f"{sub_number:03d}".rstrip("0")
    return f"{number}.{frac}"


def _parse_cue_data(cue_data: ET.Element) -> dict:
    """Turn one <CueData> element into a flat value line."""
    channel = cue_data.find(f"{MA}Channel")
    fixture: int | None = None
    subfixture: int | None = None
    attribute: str | None = None
    if channel is not None:
        raw_fix = channel.get("fixture_id")
        fixture = int(raw_fix) if raw_fix else None
        raw_sub = channel.get("subfixture_id")
        subfixture = int(raw_sub) if raw_sub else None
        attribute = channel.get("attribute_name")

    value_el = cue_data.find(f"{MA}Value")
    value = (value_el.text or "").strip() if value_el is not None else None

    preset_el = cue_data.find(f"{MA}Preset")
    preset_name = preset_el.get("name") if preset_el is not None else None

    effect_el = cue_data.find(f"{MA}Effect")
    # Empty <Effect /> (no attributes, no name) = no effect on this line.
    effect_name = effect_el.get("name") if effect_el is not None else None

    flags_el = cue_data.find(f"{MA}EffectFlags")
    effect_flags = (
        dict(flags_el.attrib)
        if effect_name is not None and flags_el is not None
        else None
    )

    return {
        "fixture": fixture,
        "subfixture": subfixture,
        "attribute": attribute,
        "value": value,
        "preset_name": preset_name,
        "effect_name": effect_name,
        "effect_flags": effect_flags,
    }


def find_cue_lines(
    xml_text: str, sequence_id: int, cue_number: int, sub_number: int
) -> dict:
    """Extract one cue's value lines from a sequence export XML.

    Args:
        xml_text: Full content of a Sequence export file (BOM tolerated).
        sequence_id: Pool ID of the sequence (XML <Sequ index> + 1).
        cue_number: Main cue number ("7" in "7.2").
        sub_number: Subcue in XML thousandths (200 for ".2").

    Returns:
        {"ok": True, "sequence_name", "showfile", "cue_index",
         "available_cues", "values": [...sorted...]} on success, or
        {"ok": False, "error_kind", "error", ...} when the sequence or
        the cue is not in the export.
    """
    if xml_text.startswith("\ufeff"):
        xml_text = xml_text.lstrip("\ufeff")
    root = ET.fromstring(xml_text)

    info = root.find(f"{MA}Info")
    showfile = info.get("showfile", "") if info is not None else ""

    target: ET.Element | None = None
    sequence_name = ""
    available_cues: list[str] = []
    values: list[dict] | None = None
    cue_index: int | None = None

    for sequ in root.iter(f"{MA}Sequ"):
        raw_index = sequ.get("index")
        if raw_index is None or int(raw_index) + 1 != sequence_id:
            continue
        target = sequ
        sequence_name = sequ.get("name", "")
        for cue_el in target.findall(f"{MA}Cue"):
            number_el = cue_el.find(f"{MA}Number")
            if number_el is None:
                continue  # <Cue xsi:nil="true"/> placeholder
            number = int(number_el.get("number", "0"))
            sub = int(number_el.get("sub_number", "0") or 0)
            available_cues.append(format_cue(number, sub))
            if values is None and number == cue_number and sub == sub_number:
                values = [_parse_cue_data(cd) for cd in cue_el.iter(f"{MA}CueData")]
                raw_idx = cue_el.get("index")
                cue_index = int(raw_idx) if raw_idx is not None else None
        break

    if target is None:
        return {
            "ok": False,
            "error_kind": "sequence_not_found",
            "error": f"Sequence {sequence_id} not found in the export XML.",
        }

    if values is None:
        return {
            "ok": False,
            "error_kind": "cue_not_found",
            "error": (
                f"Cue {format_cue(cue_number, sub_number)} not found in "
                f"Sequence {sequence_id}."
            ),
            "available_cues": available_cues[:_MAX_AVAILABLE_CUES],
        }

    values.sort(key=lambda v: (
        v["fixture"] if v["fixture"] is not None else 0,
        v["subfixture"] if v["subfixture"] is not None else 0,
        v["attribute"] or "",
    ))

    return {
        "ok": True,
        "sequence_name": sequence_name,
        "showfile": showfile,
        "cue_index": cue_index,
        "available_cues": available_cues[:_MAX_AVAILABLE_CUES],
        "values": values,
    }


def _export_filename(sequence_id: int) -> str:
    """Unique temp filename for the cue-read export.

    Timestamp alone collides on concurrent calls within the same second —
    pid + nonce keep two readers on the same sequence apart.
    """
    return (
        f"mcp_cue_seq{sequence_id}_"
        f"{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    )


# ============================================================
# MCP Tool
# ============================================================

@mcp.tool()
@require_scope(OAuthScope.STATE_READ)
@_handle_errors
async def get_cue_values(sequence_id: int, cue: str) -> str:
    """
    Read the stored values of one cue as structured JSON (SAFE_READ).

    Exports the sequence to a temporary file, parses the XML server-side
    and returns one entry per stored attribute line — replaces the manual
    export → pull → parse → diff loop when verifying cue edits (releases,
    preset assignments, effect flags). The temp export file is deleted
    afterwards (VM side and staging); nothing is left in the show.

    Args:
        sequence_id: Sequence pool ID (e.g. 2500).
        cue: Cue reference — "7" for cue 7, "7.2" for subcue 7.2, and
            3-decimal subcues like "1.101" (the XML encodes sub_number in
            thousandths: 200 = ".2", 101 = ".101").

    Returns:
        str: JSON with sequence_id, sequence_name, showfile, cue,
            cue_index, value_count, values[] sorted by fixture/subfixture/
            attribute. Each entry: {fixture, subfixture, attribute, value,
            preset_name, effect_name, effect_flags}. value is the raw
            stored text (numeric string or "Release"); subfixture is null
            for whole fixtures; preset_name/effect_name/effect_flags are
            null when absent (effect_flags only reported with an effect).

    Examples:
        - get_cue_values(sequence_id=2500, cue="7.2")
        - get_cue_values(sequence_id=2500, cue="7")
    """
    parsed = parse_cue_ref(cue)
    if parsed is None:
        return json.dumps({
            "blocked": True,
            "error": (
                f"Invalid cue '{cue}' — expected 'N' or 'N.S' with 1 to 3 "
                "decimals (e.g. '7', '7.2', '7.99', '1.101')."
            ),
            "risk_tier": "SAFE_READ",
        }, indent=2)
    cue_number, sub_number = parsed
    cue_label = format_cue(cue_number, sub_number)

    client = await _srv.get_client()

    # Pool existence check before exporting. Real console lines are
    # "Sequ    2500 2500  WAH GWAN" (type prefix, then the ID — verified
    # live on thk 2027 - v2, 3.9.63); a bare-ID variant is tolerated too.
    raw = await client.send_command_with_response("list sequence")
    seq_ids: list[int] = []
    for match in re.finditer(r"^\s*(?:Sequ\s+)?(\d+)\b", raw, re.MULTILINE):
        seq_ids.append(int(match.group(1)))
    if sequence_id not in seq_ids:
        return json.dumps({
            "blocked": True,
            "error": f"Sequence {sequence_id} not found in the show.",
            "available_sequences": sorted(seq_ids),
            "console_response": raw,
            "risk_tier": "SAFE_READ",
        }, indent=2)

    # Export to a unique temp file (sequences route to importexport/).
    filename = _export_filename(sequence_id)
    cmd = build_export_object(
        "Sequence", sequence_id, filename,
        overwrite=True, noconfirm=True,
    )
    export_raw = await client.send_command_with_response(cmd)
    path = os.path.join(_GMA2_DATA_ROOT, "importexport", f"{filename}.xml")

    try:
        xml_text = await read_console_file(path)
    except (FileNotFoundError, RuntimeError) as exc:
        # B3: the retries gave up, but MA2 may still write the file late —
        # best-effort removal so no orphan mcp_cue_seq*.xml stays behind.
        await remove_console_file(path)
        return json.dumps({
            "blocked": True,
            "error": (
                f"Export file not readable at {path}: {exc} — MA2 may have "
                "failed silently, or the VM file bridge is not configured "
                "(GMA2_VM_NAME)."
            ),
            "console_response": export_raw,
            "risk_tier": "SAFE_READ",
        }, indent=2)

    try:
        result = find_cue_lines(xml_text, sequence_id, cue_number, sub_number)
    finally:
        # Never leave the temp export behind, success or failure.
        await remove_console_file(path)

    if not result["ok"]:
        error: dict = {
            "blocked": True,
            "error": result["error"],
            "risk_tier": "SAFE_READ",
        }
        if result["error_kind"] == "cue_not_found":
            error["available_cues"] = result["available_cues"]
        return json.dumps(error, indent=2)

    return json.dumps({
        "sequence_id": sequence_id,
        "sequence_name": result["sequence_name"],
        "showfile": result["showfile"],
        "cue": cue_label,
        "cue_index": result["cue_index"],
        "value_count": len(result["values"]),
        "values": result["values"],
        "risk_tier": "SAFE_READ",
    }, indent=2)
