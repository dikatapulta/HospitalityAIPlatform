"""Записки не копятся (spec 0077 §14, #1381): «Ждут меня» по возрасту с плашкой «ждёт 2 дня»
(§14.2), текст утреннего уведомления (§14.3) и строка «Ждёт подписи … · Напомнить» на карточке
(§14.4). Тексты — запись founder-review PR #1384.

С какого времени запись ждёт, решает модуль (`MemoSummary.waiting_since`, §14.1); требование
объяснения ждёт с вручения. Возраст одними словами везде: плашка — «ждёт 2 дня», уведомление
и карточка — «2 дня». «Мои» и «Все» — как были, свежие сверху.
"""

from __future__ import annotations

import uuid
from datetime import datetime, tzinfo
from typing import Any, Final

from hospitality.modules.memos import api as memos_api
from hospitality.platform.staff_auth import StaffContext
from hospitality.shared.humanize import plural
from hospitality.staff_portal import memos_execution_card
from hospitality.staff_portal import memos_execution_texts as etexts
from hospitality.staff_portal import memos_revision_texts as rtexts
from hospitality.staff_portal import memos_texts as texts
from hospitality.staff_portal.memos_people import Person, person_name

_HOUR: Final = 3600
_DAY_HOURS: Final = 24

# Утреннее уведомление (§14.3): без заголовков и текстов — его видно на заблокированном экране.
DIGEST_ONE: Final = "Вас ждёт 1 записка, уже {age}"
DIGEST_MANY: Final = "Вас {verb} {count} {word}, самая старая — {age}"
# «Напомнить» (§14.4).
REMIND_SIGNERS: Final = "Ждёт подписи: {who} · {age}"
REMIND_APPROVERS: Final = "Ждёт подтверждения изменений: {who} · {age}"  # spec 0095 §5.2
REMIND_MY_ANSWER: Final = "Ждёт вашего ответа на вопрос: {who} · {age}"
REMIND_AUTHOR: Final = "Ждёт ответа автора: {who} · {age}"
REMIND_BUTTON: Final = "Напомнить"
REMIND_DONE: Final = "Напомнили."
REMIND_ALREADY: Final = "Уже напоминали сегодня в {time}"
PUSH_REMIND_SIGN: Final = "Напоминание: {number} ждёт вашей подписи"
PUSH_REMIND_APPROVE: Final = (
    "Напоминание: {number} изменили после вашей подписи — посмотрите и подтвердите"
)
PUSH_REMIND_ANSWER: Final = "Напоминание: {number} ждёт вашего ответа"
PUSH_REMIND_EXECUTE: Final = "Напоминание: {number} ждёт исполнения"  # spec 0117 §5


def reminder_pushes(sent: memos_api.MemoReminder) -> list[tuple[list[uuid.UUID], str]]:
    """Пуши «Напомнить» (§14.4), кому какой: автору об ответе, бухгалтерии об исполнении, иначе — о
    подписи, а утверждающему — о правке после его подписи (spec 0095 §5.2)."""
    if sent.to_author:
        text = PUSH_REMIND_ANSWER
    else:
        text = PUSH_REMIND_EXECUTE if sent.to_execute else PUSH_REMIND_SIGN
    rest = [user_id for user_id in sent.user_ids if user_id not in sent.approver_ids]
    pushes = ((rest, text), (sent.approver_ids, PUSH_REMIND_APPROVE))
    return [(ids, body.format(number=sent.number)) for ids, body in pushes if ids]


Entry = tuple[datetime, dict[str, Any]]


