"""console_profiles.py — live fixture-profile reader over the EditSetup tree.

Ported concept: the resolver (src/profile_resolver.py, from
chienchuanw/gma2-mcp@a906bce) expects an MA2-schema XML; the 2026-12-11 EditSetup
probe (grandMA2 3.9.63.11, read-only) showed the console exposes the whole
channel-function model live, so no XML file supply chain is needed on the road.

Navigation (one uninterrupted cd sequence per type):
    cd / → cd EditSetup → cd FixtureTypes → cd <type_id> → cd 1 (first mode)
    → cd 1 (Main Module) → list            → ChannelType rows (child counts)
    per ChannelType:  cd <n> → list        → ChannelFunction rows
    per ChannelFunction: cd <n> → list     → ChannelSet rows, then cd ..

The parsed rows are fed into ``parse_fixture_profile`` as an in-memory MA2
schema XML, so resolution semantics live in exactly one tested place. From/To
are already percent 0-100 and FromDMX/ToDMX match the XML schema — no
rescaling anywhere.

Limitations (documented, by design):
  - Main Module rows carry no ``feature`` column. SHUTTER scoping is
    synthesised from the attribute name (attribute SHUTTER ⇒ feature SHUTTER);
    BEAM1 grouping (iris/frost) is out of scope and iris/frost queries scan
    all attributes instead.
  - "[automatic]" profiles expose generic slots ("entry 1" … "entry 241");
    the resolver's range-based fallback still resolves queries on them.
  - Cost is ~45 list round-trips per type: only requested types are read,
    and successful reads are cached in memory per type id for the process
    lifetime (``clear_profile_cache()`` resets it).

Row formats (space-aligned console tables — columns are padded with spaces,
NOT tab-separated; ANSI-stripped for robustness, though the live 3.9.63.11
replies carry no ANSI codes):
    ChannelType  4  SHUTTER (Shutter)  ...  (3)
    ChannelFunction 2  STROBE  Strobe 1..100%  3.13  84.38  8  215  1.00 hz  20.00 hz
    ChannelSet 9  gobo 1.7*  24.90  28.04  64  71  SlotNo 8  off
The numeric tail of a function/set row is always ``from% to% fromDMX toDMX``;
names may contain spaces and digits ("Strobe 1..100%", "gobo 1.7*", "open (2)")
but never form that four-token float/float/int/int sequence, so the first such
sequence on the line identifies the columns. Live 3.9.63.11 repeats the leading
number on every row (number + index, e.g. "ChannelType  4 4    SHUTTER" — both
numbers identical); the parsers accept both layouts and the FIRST number is
the cd target (live-verified).
"""

from __future__ import annotations

import contextlib
import re
import xml.sax.saxutils
from typing import Any

from src.profile_resolver import FixtureProfile, parse_fixture_profile

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# ChannelType rows under the Main Module node. Two layouts in the wild:
#   live 3.9.63.11: "ChannelType  4 4    SHUTTER (Shutter)  ...  (3)"
#                   (number + repeated index — both numbers identical)
#   trimmed captures: "ChannelType  4  SHUTTER (Shutter)  ...  (3)" (single no)
# The trailing "(N)" is the child count; the FIRST number is the cd target
# (live-verified navigation on 3.9.63.11); the optional index is ignored.
_MAIN_MODULE_ROW_RE = re.compile(
    r"ChannelType\s+(\d+)(?:\s+(\d+))?\s+"
    r"([A-Z][A-Z0-9_]*)\s*(?:\(([^)]*)\))?"
    r".*?\((\d+)\)\s*$"
)

# ChannelFunction rows: number (+ optional repeated index, live 3.9.63.11),
# subattribute, name (multi-word), then the from% to% fromDMX toDMX numeric
# tail. The Wheel column sits between Name and From and reads "None" on plain
# functions — skipped so it does not leak into the name. Trailing physical
# info (e.g. "1.00 hz  20.00 hz") and the child count "(N)" are ignored.
_FUNCTION_ROW_RE = re.compile(
    r"ChannelFunction\s+(\d+)(?:\s+(\d+))?\s+(\S+)\s+(.*?)\s+(?:None\s+)?"
    r"(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(\d+)\s+(\d+)"
)

