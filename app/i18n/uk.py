"""Ukrainian user-facing strings.

Keys are stable identifiers; adding a second language means adding another
module with the same keys and switching the lookup in `app.i18n.t`.
Values may contain `{placeholders}` formatted by the caller and Telegram HTML.
"""

from __future__ import annotations

from typing import Final

MESSAGES: Final[dict[str, str]] = {
    # --- common ---
    "cancelled": "Скасовано.",
    "unknown_command": "Не знаю такої команди. Спробуй /help.",
    "error_generic": "Щось пішло не так. Спробуй ще раз трохи згодом.",
    "service_unavailable": (
        "⚠️ Сервіс тимчасово недоступний — не вдається достукатися до бази даних. "
        "Команда не виконалась, спробуй ще раз за кілька хвилин."
    ),
    "not_connected": "Цей чат ще не підключений до Jira.\nВиконай /connect, щоб авторизуватися.",
    "callback_not_yours": "Ця кнопка призначена для того, хто почав дію.",
    "button_expired": ("Ця кнопка вже неактивна — діалог завершено. Почни команду заново."),
    "btn_cancel": "Скасувати",
    "btn_confirm": "Підтвердити",
    "btn_connect": "Підключити Jira",
    "btn_understand_connect": "Розумію, підключити",
    "btn_disconnect_confirm": "Так, відключити",
    "btn_more": "Показати ще",
    "btn_prev": "‹ Назад",
    "btn_next": "Далі ›",
    # --- /start, /help ---
    "start": (
        "Привіт! Я підключаю <b>Jira</b> до цього чату.\n\n"
        "Що вмію:\n"
        "• сповіщення про зміни в задачах, коментарі та вкладення;\n"
        "• підписки на проєкт, окрему задачу або JQL;\n"
        "• регулярні звіти за розкладом;\n"
        "• разові запити та збережені фільтри Jira.\n\n"
        "Кожен авторизується своїм акаунтом Jira, тож я показую лише те, "
        "до чого в тебе є доступ.\n\n"
        "Почни з /connect."
    ),
    "help": (
        "<b>Команди</b>\n\n"
        "/connect — підключити акаунт Jira\n"
        "/disconnect — відключити акаунт і видалити дані цього чату\n"
        "/status — стан підключення\n"
        "/watch — підписати чат на проєкт, задачу або JQL\n"
        "/unwatch — прибрати підписку\n"
        "/watchlist — список підписок\n"
        "/settings — поля в повідомленнях, тихі години, таймзона, підписки\n"
        "/schedule — створити регулярний звіт\n"
        "/schedules — список звітів\n"
        "/issues — разовий запит: <code>/issues JQL</code> або пресети\n"
        "/filters — збережені фільтри Jira\n"
        "/help — ця довідка\n\n"
        "Багатокроковий діалог можна перервати командою /cancel."
    ),
    # --- /connect ---
    "connect_intro": (
        "Зараз відкриється сторінка Atlassian. Після підтвердження доступу "
        "повертайся сюди — я напишу, що все готово.\n\n"
        "Посилання дійсне {ttl_min} хв."
    ),
    "connect_group_warning": (
        "⚠️ <b>Увага: це груповий чат.</b>\n\n"
        "Бот працюватиме під акаунтом того, хто натисне кнопку нижче. "
        "Це означає, що <b>всі учасники цієї групи</b> бачитимуть задачі, "
        "коментарі та звіти, доступні саме твоєму акаунту Jira.\n\n"
        "Якщо в групі є люди, яким не варто цього бачити — краще підключай "
        "Jira в особистому чаті зі мною."
    ),
    "connect_topic_note": (
        "\n\nЦе <b>окремий топік</b>: підключення, підписки й налаштування "
        "діятимуть лише тут, інші топіки цієї групи їх не побачать."
    ),
    "connect_already": (
        "Цей чат уже підключений: <b>{display_name}</b>.\n"
        "Щоб перепідключити інший акаунт, спершу виконай /disconnect."
    ),
    "connect_success": (
        "✅ Готово. Чат підключений до Jira як <b>{display_name}</b>.\n\n"
        "Далі: /watch — підписатися на проєкт або задачу, /status — стан підключення."
    ),
    "connect_wrong_cloud": (
        "❌ Цей акаунт не має доступу до нашого інстансу Jira "
        '(<a href="{site_url}">{site_url}</a>).\n\n'
        "Авторизуйся акаунтом, який має доступ до цього сайту, "
        "і спробуй /connect ще раз."
    ),
    "connect_failed": ("❌ Не вдалося завершити підключення: {reason}\n\nСпробуй /connect ще раз."),
    "connect_state_expired": ("Посилання застаріло або вже використане. Виконай /connect ще раз."),
    # --- /disconnect ---
    "disconnect_confirm": (
        "Відключити Jira від цього чату?\n\n"
        "Я видалю збережені токени, підписки та звіти цього чату. "
        "Цю дію не можна скасувати."
    ),
    "disconnect_done": (
        "Відключено. Токени та налаштування цього чату видалені.\n\n"
        "Atlassian не дає застосункам відкликати доступ програмно, тож якщо "
        "хочеш прибрати дозвіл повністю — зроби це вручну на сторінці "
        '<a href="{manage_url}">підключених застосунків Atlassian</a>.'
    ),
    "disconnect_nothing": "Тут і не було чого відключати.",
    # --- /status ---
    "status_connected": (
        "<b>Стан підключення</b>\n\n"
        "Акаунт: <b>{display_name}</b>\n"
        'Сайт: <a href="{site_url}">{site_url}</a>\n'
        "Токен: {token_state}\n"
        "Доступ до Jira: {probe}\n\n"
        "Підписки: {subscriptions}\n"
        "Звіти: {reports}\n"
        "Остання доставка: {last_delivery}\n"
        "Вебхуки: {webhooks}"
    ),
    "status_webhooks_ok": "✅ {count} шт., оновити через {days} дн.",
    "status_webhooks_missing": "⚠️ не зареєстровані (сповіщень не буде)",
    "status_webhooks_partial": (
        "⚠️ у Jira більше проєктів, ніж вміщають вебхуки — підписки «на все» "
        "покривають лише частину. Назви проєкти в підписці явно, щоб не втрачати події"
    ),
    "status_webhooks_mismatch": (
        "⚠️ але сама Jira бачить {remote} — реєстрацію перезапущено, "
        "перевір /status ще раз за хвилину"
    ),
    "status_webhooks_expired": "❌ протермінувалися — перевір логи щоденного джоба",
    "status_webhooks_error": "Jira відхилила реєстрацію: {reason}",
    "status_token_ok": "дійсний до {expires_at}",
    "status_token_refreshing": "оновлюється автоматично",
    "status_probe_ok": "✅ працює",
    "status_probe_failed": "❌ не вдалося ({reason})",
    "status_not_connected": ("Цей чат не підключений до Jira.\nВиконай /connect, щоб почати."),
    # --- token lifecycle ---
    "account_revoked": (
        "⚠️ Доступ до Jira для цього чату більше не діє (токен відкликано або "
        "протермінований). Виконай /connect, щоб авторизуватися заново.\n\n"
        "Підписки та звіти я зберіг — вони запрацюють одразу після підключення."
    ),
    # --- /issues, /filters ---
    "issues_title": "Результати запиту",
    "issues_pick_preset": (
        "Обери, що показати, або надішли свій запит: <code>/issues JQL</code>\n\n"
        'Наприклад: <code>/issues project = FEST AND status = "In Progress"</code>'
    ),
    "issues_page": "сторінка {page}",
    "jql_invalid": "❌ Jira не приймає цей JQL:\n{errors}",
    "jql_failed": "❌ Не вдалося виконати запит: {reason}",
    "jira_forbidden": "Немає доступу до цих даних під підключеним акаунтом Jira.",
    "page_expired": "Список застарів. Виконай запит ще раз.",
    "filters_title": "Збережені фільтри",
    "filters_empty": "У цього акаунта немає збережених фільтрів у Jira.",
    "filter_without_jql": "У цього фільтра немає JQL.",
    # --- /watch, /unwatch, /watchlist ---
    "btn_target_project": "Проєкт",
    "btn_target_issue": "Окрема задача",
    "btn_target_jql": "JQL-запит",
    "btn_target_filter": "Збережений фільтр",
    "btn_select_all": "Обрати все",
    "btn_select_none": "Зняти все",
    "btn_done": "Готово",
    "btn_events": "Що повідомляти",
    "watch_choose_type": "На що підписати цей чат?",
    "watch_prompt_project": "Надішли ключ проєкту, наприклад <code>FEST</code>.",
    "watch_prompt_issue": "Надішли ключ задачі, наприклад <code>FEST-123</code>.",
    "watch_prompt_jql": (
        "Надішли JQL-запит. Наприклад:\n<code>project = FEST AND assignee = currentUser()</code>"
    ),
    "watch_invalid_project": "Це не схоже на ключ проєкту. Приклад: <code>FEST</code>.",
    "watch_invalid_issue": "Це не схоже на ключ задачі. Приклад: <code>FEST-123</code>.",
    "watch_value_empty": "Порожнє значення. Спробуй ще раз або /cancel.",
    "watch_choose_events": (
        "Підписка на <code>{target}</code>.\n\nПознач, про що повідомляти, і натисни «Готово»."
    ),
    "watch_pick_filter": "Обери фільтр Jira:",
    "watch_no_events": "Треба обрати хоча б одну подію.",
    "watch_events_updated": "✅ Збережено: {summary}",
    "watch_created": (
        "✅ Підписка створена: <code>{target}</code>\n"
        "Повідомляти про: {summary}\n\n"
        "Список підписок — /watchlist, прибрати — /unwatch."
    ),
    "watch_state_lost": "Діалог перервався. Почни з /watch.",
    "watchlist_title": "<b>Підписки цього чату</b>",
    "watchlist_empty": "У цьому чаті ще немає підписок. Створити — /watch.",
    "unwatch_pick": "Яку підписку прибрати?",
    "unwatch_done": "Підписку видалено.",
    "unwatch_missing": "Такої підписки вже немає.",
    # --- /settings ---
    "btn_quiet_hours": "Тихі години",
    "btn_timezone": "Таймзона",
    "btn_subscriptions": "Налаштування підписок",
    "btn_card_fields": "Поля в повідомленнях",
    "btn_back": "‹ Назад",
    "btn_hide_own": "Не показувати мої зміни",
    "btn_show_own": "Показувати мої зміни",
    "btn_batching": "Групування повідомлень →",
    "btn_fields_preset": "Поля: важливі / усі",
    "btn_fields_custom": "Свій список полів",
    "btn_pause": "Призупинити",
    "btn_resume": "Відновити",
    "settings_chat": (
        "<b>Налаштування чату</b>\n\n"
        "Поля в повідомленнях: {fields}\n"
        "Тихі години: {quiet}\n"
        "Таймзона: {timezone}"
    ),
    "settings_topic_scope": "\n\n<i>Налаштування цього топіка; інші топіки мають власні.</i>",
    "settings_quiet_prompt": (
        "Надішли діапазон годин, наприклад <code>22-8</code>.\n"
        "У цей час сповіщення накопичуються і приходять після його завершення.\n"
        "Щоб вимкнути — надішли <code>off</code>."
    ),
    "settings_quiet_invalid": "Не зрозумів. Приклад: <code>22-8</code> або <code>off</code>.",
    "settings_timezone_prompt": (
        "Надішли таймзону у форматі IANA, наприклад <code>Europe/Kyiv</code>."
    ),
    "settings_timezone_invalid": "Такої таймзони немає. Приклад: <code>Europe/Kyiv</code>.",
    "settings_pick_subscription": "Яку підписку налаштувати?",
    "settings_card_fields_prompt": (
        "Які поля показувати в повідомленнях?\n\nПознач потрібні й натисни «Готово»."
    ),
    "settings_card_fields_saved": "✅ Поля в повідомленнях: {summary}",
    "settings_subscription": (
        "<b>Підписка:</b> <code>{target}</code>\n\n"
        "Події: {events}\n"
        "Поля: {fields}\n"
        "Свої зміни: {exclude_self}\n"
        "Групування: {batch}\n"
        "Стан: {enabled}"
    ),
    "settings_events_prompt": (
        "Підписка <code>{target}</code>.\n\nПознач, про що повідомляти, і натисни «Готово»."
    ),
    "settings_fields_prompt": (
        "Надішли поля через кому, наприклад:\n<code>status, assignee, priority, Sprint</code>"
    ),
    "settings_fields_invalid": "Порожній список. Приклад: <code>status, assignee</code>.",
    # --- /schedule, /schedules ---
    "schedule_source_prompt": (
        "Звіт із чого робимо?\n\nНадішли JQL-запит або обери збережений фільтр Jira."
    ),
    "btn_source_jql": "JQL-запит",
    "btn_source_filter": "Збережений фільтр",
    "schedule_jql_prompt": (
        "Надішли JQL. Наприклад:\n"
        "<code>project = FEST AND resolution IS EMPTY ORDER BY priority DESC</code>"
    ),
    "schedule_filter_prompt": "Обери фільтр:",
    "schedule_name_prompt": "Як назвати звіт? (наприклад, «Ранковий дайджест»)",
    "schedule_frequency_prompt": "Як часто надсилати?",
    "btn_daily": "Щодня",
    "btn_weekly": "Щотижня",
    "btn_monthly": "Щомісяця",
    "schedule_dow_prompt": "У який день тижня?",
    "schedule_dom_prompt": "Якого числа? Надішли число від 1 до 28.",
    "schedule_time_prompt": (
        "О котрій годині? Формат <code>ГГ:ХХ</code>, наприклад <code>09:30</code>.\n"
        "Час у таймзоні чату ({timezone})."
    ),
    "schedule_time_invalid": "Не зрозумів час. Приклад: <code>09:30</code>.",
    "schedule_dom_invalid": "Треба число від 1 до 28 (щоб звіт був у будь-якому місяці).",
    "schedule_max_prompt": "Скільки задач максимум показувати? Надішли число (1–100).",
    "schedule_max_invalid": "Треба число від 1 до 100.",
    "schedule_created": (
        "✅ Звіт «{name}» створено.\n"
        "Наступний запуск: {next_run} ({timezone}).\n\n"
        "Список звітів — /schedules."
    ),
    "schedules_title": "<b>Звіти цього чату</b>",
    "schedules_empty": "У цьому чаті ще немає звітів. Створити — /schedule.",
    "schedule_item": (
        "<b>{name}</b>{state}\n"
        "{cadence} о {at_time} ({timezone})\n"
        "Джерело: <code>{source}</code>\n"
        "Наступний запуск: {next_run}"
    ),
    "btn_report_run": "Надіслати зараз",
    "btn_report_toggle": "Вимкнути / увімкнути",
    "btn_report_delete": "Видалити",
    "schedule_deleted": "Звіт видалено.",
    "schedule_missing": "Такого звіту вже немає.",
    "schedule_enabled": "Звіт увімкнено.",
    "schedule_disabled": "Звіт вимкнено.",
    "schedule_running": "Виконую…",
    "report_not_connected": "чат не підключений до Jira",
    "report_query_failed": "запит не виконався ({reason})",
    "report_failed": "⚠️ Звіт «{name}» не виконався: {reason}",
    "report_disabled_after_failures": (
        "Це третя невдача поспіль, тому звіт вимкнено. "
        "Перевір запит і увімкни його знову через /schedules."
    ),
    # --- OAuth callback page ---
    "callback_page_title": "Підключення Jira",
    "callback_ok_heading": "Готово",
    "callback_ok_text": "Можеш повертатися в Telegram — підтвердження надійде в чат.",
    "callback_error_heading": "Не вдалося",
    "callback_error_text": (
        "Посилання застаріло або вже використане. Виконай /connect у Telegram ще раз."
    ),
}


def t(key: str, /, **kwargs: object) -> str:
    """Look up a message by key and format it. Unknown keys surface loudly."""
    template = MESSAGES.get(key)
    if template is None:
        return f"⟨{key}⟩"
    return template.format(**kwargs) if kwargs else template
