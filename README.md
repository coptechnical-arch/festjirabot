# jira-tg-bot

Внутрішній Telegram-бот для одного інстансу Jira Cloud: сповіщення про зміни в
задачах, підписки на проєкти/задачі/JQL та регулярні звіти.

Особливість: інстанс Jira один, але авторизація — індивідуальна для кожного
користувача через OAuth 2.0 3LO. Бот показує людині рівно те, що вона й так
бачить у Jira: перед кожною відправкою задача перечитується **її токеном**, і
`403/404` означає «мовчимо».

## Команди

| Команда | Що робить |
|---|---|
| `/start` | Привітання і що вміє бот |
| `/connect` | Підключити акаунт Jira (у групі — з попередженням про приватність; у топіку — лише для цього топіка) |
| `/disconnect` | Відключити акаунт, видалити токени, підписки і звіти цього чату |
| `/status` | Акаунт, стан токена, кількість підписок і звітів, остання доставка, стан вебхуків |
| `/watch` | Підписка: проєкт, задача, JQL або збережений фільтр Jira; далі — чекбокси, про що саме повідомляти |
| `/unwatch`, `/watchlist` | Прибрати підписку / показати всі |
| `/issues` | Разовий запит: `/issues <JQL>` або пресети |
| `/filters` | Збережені фільтри Jira цього акаунта |
| `/schedule`, `/schedules` | Регулярні звіти: створити / список із «надіслати зараз» |
| `/settings` | Поля в повідомленнях, тихі години, таймзона, налаштування підписок |
| `/help`, `/cancel` | Довідка / перервати діалог |

## Архітектура

Два процеси:

| Процес | Команда | Відповідальність |
|---|---|---|
| `app` | `uvicorn app.main:app` | Приймає вебхуки Jira / Telegram і OAuth callback, валідує, кладе в чергу, віддає 200 за <100 мс |
| `worker` | `arq app.worker.WorkerSettings` | Уся бізнес-логіка: обробка подій, перевірка прав, рендер, відправка, звіти, refresh токенів і вебхуків |

Розділення обов'язкове: Jira ретраїть повільні вебхуки, що породжує дублі.

Ключові рішення:

- **Вебхуки ≠ підписки.** Atlassian дозволяє один callback URL на застосунок,
  тож сервіс реєструє кілька інстансових вебхуків із фільтром
  `project IN (...)`, а маршрутизацію до чатів робить у себе через
  `subscriptions`. Список проєктів визначається **з самих підписок**: ключ
  проєкту, проєкт із ключа задачі або проєкти, названі всередині JQL/фільтра.
  Якщо JQL не називає жодного проєкту (`assignee = currentUser()`), вебхук
  реєструється на всі видимі власнику застосунку проєкти. Після кожної зміни
  підписок реєстрація оновлюється сама; `JIRA_WATCHED_PROJECTS` — лише
  необов'язковий стартовий список.
- **Динамічні вебхуки живуть 30 днів** — щоденний cron о 03:17 UTC викликає
  `PUT /rest/api/3/webhook/refresh`. `/status` показує, скільки лишилось.
- **Ідемпотентність.** Подія дедуплікується за `sha256` у `event_inbox`, а пара
  (подія, підписка) резервується в `deliveries` до відправки — повторний запуск
  джоба не може продублювати повідомлення.
- **Відкладена доставка.** Тихі години й батчинг не втрачають повідомлень:
  доставка вже зарезервована, а сама відправка переноситься окремим джобом.
- **Топік — окремий чат.** Ідентичність розмови — це пара
  `(telegram_chat_id, message_thread_id)`, тож одна супергрупа тримає стільки
  незалежних підключень, підписок і налаштувань, скільки в ній топіків.
  `message_thread_id = 0` означає «без топіка»: приватний чат, звичайна група
  або General у форумі. Нуль, а не `NULL`, бо Postgres вважає `NULL` різними
  значеннями і той самий чат можна було б створити двічі.

## Відхилення від ТЗ (обмеження Atlassian API)

Перевірено за документацією і OpenAPI-специфікацією Atlassian:

