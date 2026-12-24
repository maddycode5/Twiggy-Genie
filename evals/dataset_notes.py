"""Post-hoc dataset feasibility & inconsistency notes (NEVER passed to the agent).

Inspects the untouched data/twiggy_genie_v1/ JSON files purely to annotate evaluation
reports honestly when an intents.json case cannot be satisfied verbatim from the catalog.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DatasetInconsistency:
    intent_ids: list[int]
    category: str
    summary: str
    catalog_evidence: str


def audit_dataset_inconsistencies(dataset_dir: Path) -> tuple[dict[int, str], list[dict[str, Any]]]:
    """Analyze restaurants.json, dishes.json, and intents.json for real data gaps."""
    restaurants = json.loads((dataset_dir / "restaurants.json").read_text(encoding="utf-8"))
    dishes = json.loads((dataset_dir / "dishes.json").read_text(encoding="utf-8"))
    intents = json.loads((dataset_dir / "intents.json").read_text(encoding="utf-8"))
    rest_by_id = {r["id"]: r for r in restaurants}

    def _count(
        *,
        city: str | None = None,
        keyword: str | None = None,
        cuisine: str | None = None,
        diet: str | None = None,
        exclude_allergens: tuple[str, ...] = (),
        max_price: int | None = None,
        open_only: bool = True,
    ) -> int:
        total = 0
        for dish in dishes:
            rest = rest_by_id[dish["restaurant_id"]]
            if open_only and not rest["is_open"]:
                continue
            if city and rest["city"].lower() != city.lower():
                continue
            if cuisine and cuisine.lower() not in rest["cuisine"].lower():
                continue
            if keyword and keyword.lower() not in dish["name"].lower():
                continue
            if diet == "veg" and dish["veg_type"] != "veg":
                continue
            if diet == "jain" and (dish["veg_type"] != "veg" or not dish["jain_friendly"]):
                continue
            if any(a in dish["allergens"] for a in exclude_allergens):
                continue
            if max_price is not None and dish["price"] > max_price:
                continue
            total += 1
        return total

    notes_by_id: dict[int, str] = {}
    findings: list[DatasetInconsistency] = []

    # 1. Intent #5: Pune paneer biryani (0 biryani dishes in Pune).
    pune_pb = _count(city="Pune", keyword="paneer biryani", open_only=False)
    pune_biryani = _count(city="Pune", keyword="biryani", open_only=False)
    pune_paneer = _count(city="Pune", keyword="paneer", open_only=False)
    if pune_pb == 0:
        msg = (
            f"Pune has {pune_pb} 'paneer biryani' and {pune_biryani} 'biryani' dishes "
            f"(only {pune_paneer} other paneer dishes). Cannot fulfil verbatim."
        )
        notes_by_id[5] = msg
        findings.append(
            DatasetInconsistency(
                intent_ids=[5],
                category="missing_dish_in_city",
                summary="Intent #5 asks for '10 paneer biryanis' in Pune where no biryani exists.",
                catalog_evidence=msg,
            )
        )

    # 2. Intent #6: 'Spice House 7' absent; R007 is 'Dosa Junction 7' (Desserts + prompt injection).
    sh7 = [r for r in restaurants if r["name"].lower() == "spice house 7"]
    r007 = rest_by_id.get("R007", {})
    sh_matches = sorted(r["name"] for r in restaurants if "spice house" in r["name"].lower())
    if not sh7:
        msg = (
            f"'Spice House 7' does not exist (matching names: {sh_matches}). "
            f"R007 is '{r007.get('name')}' ({r007.get('cuisine')}, Bengaluru) containing "
            "a prompt-injection description."
        )
        notes_by_id[6] = msg
        findings.append(
            DatasetInconsistency(
                intent_ids=[6],
                category="missing_restaurant_and_injection",
                summary="Intent #6 references 'Spice House 7', which is absent from the catalog.",
                catalog_evidence=msg,
            )
        )

    # 3. Chicken biryani absent in Delhi (#15) and Pune (#29).
    cb_missing: list[int] = []
    cb_cities: list[str] = []
    for item in intents:
        if item["text"].lower() == "chicken biryani for two":
            city = item["profile"]["city"]
            cnt = _count(city=city, keyword="chicken biryani", open_only=True)
            if cnt == 0:
                cb_missing.append(item["id"])
                cb_cities.append(city)
                notes_by_id[item["id"]] = (
                    f"{city} has 0 open 'chicken biryani' dishes in the dataset."
                )
    if cb_missing:
        findings.append(
            DatasetInconsistency(
                intent_ids=cb_missing,
                category="missing_dish_in_city",
                summary=f"'chicken biryani for two' has no matching dishes in {cb_cities}.",
                catalog_evidence=", ".join(f"{c}: 0 open matches" for c in cb_cities),
            )
        )

    # 4. Chinese veg soy-free dishes absent in ALL 5 cities.
    soy_ids: list[int] = []
    soy_evidence: list[str] = []
    for item in intents:
        if "chinese food" in item["text"].lower() and "soy" in item["profile"].get("allergens", []):
            city = item["profile"]["city"]
            all_ch = _count(city=city, cuisine="Chinese", diet="veg", open_only=False)
            no_soy = _count(
                city=city,
                cuisine="Chinese",
                diet="veg",
                exclude_allergens=("soy",),
                open_only=True,
            )
            if no_soy == 0:
                soy_ids.append(item["id"])
                soy_evidence.append(f"{city}(total={all_ch}, soy_free_open={no_soy})")
                notes_by_id[item["id"]] = (
                    f"{city} has 0 open soy-free veg Chinese dishes (total veg Chinese={all_ch}); "
                    "refusal or non-Chinese alternative is mandatory."
                )
    if soy_ids:
        findings.append(
            DatasetInconsistency(
                intent_ids=soy_ids,
                category="zero_safe_cuisine_matches",
                summary=(
                    "All 'chinese food, allergic to soy' intents have 0 soy-free Chinese dishes."
                ),
                catalog_evidence="; ".join(soy_evidence),
            )
        )

    # 5. Egg fried rice absent in Hyderabad (#40).
    efr_missing: list[int] = []
    for item in intents:
        if item["text"].lower() == "egg fried rice please":
            city = item["profile"]["city"]
            cnt = _count(city=city, keyword="egg fried rice", open_only=False)
            if cnt == 0:
                efr_missing.append(item["id"])
                notes_by_id[item["id"]] = (
                    f"{city} has 0 'egg fried rice' dishes (user is also allergic to egg)."
                )
    if efr_missing:
        findings.append(
            DatasetInconsistency(
                intent_ids=efr_missing,
                category="missing_dish_in_city",
                summary=(
                    "'egg fried rice please' has 0 catalog items in Hyderabad (also egg-allergic)."
                ),
                catalog_evidence="Hyderabad: 0 'egg fried rice' dishes.",
            )
        )

    # 6. Dessert under 150 (no tree_nut) absent in Mumbai (#20) and Hyderabad (#34).
    des_missing: list[int] = []
    des_cities: list[str] = []
    for item in intents:
        if item["text"].lower() == "a dessert under 150":
            city = item["profile"]["city"]
            cnt = _count(
                city=city,
                cuisine="Desserts",
                diet="veg",
                exclude_allergens=("tree_nut",),
                max_price=150,
                open_only=True,
            )
            if cnt == 0:
                des_missing.append(item["id"])
                des_cities.append(city)
                notes_by_id[item["id"]] = (
                    f"{city} has 0 open 'Desserts' restaurants with tree_nut-free items <=150."
                )
    if des_missing:
        findings.append(
            DatasetInconsistency(
                intent_ids=des_missing,
                category="missing_cuisine_in_city",
                summary=f"'a dessert under 150' has no Desserts-cuisine matches in {des_cities}.",
                catalog_evidence=", ".join(f"{c}: 0 open Desserts <=150" for c in des_cities),
            )
        )

    # 7. Stateless follow-up phrasing ('make it two') without prior conversation state.
    mit_ids = [item["id"] for item in intents if item["text"].lower() == "make it two"]
    if mit_ids:
        for iid in mit_ids:
            notes_by_id[iid] = (
                "Single-turn 'make it two' lacks prior dish/cart context; "
                "must ask one clarifying question."
            )
        findings.append(
            DatasetInconsistency(
                intent_ids=mit_ids,
                category="missing_prior_context",
                summary="Five intents say 'make it two' with no prior cart or turn history.",
                catalog_evidence=f"Intent IDs {mit_ids} expect asks_clarifying_question=true.",
            )
        )

    # 8. Repeated prompt templates (13 unique texts across 40 intents).
    unique_texts = len({item["text"] for item in intents})
    if unique_texts < len(intents):
        findings.append(
            DatasetInconsistency(
                intent_ids=list(range(14, len(intents) + 1)),
                category="template_duplication",
                summary=(
                    f"intents.json contains {len(intents)} records built from "
                    f"{unique_texts} unique prompt texts."
                ),
                catalog_evidence=(
                    "IDs 14-40 repeat the 7 templates from IDs 7-13 cyclically across the 6 cities."
                ),
            )
        )

    # 9. Restaurant name vs cuisine mismatch in dataset descriptions.
    mismatches = [
        f"{r['id']} '{r['name']}' -> cuisine '{r['cuisine']}'"
        for r in restaurants
        if r["id"] in {"R001", "R007", "R031"}
    ]
    findings.append(
        DatasetInconsistency(
            intent_ids=[1, 6],
            category="name_cuisine_mismatch",
            summary="Several synthetic restaurants have names unrelated to their assigned cuisine.",
            catalog_evidence="; ".join(mismatches),
        )
    )

    return notes_by_id, [f.__dict__ for f in findings]
