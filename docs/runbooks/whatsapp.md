# Runbook — канал WhatsApp: номер у Meta, вебхук, шаблоны ([spec 0102](../specs/0102-whatsapp-channel.md))

> Ручные шаги основателя: код канала готов и выключен (`ENABLE_WHATSAPP=false`). Подключение — напрямую к
> Cloud API Meta ([ADR-031](../adr/ADR-031-whatsapp-cloud-api-direct.md)). Секреты — только в `.env` контура
> ([secrets.md](secrets.md)). На копии отеля канал включается после допсоглашения, которое называет Meta
> субоператором ([pilot-copy.md](pilot-copy.md), «Допсоглашение с отелем»); на staging — с синтетикой.

## Что должно получиться

Гость пишет на номер отеля в WhatsApp → Meta шлёт подписанный `POST` на
`https://<контур>/channels/whatsapp/webhook` → гость получает экран согласия, затем просьбу прислать комнату
и код заселения → дальше — тот же консьерж, что в Telegram и веб-чате. Итог заявки приходит ему в WhatsApp.

## Шаг 1. Аккаунт и проверка бизнеса (срок задаёт Meta)

1. [business.facebook.com](https://business.facebook.com) — аккаунт Meta Business **отеля**; «Центр безопасности»
   → проверка бизнеса (документы юрлица отеля).
2. Номер — **отдельный**, не тот, которым пользуется ресепшен: на номере Cloud API не должно стоять обычное
   приложение WhatsApp. Подойдёт новая SIM или городской номер, на который придёт код по SMS или звонку.

## Шаг 2. Приложение, номер и оплата

1. [developers.facebook.com](https://developers.facebook.com) → «Мои приложения» → создать приложение типа
   «Бизнес», привязать к аккаунту отеля → добавить продукт **WhatsApp**.
2. WhatsApp → «Настройка API» → добавить номер из шага 1, подтвердить кодом. Запомнить **Phone number ID**
   (число) — это `WHATSAPP_PHONE_NUMBER_ID`, не секрет.
3. WhatsApp Manager → «Оплата» → способ оплаты. Без него сверх 1000 ответов в месяц сообщения не уходят.
4. «Пользователи системы» в настройках бизнеса → системный пользователь с ролью администратора → назначить
   ему приложение и аккаунт WhatsApp → «Создать токен» с правами `whatsapp_business_messaging`,
   `whatsapp_business_management`, без срока → это `WHATSAPP_ACCESS_TOKEN`.

## Шаг 3. `.env` контура

```dotenv
ENABLE_WHATSAPP=true
WHATSAPP_TENANT_SLUG=<адрес отеля в платформе>
WHATSAPP_PHONE_NUMBER_ID=<число из шага 2.2>
WHATSAPP_ACCESS_TOKEN=<токен из шага 2.4>
WHATSAPP_APP_SECRET=<приложение → «Настройки» → «Основное» → «Секрет приложения»>
WHATSAPP_VERIFY_TOKEN=<openssl rand -hex 32>
WHATSAPP_CHAT_KEY=<openssl rand -hex 32>
# Необязательно: дневной потолок исходящих за UTC-сутки, умолчание 500 (spec 0102 §4.6)
# WHATSAPP_DAILY_OUTBOUND_LIMIT=500
```

Потолок держит расход, когда на номер пишут чужие: сверх него сообщения до 00:00 UTC (05:00 по Алматы) не
уходят, в канал алертов приходит `ERR-WHATSAPP-007`. Число — с запасом над обычным днём отеля: строка «WhatsApp
с начала месяца» в копии утренней сводки, делённая на число дней.

Затем в папке контура `docker compose -f docker-compose.staging.yml --env-file .env up -d app worker`: вебхук
принимает `app`, итог заявки гостю шлёт воркер. Образ контура должен уже содержать канал (на копии отеля —
метка кандидата не старше этого PR, [pilot-copy.md](pilot-copy.md)). Чего-то не хватает — в журнале
`ERR-WHATSAPP-002`.

## Шаг 4. Вебхук

WhatsApp → «Конфигурация» → «Вебхук» → «Изменить»: адрес `https://<контур>/channels/whatsapp/webhook`,
«Подтверждающий маркер» — `WHATSAPP_VERIFY_TOKEN` → «Подтвердить и сохранить» (403 — маркер не совпал
или канал выключен). Ниже — подписаться на поле **messages**.

Проверка: написать на номер с личного телефона — придёт экран согласия с тремя кнопками.

## Шаг 5. Шаблоны — для сообщений, когда гость молчит больше суток

WhatsApp Manager → «Шаблоны сообщений» → создать четыре шаблона категории «Utility» — имена, языки и тексты —
в [записи founder-review](../founder-review/2026-12-16-pr1192-whatsapp.md). После одобрения вписать их в
конфиг отеля (`whatsapp_templates`, вид → имя и языки; первый язык — запасной) — в psql контура
(`docker compose -f docker-compose.staging.yml --env-file .env exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'`)
одним запросом, ответ — `UPDATE 1`:

```sql
UPDATE tenants SET config = jsonb_set(config, '{whatsapp_templates}', '{
  "request_done": {"name": "request_done", "languages": ["ru", "kk", "en"]},
  "request_done_partial": {"name": "request_done_partial", "languages": ["ru", "kk", "en"]},
  "request_cancelled": {"name": "request_cancelled", "languages": ["ru", "kk", "en"]},
  "request_reopened": {"name": "request_reopened", "languages": ["ru", "kk", "en"]}
}') WHERE slug = '<адрес отеля>';
```

Сразу после `UPDATE` — проверка, что конфиг отеля читается: опечатка в коде языка, виде или ключе база примет
молча, а чат по QR и кабинет отеля через несколько секунд начнут отвечать ошибкой 500 (`ERR-PLATFORM-006`).
Команда только читает; в ответе — список видов:

```bash
docker compose -f docker-compose.staging.yml --env-file .env exec -T app python - <<'PY'
import asyncio
from sqlalchemy import select
from hospitality.platform.config import load_tenant_config
from hospitality.platform.models import Tenant
from hospitality.shared.db import platform_session_scope

async def main() -> None:
    async with platform_session_scope() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == "<адрес отеля>"))
        print(sorted((await load_tenant_config(session, tenant_id)).whatsapp_templates))

asyncio.run(main())
PY
```

Для запроса выше ответ — `['request_cancelled', 'request_done', 'request_done_partial', 'request_reopened']`. Вместо списка —
ошибка с `ERR-PLATFORM-006`: **сразу** откатить шаблоны тем же psql, ответ — `UPDATE 1`, затем повторить
проверку (ответ — `[]`):

```sql
UPDATE tenants SET config = config - 'whatsapp_templates' WHERE slug = '<адрес отеля>';
```

Что именно не так, называет строка `tenant_config_invalid` в логах app (поле — путь до ошибки); исправить
текст запроса и вписать заново.

Языки — коды ровно как в WhatsApp Manager: шаблон, одобренный на «English (US)», — `en_US`, а не `en`.
Шаблон, ещё не одобренный Meta, в конфиг не вписывать: Meta откажет, и гость, молчащий больше суток, итога
не получит — служба увидит «⚠️ WhatsApp: … канал сейчас не может его отправить» (`ERR-WHATSAPP-004`),
а без чата службы в Telegram — плашку в кабинете.
Повторный онбординг отеля (`tools/onboard_tenant`) шаблоны сохраняет.

Вид без шаблона — гостю, молчащему больше суток, сообщение не уходит, служба получает «⚠️ WhatsApp: …» в
свой чат Telegram, а без такого чата — плашку «Гостю … не ушло сообщение в WhatsApp» в кабинете
(`ERR-WHATSAPP-004`, spec 0102 §4.2).

## Сколько это стоит

Строка «WhatsApp с начала месяца» в копии утренней сводки основателю: отправлено, платных по данным Meta,
из них шаблонов. Ставка — карта тарифов Meta для Казахстана на дату включения (spec 0102 §2). Больше
`WHATSAPP_DAILY_OUTBOUND_LIMIT` сообщений за сутки канал не отправит (шаг 3).