1. **Пошук — через `/rest/api/3/search/jql`.** Старий `/rest/api/3/search`
   виводиться з ужитку (CHANGE-2046): пагінація токенами (`nextPageToken`),
   `total`/`startAt` не повертаються. Лічильник — `/search/approximate-count`,
   валідація JQL — `/jql/parse`.
2. **PKCE не використовується** — Atlassian Cloud 3LO його не документує. Бот
   є confidential client, CSRF-захист забезпечує одноразовий `state` (TTL 10 хв).
   Колонка `oauth_states.code_verifier` лишена nullable про запас.
3. **Немає подій вкладень.** Динамічні вебхуки їх не пропонують — зміни
   вкладень приходять усередині `jira:issue_updated` як поле `Attachment`,
   тому підписка `attachment` матчиться саме так.
4. **Вебхуки бачить лише власник застосунку.** Для непублічних OAuth-застосунків
   Atlassian доставляє події, тільки якщо їх зареєстрував власник app — звідси
   `JIRA_WEBHOOK_OWNER_ACCOUNT_ID`.
5. **`/disconnect` не відкликає токен на боці Atlassian** — програмного
   revoke-ендпоїнта не існує. Бот видаляє все локально і дає посилання на
   <https://id.atlassian.com/manage-profile/apps>.
6. **Топіки визначаються за `is_topic_message`, не за `message_thread_id`.**
   Telegram проставляє `message_thread_id` і для звичайних відповідей у
   супергрупі, тож окремий топік від ланцюжка відповідей відрізняє лише
   `is_topic_message` — те саме правило застосовує й сам aiogram, коли
   відповідає на повідомлення.
7. **Налаштування подій — на рівні підписки**, чекбоксами: кожна подія
   (нова задача, коментар, вкладення) і кожне поле (статус, виконавець,
   пріоритет, дедлайн, назва, опис, мітки, кастомні поля) вмикається окремо,
   плюс тумблер «разом із моїми змінами». Глобального дефолту в чаті немає —
   `/watch` і так завжди це питає.
8. **Сайт і cloudId беруться з підключення**, а не з конфігу: `accessible-resources`
   повертає і `id`, і `url`, вони зберігаються в акаунті. `JIRA_CLOUD_ID` та
   `JIRA_SITE_URL` лишились необов'язковими — заповнюй, лише якщо треба
   прив'язати бота до одного конкретного сайту.

## Підняття з нуля

### 1. Atlassian