# ChannelSet rows: number (+ optional repeated index, live 3.9.63.11), name
# (multi-word, may end in "(2)"), from% to% fromDMX toDMX; trailing extras
# (SlotNo, "x *" phys columns, "on"/"off") are ignored.
_SET_ROW_RE = re.compile(
    r"ChannelSet\s+(\d+)(?:\s+(\d+))?\s+(.*?)\s+"
    r"(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(\d+)\s+(\d+)"
)


def _strip_ansi(raw: str) -> str:
    return _ANSI_RE.sub("", raw)


def parse_main_module_rows(raw: str) -> list[dict]:
    """Parse Main Module ``list`` output into ChannelType rows.

    Returns ``[{"number", "attribute", "short_name", "child_count"}, ...]``.
    ``number`` is the cd target under the Main Module node; ``child_count`` is
    the trailing ``(N)`` — the number of ChannelFunctions below the type.
    """
    rows: list[dict] = []
    for line in _strip_ansi(raw).splitlines():
        match = _MAIN_MODULE_ROW_RE.search(line)
        if not match:
            continue
        rows.append({
            "number": int(match.group(1)),
            "attribute": match.group(3),
            "short_name": match.group(4) or "",
            "child_count": int(match.group(5)),
        })
    return rows


def parse_channel_function_rows(raw: str) -> list[dict]:
    """Parse a ChannelType's ``list`` output into ChannelFunction rows.

    Returns ``[{"number", "subattribute", "name", "from_pct", "to_pct",
    "from_dmx", "to_dmx"}, ...]``. Percentages are 0-100 as the console
    prints them (identical to the XML schema's from/to).
    """
    rows: list[dict] = []
    for line in _strip_ansi(raw).splitlines():
        match = _FUNCTION_ROW_RE.search(line)
        if not match:
            continue
        # Group 2 is the repeated index (live layout) — ignored, see regex.
        rows.append({
            "number": int(match.group(1)),
            "subattribute": match.group(3),
            "name": match.group(4).strip(),
            "from_pct": float(match.group(5)),
            "to_pct": float(match.group(6)),
            "from_dmx": int(match.group(7)),
            "to_dmx": int(match.group(8)),
        })
    return rows


def parse_channel_set_rows(raw: str) -> list[dict]:
    """Parse a ChannelFunction's ``list`` output into ChannelSet rows.

    Returns ``[{"number", "name", "from_pct", "to_pct", "from_dmx",
    "to_dmx"}, ...]``. Only the DMX bounds feed the resolver (named-slot
    midpoints); the percentage columns are kept for debugging.
    """
    rows: list[dict] = []
    for line in _strip_ansi(raw).splitlines():
        match = _SET_ROW_RE.search(line)
        if not match:
            continue
        # Group 2 is the repeated index (live layout) — ignored, see regex.
        rows.append({
            "number": int(match.group(1)),
            "name": match.group(3).strip(),
            "from_pct": float(match.group(4)),
            "to_pct": float(match.group(5)),
            "from_dmx": int(match.group(6)),
            "to_dmx": int(match.group(7)),
        })
    return rows


def _xml_attr(value: str) -> str:
    return xml.sax.saxutils.escape(str(value), {'"': "&quot;"})


def build_fixture_profile(
    type_id: int,
    type_name: str,
    main_rows: list[dict],
    functions_by_type: dict[int, list[dict]],
    sets_by_function: dict[tuple[int, int], list[dict]],
) -> FixtureProfile:
    """Build a FixtureProfile from parsed EditSetup rows.

    Generates an MA2-schema XML in memory and feeds it to the tested
    ``parse_fixture_profile`` — one resolution code path for XML files and
    live reads alike. The Main Module rows carry no ``feature`` column, so
    SHUTTER scoping is synthesised from the attribute name (attribute
    SHUTTER ⇒ feature SHUTTER); BEAM1 grouping (iris/frost) is out of scope.
    """
    parts: list[str] = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<MA xmlns="http://schemas.malighting.de/grandma2/xml/MA">',
        f'<FixtureType index="{type_id}" name="{_xml_attr(type_name)}" mode="1">',
        '<Modules index="0"><Module index="0">',
    ]
    for ct_index, row in enumerate(main_rows):
        attribute = row["attribute"]
        feature = ' feature="SHUTTER"' if attribute.upper() == "SHUTTER" else ""
        parts.append(
            f'<ChannelType index="{ct_index}" attribute="{_xml_attr(attribute)}"{feature}>'
        )
        for fn in functions_by_type.get(row["number"], []):
            parts.append(
                f'<ChannelFunction index="{fn["number"]}" name="{_xml_attr(fn["name"])}"'
                f' subattribute="{_xml_attr(fn["subattribute"])}"'
                f' from="{fn["from_pct"]}" to="{fn["to_pct"]}">'
            )
            for cs in sets_by_function.get((row["number"], fn["number"]), []):
                parts.append(
                    f'<ChannelSet name="{_xml_attr(cs["name"])}"'
                    f' from_dmx="{cs["from_dmx"]}" to_dmx="{cs["to_dmx"]}" />'
                )
            parts.append("</ChannelFunction>")
        parts.append("</ChannelType>")
    parts.append("</Module></Modules></FixtureType></MA>")
    return parse_fixture_profile("".join(parts))


