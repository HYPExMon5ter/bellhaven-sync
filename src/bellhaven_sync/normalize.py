"""Normalization used for comparing website records against CRM records."""

from __future__ import annotations

import re
from dataclasses import dataclass

_STREET_WORDS = {
    "street": "st",
    "avenue": "ave",
    "av": "ave",
    "road": "rd",
    "boulevard": "blvd",
    "drive": "dr",
    "lane": "ln",
    "court": "ct",
    "place": "pl",
    "square": "sq",
    "parkway": "pkwy",
    "highway": "hwy",
    "terrace": "ter",
    "circle": "cir",
    "pk": "pike",
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
    "northwest": "nw",
    "northeast": "ne",
    "southwest": "sw",
    "southeast": "se",
    "saint": "st",
}

# Website care offerings -> CRM care_type picklist values.
CARE_TYPE_MAP = {
    "assisted living": "Assisted Living",
    "memory support": "Memory Care",
    "memory care": "Memory Care",
    "short-term rehabilitation & nursing": "Skilled Nursing",
    "skilled nursing": "Skilled Nursing",
    "independent living": "Independent Living",
}


def _tokens(text: str) -> list[str]:
    text = text.lower().replace("&", " and ")
    return re.findall(r"[a-z0-9]+", text)


@dataclass(frozen=True)
class Street:
    number: str
    name: str
    is_po_box: bool


def parse_street(street: str) -> Street:
    tokens = [_STREET_WORDS.get(t, t) for t in _tokens(street)]
    if tokens[:2] in (["po", "box"], ["p", "o"]):
        return Street(number="", name=" ".join(tokens), is_po_box=True)
    if tokens and tokens[0].isdigit():
        return Street(number=tokens[0], name=" ".join(tokens[1:]), is_po_box=False)
    return Street(number="", name=" ".join(tokens), is_po_box=False)


def normalize_street(street: str) -> str:
    s = parse_street(street)
    return f"{s.number} {s.name}".strip()


def normalize_city(city: str) -> str:
    return " ".join(_tokens(city))


def zip5(zip_code: str) -> str:
    return re.sub(r"\D", "", zip_code)[:5]


def normalize_name(name: str) -> str:
    return " ".join(t for t in _tokens(name) if t != "the")


def normalize_person(name: str) -> str:
    return " ".join(_tokens(name))


def digits(phone: str) -> str:
    return re.sub(r"\D", "", phone)[-10:]


def care_types_for(offerings: tuple[str, ...]) -> list[str]:
    """CRM care types implied by the website's offerings, in website order."""
    result: list[str] = []
    for offering in offerings:
        mapped = CARE_TYPE_MAP.get(offering.strip().lower())
        if mapped and mapped not in result:
            result.append(mapped)
    return result