def age(since: datetime, now: datetime) -> str:
    """«меньше часа», «3 ч», «2 дня» — полные часы до суток, дальше полные сутки."""
    hours = max(0, int((now - since).total_seconds()) // _HOUR)
    if hours < 1:
        return texts.WAITING_LESS_HOUR
    if hours < _DAY_HOURS:
        return texts.WAITING_HOURS.format(hours=hours)
    days = hours // _DAY_HOURS
    return texts.WAITING_DAYS.format(days=days, word=plural(days, "день", "дня", "дней"))


def label(since: datetime, now: datetime) -> str:
    """Плашка строки «Ждут меня»: «ждёт меньше часа», «ждёт 3 ч», «ждёт 2 дня»."""
    return texts.WAITING_LABEL.format(age=age(since, now))


def arrange(entries: list[Entry], *, waiting: bool, now: datetime) -> list[dict[str, Any]]:
    """Строки вкладки. Ключ строки — с какого времени она ждёт («Ждут меня»: старые сверху,
    с плашкой) или время последнего шага (остальные вкладки: свежие сверху)."""
    if not waiting:
        return [row for _, row in sorted(entries, key=lambda entry: entry[0], reverse=True)]
    return [
        {**row, "waiting": label(since, now)}
        for since, row in sorted(entries, key=lambda entry: entry[0])
    ]


def digest_text(count: int, oldest_since: datetime, now: datetime) -> str:
    """«Вас ждут 3 записки, самая старая — 2 дня»; одна — «Вас ждёт 1 записка, уже 2 дня»."""
    oldest = age(oldest_since, now)
    if count == 1:
        return DIGEST_ONE.format(age=oldest)
    word = plural(count, "записка", "записки", "записок")
    verb = "ждёт" if word == "записка" else "ждут"  # «ждёт 21 записка», «ждут 22 записки»
    return DIGEST_MANY.format(verb=verb, count=count, word=word, age=oldest)


def _who(people: dict[uuid.UUID, Person], user_id: uuid.UUID) -> str:
    """Должность, без неё — имя (как в выборе получателей, #1368)."""
    person = people.get(user_id)
    if person is not None and person.job_title:
        return person.job_title
    return person_name(people, user_id)


def approval_notice(
    memo: memos_api.MemoSummary, people: dict[uuid.UUID, Person], user_id: uuid.UUID
) -> str | None:
    """Строка списка у записки, которую исправили после подписи утверждающего (spec 0095 §5.2): ему
    — «подтвердите», остальным — кого ждём; подтвердили все — None."""
    if user_id in memo.unapproved_ids:
        return rtexts.LIST_APPROVE
    if not memo.unapproved_ids:
        return None
    who = ", ".join(_who(people, approver) for approver in memo.unapproved_ids)
    return rtexts.LIST_AWAITING.format(who=who)


def reminder(
    staff: StaffContext,
    card: memos_api.MemoCard,
    people: dict[uuid.UUID, Person],
    zone: tzinfo,
    now: datetime,
) -> dict[str, Any] | None:
    """Строка «у кого записка стоит» и «Напомнить» (§14.4): автору на подписи — не подписавшие
    этапа, не подтвердившие правку утверждающие и кнопка; автору на вопросе — спросивший, без
    кнопки; спросившему — автор и кнопка; автору согласованной денежной — люди открытого шага
    исполнения (spec 0117 §5), без кнопки, если на шаге он один. Остальным — None. Право кнопки —
    подсказка: модуль проверяет его ещё раз."""
    me = staff.user_id
    is_author = card.author_id == me
    if is_author and (executing := memos_execution_card.waiting_on(card)) is not None:
        ids, started = executing
        others = [user_id for user_id in ids if user_id != me]
        text = etexts.REMIND_EXECUTORS.format(
            who=memos_execution_card.on_step(people, others), age=age(started, now)
        )
        return _with_button(card, text, zone, now) if others else None
    since = card.waiting_since
    if since is None:
        return None
    question = card.questions[-1] if card.questions else None
    if card.status is memos_api.MemoStatus.SIGNING and is_author:
        waiting = [
            row.user_id
            for row in card.signatures
            if row.role is memos_api.SignatureRole.SIGNER
            and row.stage == card.current_stage
            and row.response is None
        ]
        text = " · ".join(
            line.format(who=", ".join(_who(people, user_id) for user_id in ids), age=age(at, now))
            for line, ids, at in (
                (REMIND_SIGNERS, waiting, since),
                (REMIND_APPROVERS, card.unapproved_ids, _asked_at(card) or since),
            )
            if ids
        )
    elif card.status is memos_api.MemoStatus.QUESTION and question is not None and is_author:
        who = _who(people, question.asked_by_id)
        return {"text": REMIND_MY_ANSWER.format(who=who, age=age(since, now)), "button": False}
    elif card.status is memos_api.MemoStatus.QUESTION and question and question.asked_by_id == me:
        text = REMIND_AUTHOR.format(who=_who(people, card.author_id), age=age(since, now))
    else:
        return None
    return _with_button(card, text, zone, now)


def _asked_at(card: memos_api.MemoCard) -> datetime | None:
    """С какого времени ждут утверждающих: с правки, а не с прихода записки на этап."""
    return min(
        (row.requested_at for row in card.approvals if row.user_id in card.unapproved_ids),
        default=None,
    )


def _with_button(
    card: memos_api.MemoCard, text: str, zone: tzinfo, now: datetime
) -> dict[str, Any]:
    """Строка с «Напомнить»; сегодня уже напоминали — кнопка неактивна, время рядом."""
    reminded = card.reminded_at
    today = reminded is not None and memos_api.same_hotel_day(reminded, now, zone)
    return {
        "text": text,
        "button": True,
        "label": REMIND_BUTTON,
        "done": REMIND_DONE,
        "disabled": today,
        "already": (
            REMIND_ALREADY.format(time=reminded.astimezone(zone).strftime("%H:%M"))
            if today and reminded is not None
            else None
        ),
    }
