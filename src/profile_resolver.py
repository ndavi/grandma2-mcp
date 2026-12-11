"""
Fixture-Profile Resolver (#74)

Ported from chienchuanw/gma2-mcp@a906bce (pure stdlib module, ported verbatim).

grandMA2's Telnet interface cannot read a fixture profile's channel-function
ranges, so values like "Strobe Fast" / "Iris Open" / "Prism Rotate Slow" are
fixture-specific. That information IS in the MA2 fixture-type XML (or GDTF):
every channel's functions, percent ranges, and named DMX channel-sets.

This module parses that XML and resolves a named function ("open", "closed",
"strobe", "random", "iris", "frost", "prism") to the attribute and the ``At``
percentage to send for that fixture type — so a preset can be programmed with
the correct per-type value (and merged into one Global preset across types).

In this fork the XML is also synthesised in memory from live EditSetup rows
by src/console_profiles.py, so profiles can come from the console itself
(probe 2026-12-11: the console exposes the full channel-function model live).

Fork deviation from chienchuanw/gma2-mcp@a906bce (2026-12-11, décision Nico B) :
tie-break positionnel open/closed + détails de sélection ; l'amont renvoyait le
premier match par nom, ce qui masque le set canonique quand un profil porte des
sets homonymes dans plusieurs fonctions. Détails : ``FixtureProfile.resolve_details``.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field


def _local(tag: str) -> str:
    """Strip the XML namespace from a tag name."""
    return tag.rsplit("}", 1)[-1]


def _children(elem, local: str):
    return [e for e in list(elem) if _local(e.tag) == local]


def _descendants(elem, local: str):
    return [e for e in elem.iter() if _local(e.tag) == local]


@dataclass
class ChannelSet:
    name: str
    from_dmx: int
    to_dmx: int

    @property
    def mid_percent(self) -> float:
        return (self.from_dmx + self.to_dmx) / 2 / 255 * 100


@dataclass
class ChannelFunction:
    name: str
    subattribute: str
    from_pct: float
    to_pct: float
    sets: list[ChannelSet] = field(default_factory=list)
    # The index the profile carries (decision B, 2026-12-11): console reads →
    # the 1-based cd target under the ChannelType node; XML files → the
    # ``index`` attribute as-is (often 0-based); None when the profile has none.
    index: int | None = None

    def at(self, position: float) -> float:
        """Percent value at ``position`` (0..1) within this function's range."""
        return self.from_pct + position * (self.to_pct - self.from_pct)


@dataclass
class Resolution:
    """One resolved query — the value plus how it was chosen (decision B).

    ``set_name`` and the ``function_*`` fields describe the chosen ChannelSet
    and its parent ChannelFunction; they stay None for band queries (strobe)
    and for the range-based fallback, which match functions, not named sets.
    ``function_number`` is the parent's index when the profile carries one
    (console reads: the cd target), else ``function_name`` identifies the
    function. ``alternatives`` lists the candidates that also matched but were
    not chosen — each entry has ``set``, ``function`` (number when available,
    else name) and ``at_percent`` — and ``ambiguous`` is True when several
    candidates matched.
    """

    attribute: str
    at_percent: float
    set_name: str | None = None
    function_name: str | None = None
    function_number: int | None = None
    alternatives: list[dict] = field(default_factory=list)
    ambiguous: bool = False


# Query -> the names/sub-strings that satisfy it (case-insensitive substring).
_ALIASES = {
    "closed": ["closed", "close"],
    "open": ["open"],
    "random": ["random", "rnd"],
    "strobe": ["strobe"],
    "prism": ["prism", "prisma"],
}
# Queries that resolve to a position WITHIN a function's range (not a fixed slot).
_BAND_QUERIES = {"strobe"}
# Shutter-slot queries are scoped to the SHUTTER feature so they don't match the
# "open"/"closed" slots that color wheels and white channels also define.
_SHUTTER_SCOPED = {"open", "closed", "strobe", "random"}