# In-memory cache of successfully read profiles, keyed by fixture type id.
# Reading a type costs ~45 list round-trips, so repeat queries for the same
# type are served from memory until the process ends or the cache is cleared.
_PROFILE_CACHE: dict[int, FixtureProfile] = {}


def clear_profile_cache() -> None:
    """Drop all cached live profiles (tests, or after an EditSetup change)."""
    _PROFILE_CACHE.clear()


async def read_fixture_profile(client: Any, type_id: int) -> FixtureProfile:
    """Read one fixture type's profile from the live EditSetup tree.

    Navigates cd / → EditSetup → FixtureTypes → <type_id> → 1 → 1 (Main
    Module), then per ChannelType and per ChannelFunction descends one level
    and lists. Raises ValueError when the console rejects a cd or a list, or
    when the type exposes no ChannelType rows; successful reads are cached per
    type id. The console context is always restored (``cd /``), even when the
    read fails — the tool never leaves the console inside EditSetup.
    """
    cached = _PROFILE_CACHE.get(type_id)
    if cached is not None:
        return cached

    from src.console_feedback import find_console_errors
    from src.telnet_client import hold_connection

    async def send(command: str) -> str:
        return await client.send_command_with_response(command)

    async def goto(target: str) -> None:
        # A rejected cd leaves the console where it was (live 3.9.63.11:
        # "cd 999" → "Error : ChangeDest 999" + "Error #72: COMMAND NOT
        # EXECUTED"), so continuing would list the wrong tree — stop at once
        # instead of failing later "by luck" (O1).
        raw = await send(f"cd {target}")
        errors = find_console_errors(raw)
        if errors:
            raise ValueError(f"console rejected 'cd {target}': {errors[0].describe()}")

    async def listing() -> str:
        raw = await send("list")
        errors = find_console_errors(raw)
        if errors:
            raise ValueError(f"console rejected the list: {errors[0].describe()}")
        return raw

    async with hold_connection(client):
        try:
            await goto("/")
            await goto("EditSetup")
            await goto("FixtureTypes")
            await goto(str(type_id))
            await goto("1")  # first mode
            await goto("1")  # Main Module
            main_rows = parse_main_module_rows(await listing())
            if not main_rows:
                raise ValueError(
                    f"no ChannelType rows under EditSetup/FixtureTypes/{type_id}/1/1 "
                    "— unknown type id or empty profile"
                )
            functions_by_type: dict[int, list[dict]] = {}
            sets_by_function: dict[tuple[int, int], list[dict]] = {}
            for ct in main_rows:
                await goto(str(ct["number"]))
                functions = parse_channel_function_rows(await listing())
                functions_by_type[ct["number"]] = functions
                for fn in functions:
                    await goto(str(fn["number"]))
                    sets_by_function[(ct["number"], fn["number"])] = parse_channel_set_rows(
                        await listing()
                    )
                    await goto("..")  # back to the ChannelType node
                await goto("..")  # back to the Main Module node
        finally:
            # Leave EditSetup on every path — success or failure (relecture
            # B1, 2026-12-11). Transport errors are suppressed here so the
            # original exception is not masked; the context is restored
            # either way (same idiom as _hydrate_fixture_type_model).
            with contextlib.suppress(ConnectionError, RuntimeError):
                await send("cd /")

    profile = build_fixture_profile(
        type_id, "", main_rows, functions_by_type, sets_by_function
    )
    _PROFILE_CACHE[type_id] = profile
    return profile


__all__ = [
    "parse_main_module_rows",
    "parse_channel_function_rows",
    "parse_channel_set_rows",
    "build_fixture_profile",
    "read_fixture_profile",
    "clear_profile_cache",
]
