"""Ukrainian user-facing strings.

Keys are stable identifiers; adding a second language means adding another
module with the same keys and switching the lookup in `app.i18n.t`.
Values may contain `{placeholders}` formatted by the caller.
"""

from __future__ import annotations

from typing import Final

MESSAGES: Final[dict[str, str]] = {
    # --- common ---
    "cancelled": "Скасовано.",
    "unknown_command": "Не знаю такої команди. Спробуй /help.",
    "error_generic": "Щось пішло не так. Спробуй ще раз трохи згодом.",
    "not_connected": (
        "Цей чат ще не підключений до Jira.\n" "Виконай /connect, щоб авторизуватися."
    ),
    "btn_cancel": "Скасувати",
    "btn_confirm": "Підтвердити",
    "btn_open_in_jira": "Відкрити в Jira",
    # --- health/ops ---
    "health_ok": "Все працює.",
}


def t(key: str, /, **kwargs: object) -> str:
    """Look up a message by key and format it. Unknown keys surface loudly."""
    template = MESSAGES.get(key)
    if template is None:
        return f"⟨{key}⟩"
    return template.format(**kwargs) if kwargs else template
