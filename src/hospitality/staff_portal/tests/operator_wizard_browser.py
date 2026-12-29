"""Браузер для тестов мастера оператора: поля формы страницы — как их отправит браузер.

Разбор HTML страницы (`html.parser`): поля всех шагов, в том числе скрытых (`hidden`
поля не выключает), отмеченные радиокнопки, выбранные опции, текст `textarea`. Кнопки
не входят — нажатая добавляется отдельно (`press`). Так тест проверяет и шаблон:
поле, которое шаблон забыл, не дошло бы и до сервера.
"""

from __future__ import annotations

from html.parser import HTMLParser

from httpx import AsyncClient, Response

from tests.test_operator_auth import create_operator, current_code
from tests.test_staff_auth import PASSWORD, unique_login

SAME_ORIGIN = {"origin": "https://test"}
Fields = list[tuple[str, str]]


class _FormFields(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.fields: Fields = []
        self._textarea: str | None = None
        self._text = ""
        self._select: str | None = None
        self._select_value: str | None = None
        self._first_option: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {key: value or "" for key, value in attrs}
        name = attr.get("name")
        if tag == "input" and name and attr.get("type") not in {"submit", "button"}:
            if attr.get("type") not in {"radio", "checkbox"} or "checked" in attr:
                self.fields.append((name, attr.get("value", "")))
        elif tag == "textarea" and name:
            self._textarea, self._text = name, ""
        elif tag == "select" and name:
            self._select, self._select_value, self._first_option = name, None, None
        elif tag == "option" and self._select is not None:
            value = attr.get("value", "")
            self._first_option = self._first_option if self._first_option is not None else value
            if "selected" in attr:
                self._select_value = value

    def handle_data(self, data: str) -> None:
        if self._textarea is not None:
            self._text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "textarea" and self._textarea is not None:
            self.fields.append((self._textarea, self._text))
            self._textarea = None
        elif tag == "select" and self._select is not None:
            value = self._select_value if self._select_value is not None else self._first_option
            self.fields.append((self._select, value or ""))
            self._select = None


def form_fields(html: str) -> Fields:
    parser = _FormFields()
    parser.feed(html)
    return parser.fields


def with_values(fields: Fields, **values: str) -> Fields:
    """Те же поля, где у названных — новое значение (поле без значения добавляется)."""
    result = [(name, values.get(name, value)) for name, value in fields]
    present = {name for name, _ in fields}
    result.extend((name, value) for name, value in values.items() if name not in present)
    return result


async def press(
    client: AsyncClient, path: str, page: Response, button: tuple[str, str], **values: str
) -> Response:
    """Отправить форму страницы `page` кнопкой `button` с правками `values`."""
    fields = with_values(form_fields(page.text), **values) + [button]
    return await client.post(path, data=_as_data(fields), headers=SAME_ORIGIN)


def _as_data(fields: Fields) -> dict[str, list[str]]:
    data: dict[str, list[str]] = {}
    for name, value in fields:
        data.setdefault(name, []).append(value)
    return data


async def operator_session(client: AsyncClient) -> str:
    """Войти оператором в этом клиенте; вернуть его логин."""
    operator = unique_login()
    _, secret = await create_operator(operator)
    response = await client.post(
        "/operator/login",
        data={"login": operator, "password": PASSWORD, "code": current_code(secret)},
        headers=SAME_ORIGIN,
    )
    assert response.status_code == 303, response.text
    return operator
