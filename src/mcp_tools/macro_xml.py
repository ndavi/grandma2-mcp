"""Shared helpers for macro XML parsing and reference search.

Pure functions — no console dependency, no side effects. Used by the
find_object_refs / set_macro_line / relocate_object tools.

Key MA2 XML facts (verified on thk 2027 - v2, 3.9.63):
- Export files start with a UTF-8 BOM → read with encoding="utf-8-sig".
- Element and attribute names live in the MA namespace
  (http://schemas.malighting.de/grandma2/xml/MA).
- <Macro index="N" name="..."> — pool ID is N + 1 (0-based indexing).
- <Macroline index="K" delay="..."> contains one <text> child (MA ns).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

MA_NS = "http://schemas.malighting.de/grandma2/xml/MA"
MA = f"{{{MA_NS}}}"

# object_type (lowercase) -> MA2 keyword as it appears in macro text
_TYPE_KEYWORDS = {
    "effect": "Effect",
    "macro": "Macro",
    "sequence": "Sequence",
    "preset": "Preset",
    "group": "Group",
    "cue": "Cue",
    "view": "View",
    "filter": "Filter",
    "world": "World",
    "executor": "Executor",
    "form": "Form",
    "layout": "Layout",
    "page": "Page",
}

# object_type (lowercase) -> MA2 export subfolder inside the data root.
# Anything else goes to importexport/ (MA2 default routing).
_TYPE_FOLDER = {
    "macro": "macros",
    "effect": "effects",
    "plugin": "plugins",
    "matricks": "matricks",
    "mask": "masks",
}
_DEFAULT_FOLDER = "importexport"

_MA_ROOT_TEMPLATE = (
    '<MA xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xmlns="{ns}" '
    'xsi:schemaLocation="{ns} http://schemas.malighting.de/grandma2/xml/MA/'
    '3.9.63/MA.xsd" major_vers="3" minor_vers="9" stream_vers="63">'
)


def type_keyword(object_type: str) -> str:
    """MA2 keyword for an object type ('effect' -> 'Effect')."""
    return _TYPE_KEYWORDS.get(object_type.lower(), object_type.capitalize())


def type_folder(object_type: str) -> str:
    """MA2 export subfolder for an object type ('macro' -> 'macros')."""
    return _TYPE_FOLDER.get(object_type.lower(), _DEFAULT_FOLDER)


def parse_macro_export(xml_text: str) -> list[dict]:
    """Parse a macro export XML into a list of macros with their lines.

    Args:
        xml_text: Full content of a Macro export file (BOM tolerated).

    Returns:
        [{"id": pool_id, "name": str, "lines": [str, ...]}, ...]
        where id = XML index + 1. Lines are in order, empty text kept as "".
    """
    if xml_text.startswith("\ufeff"):
        xml_text = xml_text.lstrip("\ufeff")
    root = ET.fromstring(xml_text)
    macros: list[dict] = []
    for m in root.iter(f"{MA}Macro"):
        raw_index = m.get("index")
        macro_id = int(raw_index) + 1 if raw_index is not None else None
        lines = []
        for ln in m.findall(f"{MA}Macroline"):
            t = ln.find(f"{MA}text")
            lines.append((t.text or "") if t is not None else "")
        macros.append({"id": macro_id, "name": m.get("name", ""), "lines": lines})
    return macros


def find_refs_in_macros(
    macros: list[dict], object_type: str, object_id: int
) -> list[dict]:
    """Find references to an object id inside macro line texts.

    Two match kinds are reported:
    - "keyword": the MA2 keyword followed by the id (e.g. "Effect 14").
    - "assignment": an assignment of the id (e.g. "SetVar $fx_id = 14").
      Noisier by nature — the caller decides whether it is a real ref.

    Args:
        macros: Output of parse_macro_export.
        object_type: "effect", "macro", "sequence", ...
        object_id: Pool id to look for.

    Returns:
        [{"macro_id", "macro_name", "line_num" (1-based),
          "line_text", "match_kind"}, ...] sorted by macro_id then line_num.
    """
    keyword = type_keyword(object_type)
    kw_re = re.compile(rf"\b{re.escape(keyword)}\s+{object_id}\b")
    asg_re = re.compile(rf"=\s*{object_id}\b")
    matches: list[dict] = []
    for macro in macros:
        for i, line in enumerate(macro["lines"], start=1):
            if kw_re.search(line):
                matches.append({
                    "macro_id": macro["id"],
                    "macro_name": macro["name"],
                    "line_num": i,
                    "line_text": line,
                    "match_kind": "keyword",
                })
            elif asg_re.search(line):
                matches.append({
                    "macro_id": macro["id"],
                    "macro_name": macro["name"],
                    "line_num": i,
                    "line_text": line,
                    "match_kind": "assignment",
                })
    matches.sort(key=lambda m: (m["macro_id"] or 0, m["line_num"]))
    return matches


def patch_macro_line(
    xml_text: str, macro_id: int, line_num: int, new_text: str
) -> str:
    """Return the macro export XML with one Macroline text replaced.

    Args:
        xml_text: Full content of a macro export file (may hold one macro).
        macro_id: Pool id of the macro to patch (XML index + 1).
        line_num: 1-based line number within that macro.
        new_text: Replacement line text (XML-escaped automatically).

    Returns:
        Patched XML as a string (UTF-8, BOM included).

    Raises:
        ValueError: macro not found, or line_num out of range.
    """
    if xml_text.startswith("\ufeff"):
        xml_text = xml_text.lstrip("\ufeff")
    root = ET.fromstring(xml_text)
    target = None
    for m in root.iter(f"{MA}Macro"):
        raw_index = m.get("index")
        if raw_index is not None and int(raw_index) + 1 == macro_id:
            target = m
            break
    if target is None:
        raise ValueError(f"Macro {macro_id} not found in XML")
    lines = target.findall(f"{MA}Macroline")
    if not (1 <= line_num <= len(lines)):
        raise ValueError(
            f"Line {line_num} out of range (macro has {len(lines)} lines)"
        )
    text_el = lines[line_num - 1].find(f"{MA}text")
    if text_el is None:
        raise ValueError(f"Macroline {line_num} has no <text> child")
    text_el.text = new_text
    ET.register_namespace("", MA_NS)
    body = ET.tostring(root, encoding="unicode")
    return '\ufeff<?xml version="1.0" encoding="utf-8"?>\n' + body


def replace_id_token(line_text: str, old_id: int, new_id: int) -> str:
    """Replace a standalone id token in a macro line (word boundaries).

    "SetVar $fx_id = 14" with (14, 2513) -> "SetVar $fx_id = 2513".
    Never touches ids embedded in larger numbers (e.g. 140 is untouched).
    """
    return re.sub(rf"\b{old_id}\b", str(new_id), line_text)


def wrap_single_macro_xml(macro_block: str) -> str:
    """Wrap a raw <Macro>...</Macro> block into a valid MA2 export file."""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        + _MA_ROOT_TEMPLATE.format(ns=MA_NS)
        + "\n\t"
        + macro_block
        + "\n</MA>\n"
    )
