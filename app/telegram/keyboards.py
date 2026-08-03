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


class TargetTypeCallback(CallbackData, prefix="wtype"):
    target_type: str  # project | issue | jql


class UnwatchCallback(CallbackData, prefix="unw"):
    subscription_id: int


def target_type_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for target_type in ("project", "issue", "jql", "filter"):
        builder.button(
            text=t(f"btn_target_{target_type}"),
            callback_data=TargetTypeCallback(target_type=target_type),
        )
    builder.adjust(1)
    return builder.as_markup()


def unwatch_keyboard(options: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    """One button per subscription; labels are truncated to fit Telegram."""
    builder = InlineKeyboardBuilder()
    for subscription_id, label in options:
        text = label if len(label) <= 40 else label[:39] + "\u2026"
        builder.button(text=text, callback_data=UnwatchCallback(subscription_id=subscription_id))
    builder.adjust(1)
    return builder.as_markup()


class SettingsCallback(CallbackData, prefix="set"):
    action: str  # preview | quiet | timezone | subs | back


class SubscriptionSettingsCallback(CallbackData, prefix="subset"):
    subscription_id: int
    action: str  # open | self | batch | fields | custom | toggle


def settings_keyboard(*, preview_enabled: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=t("btn_preview_off") if preview_enabled else t("btn_preview_on"),
        callback_data=SettingsCallback(action="preview"),
    )
    builder.button(text=t("btn_quiet_hours"), callback_data=SettingsCallback(action="quiet"))
    builder.button(text=t("btn_timezone"), callback_data=SettingsCallback(action="timezone"))
    builder.button(text=t("btn_card_fields"), callback_data=SettingsCallback(action="fields"))
    builder.button(text=t("btn_subscriptions"), callback_data=SettingsCallback(action="subs"))
    builder.adjust(1)
    return builder.as_markup()


def subscription_list_keyboard(options: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for subscription_id, label in options:
        text = label if len(label) <= 40 else label[:39] + "…"
        builder.button(
            text=text,
            callback_data=SubscriptionSettingsCallback(
                subscription_id=subscription_id, action="open"
            ),
        )
    builder.button(text=t("btn_back"), callback_data=SettingsCallback(action="back"))
    builder.adjust(1)
    return builder.as_markup()


def subscription_settings_keyboard(
    subscription_id: int, *, exclude_self: bool, enabled: bool
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for action, label in (
        ("self", t("btn_show_own") if exclude_self else t("btn_hide_own")),
        ("batch", t("btn_batching")),
        ("fields", t("btn_fields_preset")),
        ("custom", t("btn_fields_custom")),
        ("toggle", t("btn_pause") if enabled else t("btn_resume")),
    ):
        builder.button(
            text=label,
            callback_data=SubscriptionSettingsCallback(
                subscription_id=subscription_id, action=action
            ),
        )
    builder.button(text=t("btn_back"), callback_data=SettingsCallback(action="subs"))
    builder.adjust(1)
    return builder.as_markup()


class ScheduleSourceCallback(CallbackData, prefix="schedsrc"):
    source: str  # jql | filter


class FrequencyCallback(CallbackData, prefix="freq"):
    frequency: str  # daily | weekly | monthly


class WeekdayCallback(CallbackData, prefix="dow"):
    day: int  # 1 = Monday ... 7 = Sunday


class ReportActionCallback(CallbackData, prefix="rep"):
    report_id: int
    action: str  # run | toggle | delete


def schedule_source_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text=t("btn_source_jql"), callback_data=ScheduleSourceCallback(source="jql"))
    builder.button(
        text=t("btn_source_filter"), callback_data=ScheduleSourceCallback(source="filter")
    )
    builder.adjust(1)
    return builder.as_markup()


def frequency_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for frequency, key in (
        ("daily", "btn_daily"),
        ("weekly", "btn_weekly"),
        ("monthly", "btn_monthly"),
    ):
        builder.button(text=t(key), callback_data=FrequencyCallback(frequency=frequency))
    builder.adjust(1)
    return builder.as_markup()


WEEKDAY_LABELS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")


def weekday_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for index, label in enumerate(WEEKDAY_LABELS, start=1):
        builder.button(text=label, callback_data=WeekdayCallback(day=index))
    builder.adjust(4, 3)
    return builder.as_markup()


def report_actions_keyboard(report_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for action, key in (
        ("run", "btn_report_run"),
        ("toggle", "btn_report_toggle"),
        ("delete", "btn_report_delete"),
    ):
        builder.button(
            text=t(key), callback_data=ReportActionCallback(report_id=report_id, action=action)
        )
    builder.adjust(1)
    return builder.as_markup()


class EventToggleCallback(CallbackData, prefix="evt"):
    """One checkbox on the notification screen."""

    key: str


class EventBulkCallback(CallbackData, prefix="evtb"):
    action: str  # all | none | done


class WatchFilterCallback(CallbackData, prefix="wflt"):
    filter_id: str


class WatchFilterPageCallback(CallbackData, prefix="wfltp"):
    start_at: int


def event_checkbox_keyboard(selected: set[str] | list[str]) -> InlineKeyboardMarkup:
    """The checkbox screen: one row per option, then bulk actions."""
    from app.telegram.event_options import EVENT_OPTIONS

    chosen = set(selected)
    builder = InlineKeyboardBuilder()
    for option in EVENT_OPTIONS:
        mark = "✅" if option.key in chosen else "☐"
        builder.button(
            text=f"{mark} {option.label}",
            callback_data=EventToggleCallback(key=option.key),
        )
    builder.button(text=t("btn_select_all"), callback_data=EventBulkCallback(action="all"))
    builder.button(text=t("btn_select_none"), callback_data=EventBulkCallback(action="none"))
    builder.button(text=t("btn_done"), callback_data=EventBulkCallback(action="done"))
    builder.adjust(1)
    return builder.as_markup()


def watch_filters_keyboard(page: FilterPage, *, page_size: int) -> InlineKeyboardMarkup:
    """Saved filters to subscribe to, with offset navigation."""
    builder = InlineKeyboardBuilder()
    for saved in page.values:
        label = saved.name if len(saved.name) <= 40 else saved.name[:39] + "…"
        star = "⭐ " if saved.favourite else ""
        builder.button(text=f"{star}{label}", callback_data=WatchFilterCallback(filter_id=saved.id))
    builder.adjust(1)

    navigation: list[InlineKeyboardButton] = []
    if page.start_at > 0:
        navigation.append(
            InlineKeyboardButton(
                text=t("btn_prev"),
                callback_data=WatchFilterPageCallback(
                    start_at=max(0, page.start_at - page_size)
                ).pack(),
            )
        )
    if not page.is_last:
        navigation.append(
            InlineKeyboardButton(
                text=t("btn_next"),
                callback_data=WatchFilterPageCallback(start_at=page.start_at + page_size).pack(),
            )
        )
    if navigation:
        builder.row(*navigation)
    return builder.as_markup()


class CardFieldToggleCallback(CallbackData, prefix="cf"):
    """One checkbox of the "what a card shows" screen."""

    key: str


class CardFieldBulkCallback(CallbackData, prefix="cfb"):
    action: str  # all | none | done


def card_fields_keyboard(selected: set[str] | list[str]) -> InlineKeyboardMarkup:
    from app.telegram.card_fields import CARD_FIELDS

    chosen = set(selected)
    builder = InlineKeyboardBuilder()
    for field in CARD_FIELDS:
        mark = "✅" if field.key in chosen else "☐"
        builder.button(
            text=f"{mark} {field.label}",
            callback_data=CardFieldToggleCallback(key=field.key),
        )
    builder.button(text=t("btn_select_all"), callback_data=CardFieldBulkCallback(action="all"))
    builder.button(text=t("btn_select_none"), callback_data=CardFieldBulkCallback(action="none"))
    builder.button(text=t("btn_done"), callback_data=CardFieldBulkCallback(action="done"))
    builder.adjust(1)
    return builder.as_markup()
