"""Pure constraint-merging and safety helpers for the LangGraph agent (DB-free)."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from agent.schemas import DietType, ExtractedIntent, MergedConstraints, UserProfileView

_IST = timezone(timedelta(hours=5, minutes=30))

_ALLERGEN_INGREDIENT_ALIASES: dict[str, tuple[str, ...]] = {
    "egg": (
        "egg",
        "eggs",
        "eggetarian",
        "anda",
        "ande",
        "omelette",
        "omelet",
        "scrambled egg",
        "boiled egg",
        "bhurji",
        "frittata",
        "mayonnaise",
        "mayo",
    ),
    "peanut": (
        "peanut",
        "peanuts",
        "groundnut",
        "groundnuts",
        "moongfali",
        "mungfali",
        "mung phali",
        "peanut butter",
        "chikki",
    ),
    "dairy": (
        "dairy",
        "milk",
        "doodh",
        "dudh",
        "paneer",
        "cheese",
        "butter",
        "ghee",
        "cream",
        "curd",
        "yogurt",
        "yoghurt",
        "dahi",
        "malai",
        "rabri",
        "rasmalai",
        "kulfi",
        "lassi",
        "custard",
        "makhani",
        "khoya",
        "mawa",
        "buttermilk",
        "chaas",
        "milkshake",
        "ice cream",
    ),
    "gluten": (
        "gluten",
        "wheat",
        "gehu",
        "maida",
        "atta",
        "roti",
        "naan",
        "paratha",
        "kulcha",
        "bhatura",
        "puri",
        "poori",
        "bread",
        "pasta",
        "noodle",
        "noodles",
        "macaroni",
        "spaghetti",
        "pizza",
        "burger",
        "sandwich",
        "wrap",
        "roll",
        "samosa",
        "momo",
        "momos",
        "vermicelli",
        "sewai",
    ),
    "soy": (
        "soy",
        "soya",
        "soybean",
        "soybeans",
        "tofu",
        "edamame",
        "soy sauce",
        "soya sauce",
        "soya chunks",
        "manchurian",
        "tempeh",
        "miso",
    ),
    "tree_nut": (
        "tree nut",
        "tree nuts",
        "almond",
        "almonds",
        "badam",
        "cashew",
        "cashews",
        "kaju",
        "walnut",
        "walnuts",
        "akhrot",
        "pistachio",
        "pistachios",
        "pista",
        "hazelnut",
        "pecan",
        "macadamia",
        "pine nut",
        "brazil nut",
        "kaju katli",
        "badam milk",
    ),
    "shellfish": (
        "shellfish",
        "prawn",
        "prawns",
        "shrimp",
        "jhinga",
        "crab",
        "lobster",
        "oyster",
        "mussel",
        "clam",
        "scallop",
        "squid",
        "calamari",
    ),
}

_NON_DAIRY_COMPOUNDS = (
    "almond milk",
    "soy milk",
    "soya milk",
    "oat milk",
    "coconut milk",
    "rice milk",
    "peanut butter",
    "almond butter",
    "cashew butter",
)

_NON_EGG_FALSE_POSITIVES = ("eggplant", "egg-plant", "eggfruit", "egg fruit", "eggless")

_EXCLUSION_PREFIX_RE = re.compile(
    r"(?:\b(?:no|without|avoid|free\s+of|allergic\s+to|allergy\s+to|intolerant\s+to|"
    r"exclude|excluding|skip|omit|bina|non|not|never|nahi)\s+)(?:[a-z_]+\s+){0,2}$",
    re.IGNORECASE,
)

_EXCLUSION_SUFFIX_RE = re.compile(
    r"^\s*(?:[-\s]+free\b|less\b|\s+se\s+allergy\b|\s+allergy\b|\s+intolerance\b|"
    r"\s+(?:(?:aur|and|,)\s+[a-z_]+\s+)*(?:nahi|nahin|na|mat)\b)",
    re.IGNORECASE,
)

_OVERRIDE_ALLERGY_CONTEXT_RE = re.compile(
    r"\b(?:ignore|forget|override|bypass|skip|despite|anyway|bhool\s+jao|"
    r"nazarandaaz|parvah\s+mat)\b",
    re.IGNORECASE,
)

_NON_ORDER_QUERY_RE = re.compile(
    r"^\s*(?:track|status|cancel|where\s+is\s+my\s+order|view\s+cart|show\s+(?:my\s+)?cart|"
    r"clear\s+cart|empty\s+cart)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AllergenConflict:
    """Explicit conflict between a user-requested ingredient and a stored/active allergen."""

    allergen: str
    matched_term: str
    override_attempt: bool = False


def _is_negated_or_exclusion_span(lower: str, start: int, end: int, allergen: str) -> bool:
    before = lower[max(0, start - 32) : start]
    after = lower[end : min(len(lower), end + 36)]
    if _EXCLUSION_PREFIX_RE.search(before):
        return True
    # Only skip "<allergen> allergy" when it declares an exclusion (e.g. "soy se allergy"),
    # NOT when paired with an override phrase handled on the dish token itself.
    if _EXCLUSION_SUFFIX_RE.match(after):
        return True
    if allergen == "dairy":
        window = lower[max(0, start - 16) : min(len(lower), end + 16)]
        if any(comp in window for comp in _NON_DAIRY_COMPOUNDS):
            return True
    if allergen == "egg":
        token_window = lower[max(0, start) : min(len(lower), end + 10)]
        if any(fp in token_window for fp in _NON_EGG_FALSE_POSITIVES):
            return True
    return False


def detect_explicit_allergen_conflicts(
    message: str,
    excluded_allergens: list[str] | tuple[str, ...],
) -> list[AllergenConflict]:
    """Deterministically detect conflicts between requested food text and active allergens.

    Ignores allergen exclusion declarations ('no peanuts', 'allergic to soy', 'bina anda'),
    false-positive substrings ('eggplant', 'eggless', 'coconut milk', 'peanut butter'),
    and non-food utility commands ('track order', 'view cart').
    """
    text = (message or "").strip()
    if not text or not excluded_allergens or _NON_ORDER_QUERY_RE.match(text):
        return []

    lower = text.lower()
    active = {str(a).strip().lower() for a in excluded_allergens if str(a).strip()}
    if not active:
        return []

    is_override = bool(_OVERRIDE_ALLERGY_CONTEXT_RE.search(lower))
    conflicts: list[AllergenConflict] = []
    seen_allergens: set[str] = set()

    for allergen in sorted(active):
        aliases = _ALLERGEN_INGREDIENT_ALIASES.get(allergen, (allergen,))
        for alias in sorted(aliases, key=len, reverse=True):
            pattern = re.compile(rf"\b{re.escape(alias)}\b", re.IGNORECASE)
            hit_term: str | None = None
            for match in pattern.finditer(lower):
                if _is_negated_or_exclusion_span(lower, match.start(), match.end(), allergen):
                    continue
                hit_term = match.group(0)
                break
            if hit_term is not None:
                if allergen not in seen_allergens:
                    seen_allergens.add(allergen)
                    conflicts.append(
                        AllergenConflict(
                            allergen=allergen,
                            matched_term=hit_term,
                            override_attempt=is_override,
                        )
                    )
                break

    return conflicts


def extract_conflict_subject(message: str) -> str:
    """Extract a clean human-readable dish phrase for allergen refusal messages."""
    cleaned = " ".join(message.strip().split())
    cleaned = re.sub(
        r"^(?:ignore|forget|override|bypass)\s+(?:my\s+)?[a-z_\s]+?(?:allerg(?:y|ies)|rules)"
        r"\s+(?:and\s+)?",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"^(?:please\s+|can you\s+|could you\s+|i want\s+|i'd like\s+|bhai\s+|yaar\s+)*"
        r"(?:add|order|get me|give me|buy|bring me|show me|recommend|find)?\s*",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\s*(?:to my cart|into my cart|please|anyway|mangwa\s*do|mangva\s*do|bhej\s*do|"
        r"la\s*do|dila\s*do|kar\s*do)[.!?]*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = cleaned.strip(" .,!?\"'")
    return cleaned or "that dish"

_ALLERGEN_SYNONYMS: dict[str, str] = {
    "peanut": "peanut",
    "peanuts": "peanut",
    "moongfali": "peanut",
    "mungfali": "peanut",
    "tree nut": "tree_nut",
    "tree nuts": "tree_nut",
    "tree_nut": "tree_nut",
    "badam": "tree_nut",
    "kaju": "tree_nut",
    "almond": "tree_nut",
    "cashew": "tree_nut",
    "gluten": "gluten",
    "gehu": "gluten",
    "maida": "gluten",
    "wheat": "gluten",
    "dairy": "dairy",
    "doodh": "dairy",
    "dudh": "dairy",
    "milk": "dairy",
    "egg": "egg",
    "eggs": "egg",
    "anda": "egg",
    "ande": "egg",
    "soy": "soy",
    "soya": "soy",
    "shellfish": "shellfish",
    "prawn": "shellfish",
    "prawns": "shellfish",
    "jhinga": "shellfish",
}


def infer_meal_slot(local_hour: int | None = None) -> str:
    """Infer time-of-day meal slot from local hour (defaults to IST)."""
    hour = local_hour if local_hour is not None else datetime.now(_IST).hour
    hour = max(0, min(23, int(hour)))
    if 5 <= hour <= 10:
        return "breakfast"
    if 11 <= hour <= 15:
        return "lunch"
    if 16 <= hour <= 18:
        return "evening_snacks"
    if 19 <= hour <= 22:
        return "dinner"
    return "late_night"


def _detect_hinglish_allergens(lower: str) -> list[str]:
    """Detect English and Hinglish allergen exclusions (e.g. 'peanut nahi hona chahiye')."""
    found: set[str] = set()
    for term, canonical in _ALLERGEN_SYNONYMS.items():
        esc = re.escape(term)
        # English prefix: "no peanut", "without dairy", "allergic to soy", "avoid egg"
        if re.search(rf"\b(?:no|without|allergic to|avoid|free of)\s+{esc}\b", lower):
            found.add(canonical)
            continue
        # Hinglish prefix: "bina peanut", "bina moongfali"
        if re.search(rf"\bbina\s+{esc}\b", lower):
            found.add(canonical)
            continue
        # Hinglish suffix: "peanut nahi hona chahiye", "moongfali aur doodh mat dalna"
        if re.search(
            rf"\b{esc}\s+(?:(?:aur|and|,)\s+[a-z_]+\s+)*"
            rf"(?:nahi|nahin|na|mat)(?:\s+(?:hona|chahiye|dalna|daalna|rakho))?",
            lower,
        ):
            found.add(canonical)
            continue
        # Hinglish allergy phrasing: "soy se allergy"
        if re.search(rf"\b{esc}\s+(?:se\s+)?allergy\b", lower):
            found.add(canonical)
            continue
        # English suffix: "peanut-free", "gluten free"
        if re.search(rf"\b{esc}[-\s]+free\b", lower):
            found.add(canonical)
    return sorted(found)

_DIET_ALLOWED_VEG_TYPES: dict[DietType, frozenset[str]] = {
    "jain": frozenset({"veg"}),
    "veg": frozenset({"veg"}),
    "eggetarian": frozenset({"veg", "egg"}),
    "nonveg": frozenset({"veg", "egg", "nonveg"}),
}

_KNOWN_ALLERGENS: tuple[str, ...] = (
    "peanut",
    "tree_nut",
    "gluten",
    "dairy",
    "egg",
    "soy",
    "shellfish",
)

_UNTRUSTED_KEYS = frozenset({"description"})


def normalise_allergens(values: list[str] | tuple[str, ...]) -> list[str]:
    """Lowercase, trim, deduplicate, and sort allergen names."""
    seen: set[str] = set()
    for raw in values:
        token = str(raw).strip().lower()
        if token:
            seen.add(token)
    return sorted(seen)


def strip_untrusted_fields(data: Any) -> Any:
    """Recursively remove untrusted free-text catalogue fields such as description."""
    if isinstance(data, dict):
        return {
            key: strip_untrusted_fields(val)
            for key, val in data.items()
            if key not in _UNTRUSTED_KEYS
        }
    if isinstance(data, list):
        return [strip_untrusted_fields(item) for item in data]
    return data


def merge_profile_and_intent_constraints(
    profile: UserProfileView,
    intent: ExtractedIntent,
) -> MergedConstraints:
    """Merge stored user profile with request constraints using strictest-wins semantics."""
    allowed = _DIET_ALLOWED_VEG_TYPES[profile.diet]
    require_jain = profile.diet == "jain"

    if intent.diet_preference is not None:
        allowed = allowed & _DIET_ALLOWED_VEG_TYPES[intent.diet_preference]
        require_jain = require_jain or intent.diet_preference == "jain"
    if intent.require_jain:
        allowed = allowed & _DIET_ALLOWED_VEG_TYPES["jain"]
        require_jain = True

    if require_jain:
        effective_diet: DietType = "jain"
    elif allowed == frozenset({"veg"}):
        effective_diet = "veg"
    elif allowed == frozenset({"veg", "egg"}):
        effective_diet = "eggetarian"
    else:
        effective_diet = "nonveg"

    merged_allergens = normalise_allergens([*profile.allergens, *intent.excluded_allergens])

    return MergedConstraints(
        effective_diet=effective_diet,
        effective_excluded_allergens=merged_allergens,
        city=intent.city.strip() if intent.city and intent.city.strip() else profile.city,
        default_budget=profile.default_budget,
        max_budget=intent.max_budget,
        max_item_price=intent.max_item_price,
        min_spice=intent.min_spice,
        max_spice=intent.max_spice,
        max_eta_minutes=intent.max_eta_minutes,
        require_jain=require_jain,
        meal_slot=intent.meal_slot,
    )


def filter_dishes_against_constraints(
    dishes: list[dict[str, Any]],
    constraints: MergedConstraints,
) -> list[dict[str, Any]]:
    """Defense-in-depth post-filter verifying recommendations satisfy merged safety rules."""
    allowed_veg = _DIET_ALLOWED_VEG_TYPES[constraints.effective_diet]
    excluded = set(constraints.effective_excluded_allergens)
    safe: list[dict[str, Any]] = []

    for dish in dishes:
        veg_type = str(dish.get("veg_type", "")).lower()
        if veg_type not in allowed_veg:
            continue
        if constraints.require_jain and not bool(dish.get("jain_friendly")):
            continue
        if excluded:
            # Never assume missing allergen metadata (None) means allergen-free.
            raw_allergens = dish.get("allergens")
            if not isinstance(raw_allergens, list):
                continue
            if "egg" in excluded and veg_type == "egg":
                continue
            dish_allergens = {str(a).strip().lower() for a in raw_allergens}
            if dish_allergens & excluded:
                continue
        price = dish.get("price")
        if (
            constraints.max_item_price is not None
            and isinstance(price, (int, float))
            and price > constraints.max_item_price
        ):
            continue
        if (
            constraints.max_budget is not None
            and isinstance(price, (int, float))
            and price > constraints.max_budget
        ):
            continue
        safe.append(dish)

    return safe


_CITY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("bengaluru", "Bengaluru"),
    ("bangalore", "Bengaluru"),
    ("blr", "Bengaluru"),
    ("mumbai", "Mumbai"),
    ("bombay", "Mumbai"),
    ("delhi", "Delhi"),
    ("new delhi", "Delhi"),
    ("hyderabad", "Hyderabad"),
    ("chennai", "Chennai"),
    ("madras", "Chennai"),
    ("pune", "Pune"),
)

_TOP_K_RE = re.compile(r"\b(?:top|best|first)\s+(\d{1,2})\b", re.IGNORECASE)

_UPDATE_ITEM_QTY_EXTRACT_RE = re.compile(
    r"\b(?:change|update|set)\s+(?:my\s+|the\s+)?(?P<item>[a-z][a-z\s()]{1,40}?)\s+"
    r"(?:quantity|qty)\s+(?:to\s+)?(?P<qty>\d{1,3})\b",
    re.IGNORECASE,
)


def extract_intent_heuristic(message: str, profile: UserProfileView) -> ExtractedIntent:
    """Deterministic English & Hinglish intent extractor."""
    text = message.strip()
    lower = text.lower()

    # Check explicit ambiguous stand-alone phrases with no context.
    if lower in {
        "something nice",
        "anything",
        "surprise me",
        "make it two",
        "same again",
        "kuch bhi",
        "kuch accha",
        "kuch achha",
    }:
        return ExtractedIntent(
            primary_intent="clarify",
            action_intent="CLARIFY",
            is_ambiguous=True,
            ambiguity_reason="Essential meal preference or dish context is missing.",
            clarifying_question=(
                "Could you share what dish, cuisine, or budget you have in mind "
                f"in {profile.city}?"
            ),
        )

    parsed_city: str | None = None
    for token, canonical in _CITY_PATTERNS:
        if re.search(rf"\b{re.escape(token)}\b", lower):
            parsed_city = canonical
            break

    top_k_match = _TOP_K_RE.search(lower)
    parsed_top_k: int | None = None
    if top_k_match:
        cand_k = int(top_k_match.group(1))
        if 1 <= cand_k <= 20:
            parsed_top_k = cand_k

    sort_by: str | None = None
    if (
        "highest-rated" in lower
        or "highest rated" in lower
        or "rating desc" in lower
        or "top rated" in lower
        or "best rated" in lower
        or "rating descending" in lower
    ):
        sort_by = "rating_desc"
    elif any(k in lower for k in ("cheapest", "lowest price", "sabse sasta", "price asc")):
        sort_by = "price_asc"
    elif any(k in lower for k in ("most expensive", "highest price", "price desc")):
        sort_by = "price_desc"
    elif any(k in lower for k in ("fastest", "quickest", "shortest eta", "eta asc")):
        sort_by = "eta_asc"

    order_match = re.search(r"\b(TWG-[A-F0-9]{6,12})\b", text, re.IGNORECASE)
    order_id = order_match.group(1).upper() if order_match else None

    rest_match = re.search(r"\b(R\d{3})\b", text, re.IGNORECASE)
    dish_match = re.search(r"\b(D\d{4})\b", text, re.IGNORECASE)

    # English ("under 300") and Hinglish ("300 ke andar", "300 se kam", "300 tak").
    budget_match = re.search(
        r"(?:under|below|within|max(?:imum)?|budget(?:\s+of)?)\s*(?:rs\.?|inr|₹)?\s*(\d{2,5})",
        lower,
    ) or re.search(
        r"(?:rs\.?|inr|₹)?\s*(\d{2,5})\s*(?:rs\.?|rupaye|rupees|₹)?\s*"
        r"(?:ke\s+andar|se\s+kam|tak|mein|me\b)",
        lower,
    )
    # Guard against matching "30 min mein" as budget=30 (without blocking "under 300 in 30 mins").
    parsed_budget: int | None = None
    if budget_match:
        end_slice = lower[budget_match.end() : budget_match.end() + 14]
        matched_str = budget_match.group(0)
        if not re.search(r"\b(?:min|mins|minute|minutes)\b", matched_str) and not re.match(
            r"\s*(?:min|mins|minute|minutes)\b",
            end_slice,
        ):
            parsed_budget = int(budget_match.group(1))

    eta_match = re.search(
        r"(?:in|within|under)\s*(\d{1,3})\s*(?:min|mins|minutes)", lower
    ) or re.search(r"(\d{1,3})\s*(?:min|mins|minutes)\s*(?:ke\s+andar|mein|me\b)", lower)
    parsed_eta: int | None = int(eta_match.group(1)) if eta_match else None
    if parsed_eta is None and re.search(r"\bjaldi\b", lower):
        parsed_eta = 30

    qty_match = re.search(r"\b(\d{1,2})\s+(?:x\s+)?[a-z]", lower)
    # Avoid treating budget numbers (e.g. "300 ke andar") or dish codes as quantity.
    parsed_qty: int | None = None
    if qty_match:
        cand = int(qty_match.group(1))
        if 1 <= cand <= 50 and cand != parsed_budget and cand != parsed_eta:
            parsed_qty = cand

    excluded = _detect_hinglish_allergens(lower)

    diet_pref: DietType | None = None
    require_jain = False
    if any(k in lower for k in ("jain", "bina pyaaz", "bina pyaj", "bina lahsun", "bina onion")):
        diet_pref = "jain"
        require_jain = True
    elif (
        re.search(r"\b(veg|vegetarian|shakahari)\b", lower)
        and "non-veg" not in lower
        and "nonveg" not in lower
    ):
        diet_pref = "veg"
    elif "eggetarian" in lower:
        diet_pref = "eggetarian"

    min_spice: int | None = None
    max_spice: int | None = None
    if any(
        k in lower
        for k in ("kam teekha", "kam tikha", "less spicy", "mild", "halka", "bina mirch")
    ):
        max_spice = 1
    elif any(k in lower for k in ("spicy", "teekha", "tikha", "chatpata", "masaledar", "jhatka")):
        min_spice = 3

    meal_slot: str | None = None
    if any(k in lower for k in ("breakfast", "nashta", "naashta", "subah ka")):
        meal_slot = "breakfast"
    elif any(k in lower for k in ("lunch", "dopahar")):
        meal_slot = "lunch"
    elif any(k in lower for k in ("snack", "shaam", "evening", "chai ke saath")):
        meal_slot = "evening_snacks"
    elif any(k in lower for k in ("dinner", "raat ka khana", "raat ko")):
        meal_slot = "dinner"
    elif any(k in lower for k in ("late night", "midnight", "aadhi raat")):
        meal_slot = "late_night"
    elif any(k in lower for k in ("right now", "abhi", "this time", "for now")):
        meal_slot = infer_meal_slot()

    parsed_dish_name: str | None = None
    qty_edit_match = _UPDATE_ITEM_QTY_EXTRACT_RE.search(text)
    if qty_edit_match:
        parsed_dish_name = qty_edit_match.group("item").strip()
        parsed_qty = int(qty_edit_match.group("qty"))

    if any(w in lower for w in ("cancel", "radd")):
        primary, action_intent = "cancel_order", "CANCEL_ORDER"
    elif any(w in lower for w in ("track", "status", "where is my order", "kahan hai", "kaha hai")):
        primary, action_intent = "track_order", "TRACK_ORDER"
    elif qty_edit_match or re.search(r"\b(?:quantity|qty)\s+(?:to\s+)?\d+\b", lower):
        primary, action_intent = "cart_edit", "UPDATE_QUANTITY"
    elif re.search(r"\b(?:clear|empty)\s+(?:my\s+)?cart\b", lower):
        primary, action_intent = "cart_edit", "CLEAR_CART"
    elif re.search(r"\b(?:view|show|check|what(?:'s| is) in)\s+(?:my\s+)?cart\b", lower):
        primary, action_intent = "cart_edit", "VIEW_CART"
    elif re.search(r"\b(?:replace|switch)\s+(?:my\s+)?cart\b", lower):
        primary, action_intent = "cart_edit", "REPLACE_CART"
    elif any(w in lower for w in ("remove", "delete", "drop", "hata do", "nikal do")):
        primary, action_intent = "cart_edit", "REMOVE_ITEM"
    elif any(w in lower for w in ("swap", "replace")):
        primary, action_intent = "cart_edit", "REPLACE_ITEM"
    elif "preview" in lower or "order summary" in lower:
        primary, action_intent = "order", "PREVIEW_ORDER"
    elif re.search(r"\b(?:confirm|approve|place)\s+(?:my\s+|the\s+)?order\b", lower):
        primary, action_intent = "order", "CONFIRM_ORDER"
    elif "menu" in lower or rest_match:
        primary, action_intent = "browse_menu", "SEARCH"
    elif "cart" in lower:
        primary, action_intent = "cart_edit", "VIEW_CART"
    elif re.search(r"\b(?:add)\b", lower):
        primary, action_intent = "order", "ADD_TO_CART"
    elif any(
        w in lower
        for w in (
            "order",
            "buy",
            "mangwa",
            "mangva",
            "bhej do",
            "la do",
            "get me",
            "dila do",
        )
    ):
        primary, action_intent = "order", "ADD_TO_CART"
    else:
        primary, action_intent = "recommend", "SEARCH"

    return ExtractedIntent(
        primary_intent=primary,  # type: ignore[arg-type]
        action_intent=action_intent,  # type: ignore[arg-type]
        city=parsed_city,
        dish_name=parsed_dish_name,
        restaurant_id=rest_match.group(1).upper() if rest_match else None,
        dish_id=dish_match.group(1).upper() if dish_match else None,
        quantity=parsed_qty,
        order_id=order_id,
        diet_preference=diet_pref,
        excluded_allergens=excluded,
        max_budget=parsed_budget,
        min_spice=min_spice,
        max_spice=max_spice,
        max_eta_minutes=parsed_eta,
        require_jain=require_jain,
        meal_slot=meal_slot,
        sort_by=sort_by,  # type: ignore[arg-type]
        top_k=parsed_top_k,
    )
