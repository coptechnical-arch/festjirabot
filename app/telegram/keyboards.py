"""Inline keyboards. Callback payloads use aiogram's CallbackData factories."""

from __future__ import annotations

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.i18n import t
from app.jira.schemas import FilterPage


class ConnectCallback(CallbackData, prefix="connect"):
    """Group-chat privacy acknowledgement. `user_id` pins the button to the
    person who ran /connect so a bystander cannot link their own account."""

    action: str  # confirm | cancel
    user_id: int


class DisconnectCallback(CallbackData, prefix="disconnect"):
    action: str  # confirm | cancel
    user_id: int


def connect_confirm_keyboard(user_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=t("btn_understand_connect"),
        callback_data=ConnectCallback(action="confirm", user_id=user_id),
    )
    builder.button(
        text=t("btn_cancel"),
        callback_data=ConnectCallback(action="cancel", user_id=user_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def authorize_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t("btn_connect"), url=url)]]
    )


def disconnect_confirm_keyboard(user_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=t("btn_disconnect_confirm"),
        callback_data=DisconnectCallback(action="confirm", user_id=user_id),
    )
    builder.button(
        text=t("btn_cancel"),
        callback_data=DisconnectCallback(action="cancel", user_id=user_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def open_issue_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t("btn_open_in_jira"), url=url)]]
    )


class PresetCallback(CallbackData, prefix="preset"):
    """One of the ready-made /issues queries."""

    name: str


class IssuesPageCallback(CallbackData, prefix="issp"):
    """`key` points at paging state in Redis — nextPageToken is far too long
    for the 64-byte callback payload."""

    key: str


class FilterPageCallback(CallbackData, prefix="fltp"):
    start_at: int


class FilterRunCallback(CallbackData, prefix="fltr"):
    filter_id: str


def preset_keyboard(presets: dict[str, tuple[str, str]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for name, (label, _jql) in presets.items():
        builder.button(text=label, callback_data=PresetCallback(name=name))
    builder.adjust(1)
    return builder.as_markup()


def more_keyboard(page_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("btn_more"), callback_data=IssuesPageCallback(key=page_key).pack()
                )
            ]
        ]
    )


def filters_keyboard(page: FilterPage, *, page_size: int) -> InlineKeyboardMarkup:
    """One button per filter plus offset-based navigation."""
    builder = InlineKeyboardBuilder()
    for saved in page.values:
        label = saved.name if len(saved.name) <= 40 else saved.name[:39] + "…"
        builder.button(text=label, callback_data=FilterRunCallback(filter_id=saved.id))
    builder.adjust(1)

    navigation: list[InlineKeyboardButton] = []
    if page.start_at > 0:
        navigation.append(
            InlineKeyboardButton(
                text=t("btn_prev"),
                callback_data=FilterPageCallback(start_at=max(0, page.start_at - page_size)).pack(),
            )
        )
    if not page.is_last:
        navigation.append(
            InlineKeyboardButton(
                text=t("btn_next"),
                callback_data=FilterPageCallback(start_at=page.start_at + page_size).pack(),
            )
        )
    if navigation:
        builder.row(*navigation)
    return builder.as_markup()