1. [developer.atlassian.com/console/myapps](https://developer.atlassian.com/console/myapps)
   → **Create** → **OAuth 2.0 integration**.
2. **Permissions** → Jira API → **Configure** → вкладка **Classic scopes** →
   увімкнути:
   - `read:jira-work` (View Jira issue data)
   - `read:jira-user` (View user profiles)
   - `manage:jira-webhook` (Manage webhooks) — **обов'язково**, інакше
     реєстрація динамічних вебхуків повертає `401`, хоча решта API працює.

   Без перших двох Atlassian відповість «app has requested Jira API scopes that
   have not been added». Якщо скоуп додано вже після підключення — треба
   виконати `/disconnect` і `/connect` заново: старий токен видано без нього.
3. **Authorization** → OAuth 2.0 (3LO) → Callback URL:
   `https://<домен>/oauth/callback` (точно, без слеша в кінці).
4. **Settings** → скопіювати Client ID і Secret.
5. `cloudId`: `curl -s https://<site>.atlassian.net/_edge/tenant_info`.

### 2. Telegram

@BotFather → `/newbot` → взяти токен. Вебхук і список команд бот виставляє собі
сам при старті воркера, окремих дій не треба.

### 3. Інфраструктура

- Postgres (Supabase): рядок із **Connection pooling (6543)** для `DATABASE_URL`
  і **Direct (5432)** для `DATABASE_URL_DIRECT`.
- Redis: `fly redis create` (Upstash) або будь-який `rediss://`.

### 4. Локальний запуск

```bash
cp .env.example .env          # заповнити значення
docker compose up --build     # postgres + redis + міграції + api + worker
curl -s localhost:8080/health
```

Без Docker:

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --reload --port 8080   # термінал 1
arq app.worker.WorkerSettings               # термінал 2
```

### 5. Деплой на Fly.io

```bash
fly launch --no-deploy
fly secrets set \
  TELEGRAM_BOT_TOKEN="..." TELEGRAM_WEBHOOK_SECRET="$(openssl rand -hex 32)" \
  PUBLIC_BASE_URL="https://<app>.fly.dev" \
  JIRA_CLIENT_ID="..." JIRA_CLIENT_SECRET="..." JIRA_CLOUD_ID="..." \
  JIRA_SITE_URL="https://<site>.atlassian.net" \
  JIRA_WEBHOOK_SECRET="$(openssl rand -hex 32)" \
  DATABASE_URL="..." DATABASE_URL_DIRECT="..." REDIS_URL="..." \
  ENCRYPTION_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
  -a <app>
fly deploy
```

Після першого `/connect` візьми `accountId` власника застосунку (він є в логах
події `oauth_connected`) і додай:

```bash
fly secrets set JIRA_WEBHOOK_OWNER_ACCOUNT_ID="..." -a <app>
```

Без цього Atlassian не доставлятиме вебхуки, і `/status` покаже, що їх немає.

`fly.toml` описує два процеси; `release_command` виконує `alembic upgrade head`.
`auto_stop_machines = false` обов'язково — інакше вебхуки Jira потрапляють у
холодний старт і Jira починає ретраї.

## Конфігурація

Усі змінні — у `.env.example`, валідація при старті: якщо чогось бракує, процес
падає одразу, а не на першому запиті.

Нюанси:

- `DATABASE_URL` — pooler (6543). Рушій налаштований із `NullPool` і вимкненим
  кешем prepared statements, інакше під навантаженням буде
  `DuplicatePreparedStatementError`.
- `DATABASE_URL_DIRECT` — direct (5432), лише для Alembic: pooler не тримає
  DDL-транзакції. Пароль зі спецсимволами треба percent-encode'ити (`!` → `%21`).
- `ENVIRONMENT=production` вмикає JSON-логи; у `development` вони людиночитні.

## Експлуатація

- `GET /health/live` — 200, доки процес живий. Саме на це дивиться Fly:
  машина з мертвою базою має лишатись у маршрутизації, інакше Jira й Telegram
  отримають «немає такого сервісу» замість 503, на який вони ретраять.
- `GET /health` — що працює насправді: 200, якщо живі Postgres і Redis, 503
  інакше, зі списком компонентів. Вердикт кешується на 5 с.
- Процеси переживають недоступні залежності: API відкриває порт навіть без
  Redis (ендпоїнти віддають 503, тож Jira і Telegram ретраять, а не втрачають
  подію), воркер стартує без Jira і повторює реєстрацію вебхуків джобом.
- `/status` у будь-якому підключеному чаті показує, чи живі вебхуки і коли була
  остання доставка.
- Логи структуровані (structlog). Токени, тіла коментарів і email у них не
  потрапляють — див. `_REDACTED_KEYS` у `app/logging_setup.py`.
- Sentry вмикається наявністю `SENTRY_DSN`.

Типові події в логах: `jira_event_accepted`, `event_processed`,
`permission_denied`, `delivery_postponed`, `batch_flushed`, `webhooks_refreshed`,
`report_sent`, `jira_account_revoked`.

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

## Статус реалізації

- [x] **M0** — каркас, конфіг, `/health`, Docker, Alembic, CI
- [x] **M1** — OAuth 3LO, `/start`, `/connect`, `/disconnect`, `/status`
- [x] **M2** — Jira-клієнт, ADF-рендерер, `/issues`, `/filters`
- [x] **M3** — вебхуки, підписки, доставка
- [x] **M4** — налаштування шуму: пресети полів, тихі години, батчинг
- [x] **M5** — регулярні звіти
- [x] **M7** — продакшн: деплой, Sentry, логи, README

- [x] **M8** — топіки супергруп: окреме підключення, підписки й налаштування
  для кожного топіка

Поза скоупом v1 (архітектурно не закрито): дії над задачами з Telegram,
створення задач із повідомлень, SLA-алерти, AI-шар, інтеграція з Jira Assets.
