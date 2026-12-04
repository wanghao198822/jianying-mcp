# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Searchable 8-dimensional semantic catalog for verified Jianying effects and transitions."""

from __future__ import annotations

import json
import pathlib
from typing import Any

from .config import RuntimeConfig, get_config


def load_catalog(cfg: RuntimeConfig | None = None) -> list[dict[str, Any]]:
    """Load all semantic cards from packaged src/jianying_mcp/data/semantic_catalog.jsonl."""
    c = cfg or get_config()
    path = c.data_dir / "semantic_catalog.jsonl"
    if not path.is_file():
        return []
    cards: list[dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        cards.append(json.loads(ln))
    return cards


def find_card_by_name(name: str, cfg: RuntimeConfig | None = None) -> dict[str, Any] | None:
    """Return exact card entry by exact_search_name if present in catalog."""
    target = name.strip()
    for card in load_catalog(cfg):
        if (card.get("exact_search_name") or "").strip() == target:
            return card
    return None


def search_catalog(
    query: str = "",
    kind: str | None = None,
    category: str | None = None,
    entitlement: str | None = None,
    safe_subtitles_only: bool = False,
    hazard_free_only: bool = False,
    limit: int = 20,
    cfg: RuntimeConfig | None = None,
) -> dict[str, Any]:
    """Query verified zero-video semantic cards by keyword, kind, safety, and entitlement."""
    c = cfg or get_config()
    cards = load_catalog(c)
    tokens = [tok.lower() for tok in query.strip().split() if tok.strip()]

    eff_entitlement = entitlement
    free_values = {"free", "free_verified"}
    if not c.allow_paid and eff_entitlement is None:
        eff_entitlement = "free"

    matches: list[dict[str, Any]] = []
    for card in cards:
        if kind and card.get("kind") != kind:
            continue
        if category and category.lower() not in (card.get("category") or "").lower():
            continue
        card_ent = card.get("entitlement")
        if eff_entitlement:
            if eff_entitlement == "free":
                if card_ent not in free_values:
                    continue
            elif card_ent != eff_entitlement:
                continue
        safety = card.get("frame_and_subtitle_safety") or {}
        if safe_subtitles_only and safety.get("lower_third_intrusion") != "safe":
            continue
        if hazard_free_only and (card.get("verified_hazards") or []):
            continue
        if tokens:
            vo = card.get("visual_operator") or {}
            ac = card.get("audio_coupling") or {}
            blob = " ".join(
                [
                    str(card.get("card_id", "")),
                    str(card.get("exact_search_name", "")),
                    str(card.get("category", "")),
                    str(card.get("kind", "")),
                    str(vo.get("primary_mechanism", "")),
                    str(vo.get("ai_plain_description", "")),
                    str(vo.get("color_cast", "")),
                    str(card.get("subject_dependency", "")),
                    str(ac.get("note", "")),
                    " ".join(str(t) for t in (card.get("editing_intent_tags") or [])),
                    " ".join(str(h) for h in (card.get("verified_hazards") or [])),
                ]
            ).lower()
            if not all(tok in blob for tok in tokens):
                continue
        matches.append(card)

    cap = max(1, min(100, int(limit)))
    return {
        "total_catalog_cards": len(cards),
        "matched_count": len(matches),
        "returned_count": min(len(matches), cap),
        "allow_paid": c.allow_paid,
        "cards": matches[:cap],
    }


def read_catalog_resource(kind: str, cfg: RuntimeConfig | None = None) -> str:
    """Return formatted JSON payload for MCP catalog resources."""
    c = cfg or get_config()
    cards = [card for card in load_catalog(c) if card.get("kind") == kind]
    return json.dumps(
        {
            "kind": kind,
            "count": len(cards),
            "cards": cards,
        },
        ensure_ascii=False,
        indent=2,
    )
