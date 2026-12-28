"""Карточки шага Welcome-тренинга глазами сотрудника (spec 0118 §3–4, §8).

Курс хранит имена файлов и должности; здесь к ним приложены фото, человек на месте сейчас и
что из этого — своё: человек дорожки сотрудника и его место работы.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hospitality.modules.mentor.welcome_course import Card, CardText, Step
from hospitality.modules.mentor.welcome_models import MentorWelcomeImage, MentorWelcomePerson
from hospitality.modules.mentor.welcome_schemas import (
    CardPerson,
    CardPlace,
    CardRoute,
    WelcomeCardRead,
)


def show_cards(
    step: Step,
    images: Mapping[str, uuid.UUID],
    people: Mapping[str, MentorWelcomePerson],
    tracks: Collection[str],
    *,
    kazakh: bool,
) -> tuple[WelcomeCardRead, ...]:
    """Карточки шага; `people` — люди этого шага по должности, `tracks` — дорожки сотрудника."""
    persons = _persons(step, people, tracks, kazakh=kazakh)
    return tuple(_card(card, images, persons, tracks, kazakh=kazakh) for card in step.cards)


async def course_images(session: AsyncSession) -> dict[str, uuid.UUID]:
    """Файлы фото курса по имени в архиве."""
    rows = await session.execute(select(MentorWelcomeImage.name, MentorWelcomeImage.file_id))
    return {name: file_id for name, file_id in rows}


def photo_of(images: Mapping[str, uuid.UUID], name: str | None) -> uuid.UUID | None:
    return None if name is None else images.get(name)


@dataclass(frozen=True)
class _Person:
    card: CardPerson
    shared: bool  # не привязан к дорожке — общий для всех


def _persons(
    step: Step,
    people: Mapping[str, MentorWelcomePerson],
    tracks: Collection[str],
    *,
    kazakh: bool,
) -> dict[str, _Person]:
    """Люди всех карточек шага по русской должности: она — ключ места и цель «С чем вы пришли»."""
    persons: dict[str, _Person] = {}
    for card in step.cards:
        shown = _text(card, kazakh=kazakh).people
        for slot, text, own in zip(card.ru.people, shown, card.people_tracks, strict=True):
            row = people.get(slot.position)
            person = CardPerson(
                position=text.position,
                topics=text.topics,
                full_name=None if row is None else row.full_name,
                photo_file_id=None if row is None else row.photo_file_id,
                mine=any(name in tracks for name in own),
            )
            persons[slot.position] = _Person(person, shared=not own)
    return persons


def _one_to_go_to(positions: Sequence[str], persons: Mapping[str, _Person]) -> CardPerson:
    """Один человек из названных: свой, иначе общий для всех, иначе первый."""
    named = [persons[position] for position in positions]
    named.sort(key=lambda person: (not person.card.mine, not person.shared))
    return named[0].card


def _text(card: Card, *, kazakh: bool) -> CardText:
    return (card.kk if kazakh else None) or card.ru


def _card(
    card: Card,
    images: Mapping[str, uuid.UUID],
    persons: Mapping[str, _Person],
    tracks: Collection[str],
    *,
    kazakh: bool,
) -> WelcomeCardRead:
    """Карточка на языке показа. Место работы узнаётся по русскому названию — как у «Место:»."""
    text = _text(card, kazakh=kazakh)
    own_places = {name.casefold() for name in tracks}
    places = tuple(
        CardPlace(
            name=place.name,
            floor=place.floor,
            hours=place.hours,
            photo_file_id=photo_of(images, photo),
            mine=source.name.casefold() in own_places,
        )
        for source, place, photo in zip(card.ru.places, text.places, card.place_photos, strict=True)
    )
    return WelcomeCardRead(
        kind=card.kind,
        title=text.title,
        photo_file_id=photo_of(images, card.photo),
        blocks=text.blocks,
        people=tuple(persons[slot.position].card for slot in card.ru.people),
        places=places,
        faq=text.faq,
        routes=tuple(
            CardRoute(
                question=route.question,
                note=route.note,
                person=_one_to_go_to(route.positions, persons),
            )
            for route in text.routes
        ),
        choices=text.choices,
    )
