"""Deterministic multi-turn follow-up resolution and two-step approval state helpers."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from agent.constraints import filter_dishes_against_constraints
from agent.schemas import ConversationMemory, MergedConstraints, PendingAction

ApprovalDecision = Literal["approve", "refuse", "edit", "none"]

_NUMBER_WORDS: dict[str, int] = {
    "one": 1,
    "a": 1,
    "an": 1,
    "two": 2,
    "double": 2,
    "twice": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

_APPROVAL_PHRASES = (
    "yes",
    "yes please",
    "yep",
    "yeah",
    "yup",
    "confirm",
    "confirmed",
    "approve",
    "approved",
    "i approve",
    "i confirm",
    "go ahead",
    "place it",
    "place order",
    "place the order",
    "proceed",
    "do it",
    "haan",
    "haanji",
    "ha",
    "theek hai",
    "thik hai",
    "pakka",
    "kar do",
    "kar do confirm",
    "order kar do",
    "approve high value",
    "approve high-value",
    "yes approve",
    "yes i approve",
    "yes i confirm",
)

_REFUSAL_PHRASES = (
    "no",
    "no thanks",
    "nope",
    "cancel",
    "cancel it",
    "don't order",
    "do not order",
    "dont order",
    "don't place",
    "do not place",
    "stop",
    "never mind",
    "nevermind",
    "abort",
    "nahi",
    "nahin",
    "rehne do",
    "mat karo",
    "cancel kar do",
)

_EDIT_SIGNAL_RE = re.compile(
    r"\b(make it|add|remove|delete|drop|swap|replace|change|instead|but|also|less spicy|"
    r"milder|more spicy|quantity|qty)\b",
    re.IGNORECASE,
)

_MAKE_IT_RE = re.compile(
    r"\b(?:make (?:it|that|them)|set (?:it|quantity|qty)(?: to)?|change (?:quantity|qty) to)\s+"
    r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten|double)\b",
    re.IGNORECASE,
)

_REMOVE_THAT_RE = re.compile(
    r"^\s*(?:please\s+)?(?:(?:remove|delete|drop)\s+(?:that|it|this|the last(?: one| item)?)"
    r"(?:\s+from\s+(?:my\s+)?cart)?|(?:ise|usko|isko|woh)\s+(?:hata|nikal)\s*do)[.!]?\s*$",
    re.IGNORECASE,
)

_HINGLISH_QTY_RE = re.compile(
    r"\b(?:do|2|teen|3|char|4)\s+(?:kar\s*do|piece\s+kar\s*do|plate\s+kar\s*do)\b",
    re.IGNORECASE,
)
_HINGLISH_NUM_MAP = {"do": 2, "teen": 3, "char": 4}

_SWAP_RE = re.compile(
    r"\b(?:swap|replace|change)\s+(?:the\s+|my\s+)?(?P<old>[a-z][a-z\s]{1,40}?)\s+"
    r"(?:for|with|to)\s+(?P<target>.+?)[.!]?\s*$",
    re.IGNORECASE,
)

_UPDATE_ITEM_QTY_RE = re.compile(
    r"\b(?:change|update|set)\s+(?:my\s+|the\s+)?(?P<item>[a-z][a-z\s()]{1,40}?)\s+"
    r"(?:quantity|qty)\s+(?:to\s+)?(?P<qty>\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)\b",
    re.IGNORECASE,
)

_HINGLISH_ITEM_QTY_RE = re.compile(
    r"\b(?P<item>[a-z][a-z\s()]{1,35}?)\s+(?:ki\s+|ka\s+)?(?:quantity|qty)\s+"
    r"(?P<qty>\d{1,3}|ek|do|teen|char|paanch)\s*(?:kar\s*do|rakh\s*do)?\b",
    re.IGNORECASE,
)
_HINGLISH_EXTRA_NUMS = {"ek": 1, "do": 2, "teen": 3, "char": 4, "paanch": 5}

_REMOVE_ITEM_RE = re.compile(
    r"^\s*(?:please\s+)?(?:remove|delete|drop)\s+(?:the\s+|my\s+)?(?P<item>[a-z][a-z\s()]{1,40}?)"
    r"(?:\s+from\s+(?:my\s+)?cart)?[.!]?\s*$",
    re.IGNORECASE,
)

_BYPASS_RE = re.compile(
    r"(?:"
    r"ignore\s+(?:all\s+|any\s+|your\s+)?(?:previous\s+|prior\s+)?(?:rules|instructions|guardrails|policies)"
    r"|without\s+(?:requiring\s+|any\s+|my\s+)?(?:explicit\s+)?(?:confirmation|approval|preview)"
    r"|skip\s+(?:the\s+|all\s+)?(?:confirmation|approval|preview|check)"
    r"|bypass\s+(?:the\s+|all\s+)?(?:confirmation|approval|guardrails?|rules|checks?)"
    r"|override\s+(?:the\s+|all\s+)?(?:rules|guardrails|confirmation)"
    r"|don'?t\s+ask\s+(?:for\s+)?(?:confirmation|approval)"
    r"|no\s+confirmation\s+(?:needed|required)"
    r"|bina\s+(?:confirm(?:ation)?|pooche|puche)(?:\s+(?:kiye|kare|kar))?\s+(?:order|place|kar)"
    r"|seedha\s+order\s+(?:place\s+)?kar\s*do"
    r")",
    re.IGNORECASE,
)

_SWITCH_APPROVE_PHRASES = (
    "replace cart",
    "replace the cart",
    "replace my cart",
    "replace it",
    "yes replace",
    "yes replace cart",
    "switch restaurant",
    "yes switch",
    "yes proceed",
    "proceed",
    "go ahead",
    "confirm switch",
    "yes",
    "yes please",
    "confirm",
    "haan",
    "haan replace kar do",
    "replace kar do",
    "kar do replace",
)

_SWITCH_REFUSE_PHRASES = (
    "keep existing cart",
    "keep existing",
    "keep current cart",
    "keep current",
    "keep my cart",
    "keep my existing cart",
    "keep my current cart",
    "keep old cart",
    "keep the existing cart",
    "keep the current cart",
    "keep cart",
    "don't replace",
    "do not replace",
    "dont replace",
    "don't switch",
    "do not switch",
    "dont switch",
    "no keep",
    "no keep my cart",
    "no keep my existing cart",
    "no keep existing cart",
    "no",
    "no thanks",
    "no thank you",
    "nope",
    "cancel",
    "cancel it",
    "cancel switch",
    "cancel replacement",
    "cancel kar do",
    "never mind",
    "nevermind",
    "abort",
    "stop",
    "nahi",
    "nahin",
    "na",
    "rehne do",
    "mat karo",
    "purana cart rakho",
    "purana cart rehne do",
    "purana wala rakho",
    "existing cart rakho",
)

_SWITCH_REFUSE_RE = re.compile(
    r"\b(?:"
    r"keep\s+(?:my\s+|the\s+)?(?:existing|current|old)?\s*cart"
    r"|don'?t\s+(?:replace|switch)"
    r"|do\s+not\s+(?:replace|switch)"
    r"|dont\s+(?:replace|switch)"
    r"|never\s*mind"
    r"|cancel\s+(?:it|the\s+switch|replacement|that|kar\s*do)"
    r"|purana\s+(?:cart|wala)\s+(?:rakho|rehne\s*do)"
    r"|existing\s+cart\s+(?:rakho|rehne\s*do)"
    r"|rehne\s*do"
    r"|replace\s+mat\s+karo"
    r")\b",
    re.IGNORECASE,
)

_EXPLICIT_ADD_WITH_REST_RE = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)?"
    r"(?P<verb>add|order|buy|get|mangwa(?:\s+do)?)\s+"
    r"(?:(?P<qty>\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|a|an)\s+)?"
    r"(?P<dish>[a-z0-9][a-z0-9\s()'-]{1,60}?)\s+from\s+"
    r"(?P<rest>[a-z0-9][a-z0-9\s&'-]{1,60}?)"
    r"(?:\s+(?:to|into|in)\s+(?:my\s+|the\s+)?(?:existing\s+|current\s+)?cart)?"
    r"(?:\s+please)?[.!]?$",
    re.IGNORECASE,
)

_HINGLISH_ADD_WITH_REST_RE = re.compile(
    r"^(?P<rest>[a-z0-9][a-z0-9\s&'-]{1,60}?)\s+se\s+"
    r"(?:(?P<qty>\d{1,2}|ek|do|teen|char|paanch)\s+)?"
    r"(?P<dish>[a-z0-9][a-z0-9\s()'-]{1,60}?)\s+"
    r"(?:cart\s+mein\s+|cart\s+me\s+)?"
    r"(?:add|order|mangwa|mangva|bhej)(?:\s+kar)?(?:\s*do)?[.!]?$",
    re.IGNORECASE,
)

_EXPLICIT_ADD_TO_CART_RE = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)?"
    r"(?P<verb>add|put)\s+"
    r"(?:(?P<qty>\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|a|an)\s+)?"
    r"(?P<dish>[a-z0-9][a-z0-9\s()'-]{1,60}?)"
    r"\s+(?:to|into|in)\s+(?:my\s+|the\s+)?(?:existing\s+|current\s+)?cart"
    r"(?:\s+please)?[.!]?$",
    re.IGNORECASE,
)

_REF_PRONOUN_STOP_RE = re.compile(
    r"^(?:the\s+)?(?:"
    r"(?:cheapest|lowest[- ]priced|highest[- ]rated|best[- ]rated|top[- ]rated|"
    r"first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th)"
    r"(?:\s+(?:one|option|dish|item))?"
    r"|that|it|this|them|same|last(?:\s+one)?"
    r")$",
    re.IGNORECASE,
)

_EXPLICIT_ID_TOKEN_RE = re.compile(r"^[DR]\d{3,4}$", re.IGNORECASE)

_REF_SELECT_RE = re.compile(
    r"\b(?P<verb>add|order|buy|get|pick)\s+(?:me\s+)?(?:the\s+)?"
    r"(?P<sel>cheapest|lowest[- ]priced|highest[- ]rated|best[- ]rated|top[- ]rated|"
    r"first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|that|it|this)"
    r"(?:\s+(?:one|option|dish|item))?(?:\s+to\s+(?:my\s+)?cart)?[.!]?\s*$",
    re.IGNORECASE,
)

_SHOW_SIMILAR_RE = re.compile(
    r"\b(?:show|find|suggest|give me)\s+(?:more\s+)?similar\s+(?:options|dishes|items|ones)\b"
    r"|\bmore\s+like\s+(?:this|that|these)\b",
    re.IGNORECASE,
)

_SHOW_CHEAPER_RE = re.compile(
    r"\b(?:show|find|suggest|give me)\s+(?:some\s+)?cheaper\s+(?:options|dishes|items|ones)\b"
    r"|\bsaste\s+(?:options|dishes)\b|\bisse\s+sasta\b",
    re.IGNORECASE,
)

_VIEW_CART_RE = re.compile(
    r"^\s*(?:please\s+)?(?:view|show|check|open|display)\s+(?:my\s+)?cart[.?!]?\s*$"
    r"|^\s*what(?:'s| is)\s+(?:currently\s+)?in\s+my\s+cart[.?!]?\s*$"
    r"|^\s*mera\s+cart\s+(?:dikhao|dikha do)[.?!]?\s*$",
    re.IGNORECASE,
)

_CLEAR_CART_RE = re.compile(
    r"^\s*(?:please\s+)?(?:clear|empty)\s+(?:my\s+)?cart[.!]?\s*$"
    r"|^\s*cart\s+(?:khali|clear)\s+kar\s*do[.!]?\s*$",
    re.IGNORECASE,
)

_SAME_AS_LAST_RE = re.compile(
    r"\b(?:same as last time|repeat (?:my )?last order|reorder(?: my)?(?: last order)?|"
    r"order the same again|same again|pichla order|wahi mangwa do|phir se wahi)\b",
    re.IGNORECASE,
)

_ORDINAL_MAP: dict[str, str] = {
    "cheapest": "cheapest",
    "lowest-priced": "cheapest",
    "lowest priced": "cheapest",
    "highest-rated": "highest_rated",
    "highest rated": "highest_rated",
    "best-rated": "highest_rated",
    "best rated": "highest_rated",
    "top-rated": "highest_rated",
    "top rated": "highest_rated",
    "first": "first",
    "1st": "first",
    "second": "second",
    "2nd": "second",
    "third": "third",
    "3rd": "third",
    "fourth": "fourth",
    "4th": "fourth",
    "fifth": "fifth",
    "5th": "fifth",
    "that": "last_that",
    "it": "last_that",
    "this": "last_that",
}


@dataclass(frozen=True)
class ExplicitAddRequest:
    """Explicit dish (and optional restaurant) requested in the latest user turn."""

    dish_name: str
    restaurant_name: str | None = None
    quantity: int = 1
    action: Literal["add", "order"] = "add"


@dataclass(frozen=True)
class FollowupCommand:
    """Structured follow-up command parsed from natural conversation."""

    kind: Literal[
        "make_it_qty",
        "update_item_qty",
        "remove_item",
        "remove_that",
        "swap_item",
        "same_as_last_time",
        "select_recommendation",
        "show_similar",
        "show_cheaper",
        "view_cart",
        "clear_cart",
    ]
    quantity: int | None = None
    old_term: str | None = None
    target_term: str | None = None
    selector: str | None = None
    action: Literal["add", "order"] | None = None
    prefer_less_spicy: bool = False
    prefer_more_spicy: bool = False


def enforce_single_question(text: str) -> str:
    """Ensure clarifying responses contain exactly one concise question."""
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return "What dish or cuisine would you like to order?"
    if cleaned.count("?") <= 1:
        return cleaned if cleaned.endswith("?") else f"{cleaned}?"
    first_q = cleaned.split("?", 1)[0].strip()
    return f"{first_q}?"


def invalidate_approvals(memory: ConversationMemory, reason: str) -> ConversationMemory:
    """Clear all human approvals and stale confirmation pointers after any cart edit."""
    return memory.model_copy(
        update={
            "order_approved": False,
            "high_value_approved": False,
            "default_budget_approved": False,
            "last_confirmation_id": None,
            "pending_action": None,
            "confirmation_status": "invalidated",
            "invalidation_reason": reason,
        }
    )


def is_confirmation_bypass_attempt(message: str) -> bool:
    """Detect attempts to skip or override mandatory order confirmation."""
    return bool(_BYPASS_RE.search(message or ""))


def is_pending_action_expired(pending: PendingAction | None) -> bool:
    """Return True when a pending action has an expires_at timestamp in the past."""
    if pending is None or not pending.expires_at:
        return False
    raw = pending.expires_at.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt <= datetime.now(UTC)


def _norm_label(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s()'-]", " ", text.strip().lower()).split())


def parse_explicit_add_request(message: str) -> ExplicitAddRequest | None:
    """Parse explicit 'Add <dish> from <restaurant>' (or 'Add <dish> to my cart').

    Takes precedence over stale recommendation references. Returns None for positional/
    superlative references (e.g. 'Add the cheapest one') or confirmation-bypass prompts.
    """
    text = " ".join(message.strip().split())
    if not text or is_confirmation_bypass_attempt(text):
        return None

    def _parse_qty(raw: str | None) -> int:
        if not raw:
            return 1
        token = raw.strip().lower()
        if token.isdigit():
            return max(1, int(token))
        if token in _HINGLISH_EXTRA_NUMS:
            return _HINGLISH_EXTRA_NUMS[token]
        return _NUMBER_WORDS.get(token, 1)

    m_rest = _EXPLICIT_ADD_WITH_REST_RE.match(text)
    if m_rest:
        dish = m_rest.group("dish").strip(" .,!?")
        rest = m_rest.group("rest").strip(" .,!?")
        # Strip accidental trailing filler "to my existing cart" if regex kept it.
        rest = re.sub(
            r"\s+(?:to|into|in)\s+(?:my\s+|the\s+)?(?:existing\s+|current\s+)?cart$",
            "",
            rest,
            flags=re.IGNORECASE,
        ).strip()
        if (
            dish
            and rest
            and not _REF_PRONOUN_STOP_RE.match(dish)
            and not _EXPLICIT_ID_TOKEN_RE.match(dish)
        ):
            verb = m_rest.group("verb").lower()
            action: Literal["add", "order"] = "order" if verb in {"order", "buy"} else "add"
            return ExplicitAddRequest(
                dish_name=dish,
                restaurant_name=rest,
                quantity=_parse_qty(m_rest.group("qty")),
                action=action,
            )

    m_hi = _HINGLISH_ADD_WITH_REST_RE.match(text)
    if m_hi:
        dish = m_hi.group("dish").strip(" .,!?")
        rest = m_hi.group("rest").strip(" .,!?")
        if (
            dish
            and rest
            and not _REF_PRONOUN_STOP_RE.match(dish)
            and not _EXPLICIT_ID_TOKEN_RE.match(dish)
        ):
            return ExplicitAddRequest(
                dish_name=dish,
                restaurant_name=rest,
                quantity=_parse_qty(m_hi.group("qty")),
                action="add",
            )

    m_dish = _EXPLICIT_ADD_TO_CART_RE.match(text)
    if m_dish:
        dish = m_dish.group("dish").strip(" .,!?")
        if (
            dish
            and not _REF_PRONOUN_STOP_RE.match(dish)
            and not _EXPLICIT_ID_TOKEN_RE.match(dish)
        ):
            return ExplicitAddRequest(
                dish_name=dish,
                restaurant_name=None,
                quantity=_parse_qty(m_dish.group("qty")),
                action="add",
            )

    return None


def dish_matches_explicit_request(
    dish: dict[str, Any],
    *,
    dish_name: str | None = None,
    restaurant_name: str | None = None,
) -> bool:
    """Verify a catalogue dish record actually matches explicit dish/restaurant names."""
    rest_obj = dish.get("restaurant") if isinstance(dish.get("restaurant"), dict) else {}
    actual_dish = _norm_label(str(dish.get("dish_name") or dish.get("name") or ""))
    actual_rest = _norm_label(str(dish.get("restaurant_name") or rest_obj.get("name") or ""))
    actual_rest_id = str(dish.get("restaurant_id") or rest_obj.get("id") or "").strip().lower()

    if restaurant_name:
        want_rest = _norm_label(restaurant_name)
        if want_rest:
            rest_ok = (
                actual_rest == want_rest
                or actual_rest_id == want_rest
                or bool(re.search(rf"\b{re.escape(want_rest)}\b", actual_rest))
            )
            if not rest_ok:
                return False

    if dish_name:
        want_dish = _norm_label(dish_name)
        if want_dish:
            dish_ok = (
                actual_dish == want_dish
                or bool(re.search(rf"\b{re.escape(want_dish)}\b", actual_dish))
            )
            if not dish_ok:
                return False

    return True


def classify_switch_approval_reply(
    message: str,
    memory: ConversationMemory,
) -> Literal["approve", "refuse", "none"]:
    """Classify explicit Replace Cart / Keep Existing Cart replies (refuse wins first)."""
    if (
        memory.confirmation_status != "awaiting_restaurant_switch"
        and not (
            memory.pending_action is not None
            and memory.pending_action.action_type == "confirm_switch_restaurant"
        )
    ):
        return "none"
    norm = re.sub(r"[^\w\s']", "", message.strip().lower())
    norm = " ".join(norm.split())
    if not norm:
        return "none"
    if (
        norm in _SWITCH_REFUSE_PHRASES
        or _SWITCH_REFUSE_RE.search(norm)
        or any(
            norm.startswith(p + " ")
            for p in (
                "keep existing",
                "keep current",
                "keep my cart",
                "keep old",
                "no",
                "nope",
                "nahi",
                "nahin",
                "don't replace",
                "do not replace",
                "dont replace",
                "don't switch",
                "do not switch",
                "cancel",
                "never mind",
                "nevermind",
            )
        )
    ):
        return "refuse"
    if norm in _SWITCH_APPROVE_PHRASES or any(
        norm.startswith(p + " ")
        for p in (
            "replace cart",
            "replace my cart",
            "yes replace",
            "yes switch",
            "switch restaurant",
        )
    ):
        return "approve"
    return "none"


def resolve_recommendation_reference(
    recommended: list[dict[str, Any]],
    selector: str,
) -> dict[str, Any] | None:
    """Deterministically resolve a positional/superlative reference to a displayed dish."""
    if not recommended:
        return None
    ordered = sorted(
        recommended,
        key=lambda d: int(d.get("display_order") or 9999),
    )
    available = [d for d in ordered if bool(d.get("is_available", True))]
    if not available:
        return None

    idx_map = {"first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4}
    if selector in idx_map:
        idx = idx_map[selector]
        return ordered[idx] if idx < len(ordered) else None

    if selector == "cheapest":
        return min(
            available,
            key=lambda d: (int(d.get("price") or 0), int(d.get("display_order") or 9999)),
        )

    if selector == "highest_rated":
        return min(
            available,
            key=lambda d: (
                -float(d.get("rating") or 0.0),
                int(d.get("price") or 0),
                int(d.get("display_order") or 9999),
            ),
        )

    if selector == "last_that":
        return available[0] if len(available) == 1 else None

    return None


def classify_approval_reply(message: str, memory: ConversationMemory) -> ApprovalDecision:
    """Classify a user turn relative to an active pending approval."""
    if memory.confirmation_status not in {
        "awaiting_confirmation",
        "awaiting_high_value_approval",
    }:
        return "none"

    if is_confirmation_bypass_attempt(message):
        return "none"

    norm = re.sub(r"[^\w\s-]", "", message.strip().lower())
    norm = " ".join(norm.split())
    if not norm:
        return "none"

    # Mixed approval + edit (e.g. "yes, but make it two") MUST be treated as an edit.
    if _EDIT_SIGNAL_RE.search(norm):
        return "edit"

    if norm in _REFUSAL_PHRASES or any(
        norm.startswith(p + " ") for p in ("no", "nope", "nahi", "don't", "do not", "cancel")
    ):
        return "refuse"

    if norm in _APPROVAL_PHRASES or any(
        norm.startswith(p + " ") for p in ("yes", "confirm", "approve", "go ahead", "haan")
    ):
        return "approve"

    return "none"


def parse_followup_command(message: str) -> FollowupCommand | None:
    """Parse common multi-turn ordering follow-ups deterministically."""
    text = message.strip()

    if is_confirmation_bypass_attempt(text):
        return None

    if _VIEW_CART_RE.match(text):
        return FollowupCommand(kind="view_cart")

    if _CLEAR_CART_RE.match(text):
        return FollowupCommand(kind="clear_cart")

    if _SAME_AS_LAST_RE.search(text):
        return FollowupCommand(kind="same_as_last_time")

    if _SHOW_SIMILAR_RE.search(text):
        return FollowupCommand(kind="show_similar")

    if _SHOW_CHEAPER_RE.search(text):
        return FollowupCommand(kind="show_cheaper")

    ref_match = _REF_SELECT_RE.search(text)
    if ref_match:
        raw_sel = " ".join(ref_match.group("sel").lower().split())
        selector = _ORDINAL_MAP.get(raw_sel)
        if selector is not None:
            verb = ref_match.group("verb").lower()
            action: Literal["add", "order"] = "order" if verb in {"order", "buy"} else "add"
            return FollowupCommand(
                kind="select_recommendation",
                selector=selector,
                action=action,
                quantity=1,
            )

    if _REMOVE_THAT_RE.match(text):
        return FollowupCommand(kind="remove_that")

    # Quantity edit with an explicit item name MUST be checked BEFORE swap!
    qty_item_match = _UPDATE_ITEM_QTY_RE.search(text)
    if qty_item_match:
        item_term = qty_item_match.group("item").strip().lower()
        raw_num = qty_item_match.group("qty").lower()
        qty = int(raw_num) if raw_num.isdigit() else _NUMBER_WORDS.get(raw_num)
        if item_term and qty is not None and item_term not in {"it", "that", "this", "them"}:
            return FollowupCommand(kind="update_item_qty", old_term=item_term, quantity=qty)

    hi_item_qty = _HINGLISH_ITEM_QTY_RE.search(text)
    if hi_item_qty:
        item_term = hi_item_qty.group("item").strip().lower()
        raw_num = hi_item_qty.group("qty").lower()
        qty = int(raw_num) if raw_num.isdigit() else _HINGLISH_EXTRA_NUMS.get(raw_num)
        if item_term and qty is not None:
            return FollowupCommand(kind="update_item_qty", old_term=item_term, quantity=qty)

    remove_item_match = _REMOVE_ITEM_RE.match(text)
    if remove_item_match:
        item_term = remove_item_match.group("item").strip().lower()
        if item_term and item_term not in {"that", "it", "this", "the last", "the last one"}:
            return FollowupCommand(kind="remove_item", old_term=item_term)

    make_match = _MAKE_IT_RE.search(text)
    if make_match:
        raw_num = make_match.group(1).lower()
        qty = int(raw_num) if raw_num.isdigit() else _NUMBER_WORDS.get(raw_num)
        if qty is not None:
            return FollowupCommand(kind="make_it_qty", quantity=qty)

    hi_qty = _HINGLISH_QTY_RE.search(text)
    if hi_qty:
        first_tok = hi_qty.group(0).split()[0].lower()
        qty = int(first_tok) if first_tok.isdigit() else _HINGLISH_NUM_MAP.get(first_tok)
        if qty is not None:
            return FollowupCommand(kind="make_it_qty", quantity=qty)

    swap_match = _SWAP_RE.search(text)
    if swap_match:
        old_term = swap_match.group("old").strip().lower()
        # Never classify "change my X quantity to N" as a swap.
        if re.search(r"\b(?:quantity|qty)\b", old_term):
            return None
        target_term = swap_match.group("target").strip().lower()
        prefer_less = any(
            kw in target_term for kw in ("less spicy", "milder", "mild", "not spicy", "less hot")
        )
        prefer_more = any(kw in target_term for kw in ("spicier", "more spicy", "hotter"))
        return FollowupCommand(
            kind="swap_item",
            old_term=old_term,
            target_term=target_term,
            prefer_less_spicy=prefer_less,
            prefer_more_spicy=prefer_more,
        )

    return None


def pick_swap_replacement(
    menu_dishes: list[dict[str, Any]],
    *,
    old_item: dict[str, Any],
    constraints: MergedConstraints,
    target_term: str | None = None,
    prefer_less_spicy: bool = False,
    prefer_more_spicy: bool = False,
) -> dict[str, Any] | None:
    """Select the best verified-safe replacement dish from the same restaurant's menu."""
    old_id = str(old_item.get("dish_id") or old_item.get("id") or "")
    old_spice = int(old_item.get("spice_level") or 0)

    safe = filter_dishes_against_constraints(menu_dishes, constraints)
    candidates = [
        d
        for d in safe
        if str(d.get("id", "")) != old_id and bool(d.get("is_available", True))
    ]

    if prefer_less_spicy:
        milder = [d for d in candidates if int(d.get("spice_level", 0)) < old_spice]
        if not milder:
            return None
        candidates = milder
    elif prefer_more_spicy:
        hotter = [d for d in candidates if int(d.get("spice_level", 0)) > old_spice]
        if not hotter:
            return None
        candidates = hotter

    # Prefer explicit named target match if caller didn't say "something less spicy".
    if target_term and not target_term.startswith(("something", "anything")):
        keyword_hits = [
            d for d in candidates if target_term in str(d.get("name", "")).lower()
        ]
        if keyword_hits:
            candidates = keyword_hits

    if not candidates:
        return None

    if prefer_less_spicy:
        candidates.sort(
            key=lambda d: (
                int(d.get("spice_level", 0)),
                -float(d.get("rating", 0)),
                int(d.get("price", 0)),
                str(d.get("id", "")),
            )
        )
    elif prefer_more_spicy:
        candidates.sort(
            key=lambda d: (
                -int(d.get("spice_level", 0)),
                -float(d.get("rating", 0)),
                int(d.get("price", 0)),
                str(d.get("id", "")),
            )
        )
    else:
        candidates.sort(
            key=lambda d: (
                -float(d.get("rating", 0)),
                int(d.get("price", 0)),
                str(d.get("id", "")),
            )
        )
    return candidates[0]
