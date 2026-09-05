from __future__ import annotations

from typing import Final


STATUS_OPEN: Final[str] = "OPEN"
STATUS_CLOSED: Final[str] = "CLOSED"
STATUS_COMPLETED: Final[str] = "COMPLETED"
STATUS_CANCELLED: Final[str] = "CANCELLED"

MAX_TEMPLATE_OPTIONS: Final[int] = 10
MAX_PARTICIPANTS_LIMIT: Final[int] = 200
MAX_CONCLUDED_EVENTS: Final[int] = 10
MAX_TITLE_LENGTH: Final[int] = 100
MAX_DESCRIPTION_LENGTH: Final[int] = 2000

DEFAULT_REMINDERS: Final[list[int]] = [15, 60, 1440]
EVENT_BUTTON_PREFIX: Final[str] = "evt_signup"
EVENT_SELECT_PREFIX: Final[str] = "evt_select"
EVENT_WITHDRAW_PREFIX: Final[str] = "evt_withdraw"

EMBED_COLORS: Final[dict[str, int]] = {
    STATUS_OPEN: 0x2ECC71,
    STATUS_CLOSED: 0xE74C3C,
    STATUS_COMPLETED: 0x95A5A6,
    STATUS_CANCELLED: 0xE67E22,
}

DEFAULT_TEMPLATES: Final[list[dict[str, object]]] = [
    {
        "name": "Event/Activity",
        "is_default": True,
        "display_style": "v2",
        "options": [
            {"emoji": "✅", "label": "Attending", "max_slots": None, "category": "signup"},
            {"emoji": "❔", "label": "Maybe", "max_slots": None, "category": "maybe"},
            {"emoji": "❌", "label": "Decline", "max_slots": None, "category": "decline"},
        ],
    },
    {
        "name": "Training",
        "is_default": False,
        "display_style": "v2",
        "options": [
            {"emoji": "🪖", "label": "Rifleman", "max_slots": 12, "category": "signup"},
            {"emoji": "🩺", "label": "Medic", "max_slots": 2, "category": "signup"},
            {"emoji": "📻", "label": "RTO", "max_slots": 2, "category": "signup"},
            {"emoji": "🔰", "label": "Observer", "max_slots": 4, "category": "maybe"},
            {"emoji": "❌", "label": "Unavailable", "max_slots": None, "category": "decline"},
        ],
    },
    {
        "name": "Patrol",
        "is_default": False,
        "display_style": "v2",
        "options": [
            {"emoji": "🎯", "label": "Patrol Lead", "max_slots": 1, "category": "signup"},
            {"emoji": "🪖", "label": "Security Element", "max_slots": 8, "category": "signup"},
            {"emoji": "🧭", "label": "Scout", "max_slots": 2, "category": "signup"},
            {"emoji": "🚚", "label": "Driver", "max_slots": 2, "category": "signup"},
            {"emoji": "❌", "label": "Unavailable", "max_slots": None, "category": "decline"},
        ],
    },
    {
        "name": "Operation",
        "is_default": False,
        "display_style": "v2",
        "options": [
            {"emoji": "⭐", "label": "Command", "max_slots": 2, "category": "signup"},
            {"emoji": "⚔️", "label": "Assault", "max_slots": 10, "category": "signup"},
            {"emoji": "🛡️", "label": "Support", "max_slots": 6, "category": "signup"},
            {"emoji": "🚁", "label": "Air Crew", "max_slots": 3, "category": "signup"},
            {"emoji": "🔁", "label": "Reserve", "max_slots": 6, "category": "maybe"},
            {"emoji": "❌", "label": "Unavailable", "max_slots": None, "category": "decline"},
        ],
    },
    {
        "name": "Meeting",
        "is_default": False,
        "display_style": "v2",
        "options": [
            {"emoji": "🎙️", "label": "Present", "max_slots": None, "category": "signup"},
            {"emoji": "🕒", "label": "Late Arrival", "max_slots": None, "category": "maybe"},
            {"emoji": "📝", "label": "Submit Notes Only", "max_slots": None, "category": "maybe"},
            {"emoji": "❌", "label": "Unavailable", "max_slots": None, "category": "decline"},
        ],
    },
    {
        "name": "Ceremony",
        "is_default": False,
        "display_style": "v2",
        "options": [
            {"emoji": "🎖️", "label": "Parade Formation", "max_slots": 20, "category": "signup"},
            {"emoji": "🥁", "label": "Honor Guard", "max_slots": 6, "category": "signup"},
            {"emoji": "📸", "label": "Media/Documentation", "max_slots": 3, "category": "signup"},
            {"emoji": "🪑", "label": "Attendee", "max_slots": None, "category": "maybe"},
            {"emoji": "❌", "label": "Unavailable", "max_slots": None, "category": "decline"},
        ],
    },
]