@dataclass
class FixtureProfile:
    name: str
    mode: str
    functions: dict[str, list[ChannelFunction]]
    features: dict[str, str] = field(default_factory=dict)

    def _attrs(self, feature: str | None):
        """Iterate (attribute, functions), optionally restricted to a feature."""
        for attr, funcs in self.functions.items():
            if feature is None or self.features.get(attr, "").upper() == feature:
                yield attr, funcs

    def resolve(
        self,
        query: str,
        position: float = 0.5,
        feature: str | None = None,
    ) -> tuple[str, float] | None:
        """Resolve a named function to ``(attribute, at_percent)``.

        Args:
            query: e.g. "open", "closed", "strobe", "random", "iris", "frost".
            position: 0..1 within a band query (strobe slow=0, fast=1) or within
                a single-function attribute (iris/frost amount).
            feature: restrict the search to this MA feature (e.g. "SHUTTER").
                open/closed/strobe/random default to "SHUTTER" automatically.

        Returns ``(attribute, at_percent)`` or None if not found — the ported
        API is unchanged; the selection itself (tie-break, chosen set,
        alternatives) is documented and exposed by :meth:`resolve_details`.
        """
        details = self.resolve_details(query, position=position, feature=feature)
        if details is None:
            return None
        return details.attribute, details.at_percent

    def resolve_details(
        self,
        query: str,
        position: float = 0.5,
        feature: str | None = None,
    ) -> Resolution | None:
        """Resolve like :meth:`resolve`, exposing how the value was chosen.

        Fork deviation from chienchuanw/gma2-mcp@a906bce (2026-12-11, décision
        Nico B) : tie-break positionnel open/closed + détails de sélection ;
        l'amont renvoyait le premier match par nom, ce qui masque le set
        canonique quand un profil porte des sets homonymes dans plusieurs
        fonctions.

        Named-set matching (step 2) collects EVERY ChannelSet whose name
        matches, then:

        - query contains "open" (case-insensitive) → the highest range wins
          (largest ``from_dmx``, i.e. the latest-starting set in DMX);
        - query contains "closed" → the lowest range wins (smallest ``from_dmx``);
        - query contains both words (pathological) → "closed" wins;
        - any other query → first match in profile order (upstream behaviour).

        The tie-break applies ONLY to named-set matching: band queries
        (strobe) and the range-based fallback keep their first-match
        behaviour. When several sets matched, the non-chosen ones are listed
        under ``alternatives`` (set, function, at_percent) and ``ambiguous``
        is True. Ties on the comparison key fall back to profile order.
        """
        q = query.strip().lower()
        needles = _ALIASES.get(q, [q])
        if feature is None and q in _SHUTTER_SCOPED:
            feature = "SHUTTER"

        # 1. Band query (strobe): position within the matching function's range,
        #    excluding random/pulse variants. First match, as upstream.
        if q in _BAND_QUERIES:
            for attr, funcs in self._attrs(feature):
                for f in funcs:
                    hay = f"{f.name} {f.subattribute}".lower()
                    if any(n in hay for n in needles) and not _is_random(hay):
                        return Resolution(
                            attribute=attr,
                            at_percent=round(f.at(position), 3),
                            function_name=f.name or f.subattribute or None,
                            function_number=f.index,
                        )
            return None

        # 2. Named slot: collect every matching ChannelSet, then pick.
        candidates: list[tuple[str, ChannelFunction, ChannelSet]] = []
        for attr, funcs in self._attrs(feature):
            for f in funcs:
                for cs in f.sets:
                    if any(n in cs.name.lower() for n in needles):
                        candidates.append((attr, f, cs))
        if candidates:
            attr, f, cs = self._pick_candidate(q, candidates)
            alternatives = [
                {
                    "set": other_cs.name,
                    "function": (
                        other_f.index
                        if other_f.index is not None
                        else (other_f.name or other_f.subattribute or None)
                    ),
                    "at_percent": round(other_cs.mid_percent, 3),
                }
                for _, other_f, other_cs in candidates
                if other_cs is not cs
            ]
            return Resolution(
                attribute=attr,
                at_percent=round(cs.mid_percent, 3),
                set_name=cs.name,
                function_name=f.name or f.subattribute or None,
                function_number=f.index,
                alternatives=alternatives,
                ambiguous=len(candidates) > 1,
            )

        # 3. Fall back: attribute or function name match -> positioned in range.
        #    First match, as upstream — the tie-break never reaches here.
        for attr, funcs in self._attrs(feature):
            if any(n in attr.lower() for n in needles) and funcs:
                f = funcs[0]
                return Resolution(
                    attribute=attr,
                    at_percent=round(f.at(position), 3),
                    function_name=f.name or f.subattribute or None,
                    function_number=f.index,
                )
            for f in funcs:
                hay = f"{f.name} {f.subattribute}".lower()
                if any(n in hay for n in needles):
                    return Resolution(
                        attribute=attr,
                        at_percent=round(f.at(position), 3),
                        function_name=f.name or f.subattribute or None,
                        function_number=f.index,
                    )
        return None

    @staticmethod
    def _pick_candidate(
        q: str,
        candidates: list[tuple[str, ChannelFunction, ChannelSet]],
    ) -> tuple[str, ChannelFunction, ChannelSet]:
        """Positional tie-break for named-set matches (decision B, 2026-12-11).

        "open" → highest range (largest from_dmx), "closed" → lowest range;
        a query containing both words (pathological) resolves as "closed".
        Any other query keeps the first match in profile order.
        """
        if len(candidates) == 1:
            return candidates[0]
        has_open = "open" in q
        has_closed = "closed" in q
        if has_open and has_closed:
            # Pathological case: both words — "closed" wins (documented).
            return min(candidates, key=lambda c: c[2].from_dmx)
        if has_open:
            return max(candidates, key=lambda c: c[2].from_dmx)
        if has_closed:
            return min(candidates, key=lambda c: c[2].from_dmx)
        return candidates[0]


