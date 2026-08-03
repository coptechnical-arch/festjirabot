# jira-tg-bot

Внутрішній Telegram-бот для одного інстансу Jira Cloud: сповіщення про зміни в
задачах, підписки на проєкти/задачі/JQL, регулярні звіти та прев'ю задач при
згадці ключа в чаті.

Особливість: інстанс Jira один (`JIRA_CLOUD_ID` фіксований), але авторизація —
індивідуальна для кожного користувача через OAuth 2.0 3LO, тож права кожної
людини поважаються.

## Архітектура

Два процеси:

| Процес | Команда | Відповідальність |
|---|---|---|
| `app` | `uvicorn app.main:app` | Приймає вебхуки Jira / Telegram і OAuth callback, валідує, кладе в чергу, віддає 200 за <100 мс |
| `worker` | `arq app.worker.WorkerSettings` | Уся бізнес-логіка: збагачення подій, перевірка прав, рендер, відправка, звіти, refresh токенів і вебхуків |

Розділення обов'язкове: Jira ретраїть повільні вебхуки, що породжує дублі.

Ключові рішення описані в ТЗ і продубльовані в докстрінгах модулів:

- вебхуки реєструються на весь інстанс (кілька штук), маршрутизація до чатів —
  всередині сервісу через таблицю `subscriptions`;
- динамічні вебхуки живуть 30 днів — щоденний джоб робить `PUT /rest/api/3/webhook/refresh`;
- перед відправкою повідомлення задача перечитується **токеном підписника**;
  `403/404` → повідомлення не йде (`permission_denied`, не помилка).

## Відхилення від ТЗ (обмеження Atlassian API)

Три пункти ТЗ спираються на API, яких Atlassian уже (або ще) не пропонує:

1. **Пошук задач іде через `/rest/api/3/search/jql`** — старий `/rest/api/3/search`
   Atlassian виводить з ужитку (CHANGE-2046). Пагінація токенами (`nextPageToken`),
   поля `total`/`startAt` більше не повертаються; лічильник — окремий ендпоїнт
   `/rest/api/3/search/approximate-count`, валідація JQL — `/rest/api/3/jql/parse`.
2. **PKCE не використовується.** Atlassian Cloud 3LO не документує
   `code_challenge`/`code_verifier` (вони є в Confluence Server і в MCP-флоу,
   але не тут). Бот — confidential client, тож CSRF-захист забезпечує
   одноразовий `state` з TTL 10 хв. Колонка `oauth_states.code_verifier`
   залишена nullable, щоб увімкнути PKCE однією зміною.
3. **Немає подій вкладень.** Динамічні вебхуки не пропонують
   `attachment_created`/`attachment_deleted` — зміни вкладень приходять
   усередині `jira:issue_updated` як поле `Attachment`, тому підписка
   `attachment` матчиться саме так.
4. **Вебхуки доставляються лише власнику застосунку.** Для непублічних OAuth-
   застосунків Atlassian надсилає події, тільки якщо їх зареєстрував власник
   app — тому є `JIRA_WEBHOOK_OWNER_ACCOUNT_ID`.
5. **`/disconnect` не відкликає токен на боці Atlassian** — програмного
   revoke-ендпоїнта не існує (підтверджено співробітником Atlassian у
   девелоперській спільноті). Бот видаляє токени та дані чату локально і дає
   користувачу посилання на <https://id.atlassian.com/manage-profile/apps>,
   де grant прибирається вручну.

## Локальний запуск

```bash
cp .env.example .env          # заповни значення
docker compose up --build     # postgres + redis + міграції + api + worker
curl -s localhost:8080/health
```

`docker compose` піднімає Postgres на `localhost:5433` і Redis на `localhost:6380`
(нестандартні порти, щоб не конфліктувати з локальними інстансами). Міграції
виконує окремий сервіс `migrate` перед стартом `api` і `worker`.

### Без Docker

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --reload --port 8080   # термінал 1
arq app.worker.WorkerSettings               # термінал 2
```

## Конфігурація

Усі змінні — у `.env.example`. Валідація відбувається при старті: якщо чогось
бракує, процес падає одразу, а не на першому запиті.

Згенерувати `ENCRYPTION_KEY`:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Про Supabase:

- `DATABASE_URL` — transaction pooler, порт **6543**. Рушій налаштований з
  `NullPool` і вимкненим кешем prepared statements, інакше під навантаженням
  буде `DuplicatePreparedStatementError`.
- `DATABASE_URL_DIRECT` — direct connection, порт **5432**. Використовується
  лише Alembic'ом: pooler не тримає DDL-транзакції.

## Розробка

```bash
ruff check . && ruff format --check .   # лінт
mypy app                                # типи (strict)
pytest --cov --cov-report=term-missing  # тести
```

Інтеграційні тести працюють проти справжнього Postgres і вмикаються змінною
`TEST_DATABASE_URL`; без неї вони скіпаються:

```bash
TEST_DATABASE_URL=postgresql+asyncpg://jira@127.0.0.1:5433/jira_bot pytest
```

Мінімальне покриття: 70% загалом, 95% для `app/jira/adf.py` і
`app/pipeline/matcher.py`.

Нова міграція:

```bash
alembic revision --autogenerate -m "опис"
```

## Деплой (Fly.io)

```bash
fly launch --no-deploy          # один раз
fly secrets set TELEGRAM_BOT_TOKEN=... JIRA_CLIENT_SECRET=... ENCRYPTION_KEY=...
fly deploy
```

`fly.toml` описує два процеси; `release_command` виконує `alembic upgrade head`.
`auto_stop_machines = false` — обов'язково, інакше вебхуки Jira потраплять у
холодний старт.

## Статус реалізації

- [x] **M0** — каркас, конфіг, `/health`, Docker, Alembic, CI
- [x] **M1** — OAuth 3LO, `/start`, `/connect`, `/disconnect`, `/status`
- [x] **M2** — Jira-клієнт, ADF-рендерер, `/issues`, `/filters`
- [x] **M3** — вебхуки, підписки, доставка
- [x] **M4** — налаштування шуму
- [x] **M5** — регулярні звіти
- [x] **M6** — issue preview
- [ ] M7 — продакшн
