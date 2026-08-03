"""Inline keyboards. Callback payloads use aiogram's CallbackData factories."""

from __future__ import annotations

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app.i18n import t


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