def _is_random(hay: str) -> bool:
    return "random" in hay or "rnd" in hay


def _to_int(value: str | None) -> int:
    return int(round(float(value))) if value is not None else 0


def parse_fixture_profile(xml: str) -> FixtureProfile:
    """Parse an MA2 fixture-type XML (string or file path) into a FixtureProfile."""
    if "<" not in xml:  # treat as a file path
        with open(xml, encoding="utf-8") as fh:
            xml = fh.read()
    root = ET.fromstring(xml)

    ftype = next(iter(_descendants(root, "FixtureType")), None)
    if ftype is None:
        raise ValueError("No <FixtureType> element found")

    functions: dict[str, list[ChannelFunction]] = {}
    features: dict[str, str] = {}
    for ct in _descendants(ftype, "ChannelType"):
        attr = ct.get("attribute")
        if not attr:
            continue
        if ct.get("feature"):
            features.setdefault(attr, ct.get("feature"))
        for cf in _children(ct, "ChannelFunction"):
            if cf.get("from") is None or cf.get("to") is None:
                continue
            raw_index = cf.get("index")
            sets = [
                ChannelSet(
                    name=cs.get("name") or "",
                    from_dmx=_to_int(cs.get("from_dmx")),
                    to_dmx=_to_int(cs.get("to_dmx")),
                )
                for cs in _children(cf, "ChannelSet")
            ]
            functions.setdefault(attr, []).append(
                ChannelFunction(
                    name=cf.get("name") or "",
                    subattribute=cf.get("subattribute") or "",
                    from_pct=float(cf.get("from")),
                    to_pct=float(cf.get("to")),
                    sets=sets,
                    index=int(raw_index) if raw_index not in (None, "") else None,
                )
            )

    return FixtureProfile(
        name=ftype.get("name") or "",
        mode=ftype.get("mode") or "",
        functions=functions,
        features=features,
    )


def per_type_values(
    profiles: dict[str, FixtureProfile],
    query: str,
    position: float = 0.5,
) -> dict[str, tuple[str, float]]:
    """Resolve ``query`` across multiple profiles.

    Returns ``{profile_key: (attribute, at_percent)}`` for every profile that
    supports the function (others are omitted) — exactly the per-type values
    needed to merge one logical preset across fixture types.
    """
    out: dict[str, tuple[str, float]] = {}
    for key, profile in profiles.items():
        resolved = profile.resolve(query, position=position)
        if resolved is not None:
            out[key] = resolved
    return out
