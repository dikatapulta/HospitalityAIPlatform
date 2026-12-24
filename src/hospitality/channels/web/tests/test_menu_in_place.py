"""Экран меню после «+» не пересобирается: фото, чипсы и полоса корзины на месте (#1747).

Раньше каждое «+» рисовало меню заново через `innerHTML`: фото на миг сменялись плашками
с буквой, чипс раздела прыгал на первый, полоса «Корзина» выезжала снова. Подстрока в
тексте скрипта этого не стережёт, поэтому исполняется вся страница `menu/page.py`: настоящий
node и страница-заглушка — разбор HTML самой страницы, узлы с тождеством, прокрутка и
история браузера. Нет node — тест красный.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from hospitality.channels.web.menu import page
from hospitality.channels.web.menu.schemas import MenuData

SECTIONS = 3
ITEMS = 3
SECTION_HEIGHT = 1000
# Прокрутка, при которой третий раздел стоит под чипсами: шапка витрины 200, раздел — на 100.
AT_THIRD_SECTION = 2 * SECTION_HEIGHT + 100


def _uuid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


def _catalog(kind: str, base: int) -> dict[str, Any]:
    """Три раздела по три товара; у последнего товара раздела фото нет."""
    sections = []
    for section in range(SECTIONS):
        section_id = _uuid(base + 900 + section)
        items = [
            {
                "id": _uuid(base + section * 10 + item),
                "section_id": section_id,
                "position": item,
                "names": {"ru": "Блюдо", "kk": "Тағам", "en": "Dish"},
                "descriptions": None,
                "price_minor": 100_000,
                "is_available": True,
                "hidden_at": None,
                "photo_file_id": None if item == ITEMS - 1 else _uuid(base + 500 + item),
            }
            for item in range(ITEMS)
        ]
        names = {"ru": f"Раздел {section}", "kk": f"Бөлім {section}", "en": f"Section {section}"}
        sections.append(
            {"id": section_id, "catalog": kind, "position": section, "names": names, "items": items}
        )
    return {
        "catalog": kind,
        "accepting_orders": True,
        "service_charge_percent": "0",
        "delivery_note": None,
        "sections": sections,
    }


BASES = {"restaurant": 1000, "shop": 2000}
DATA: dict[str, Any] = {
    "room_number": "101",
    "languages": ["kk", "ru", "en"],
    "catalogs": [_catalog(kind, base) for kind, base in BASES.items()],
    "orders": [],
}

# Мини-DOM: разбор HTML страницы и селекторы, которыми пользуется скрипт меню. Раздел стоит
# на своём месте страницы (SECTION_HEIGHT), остальная геометрия тесту не нужна.
_HARNESS = r"""
const vm = require("node:vm");
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const settle = () => new Promise((done) => setTimeout(done, 5));
const VOID = new Set(["img", "meta", "br", "input"]);
const ENTITIES = { lt: "<", gt: ">", quot: '"', "#39": "'", amp: "&" };
const unescape = (s) => s.replace(/&(lt|gt|quot|#39|amp);/g, (all, name) => ENTITIES[name]);
const TAG = /(<!--[\s\S]*?-->)|<(\/?)([a-z0-9]+)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*(\/?)>|([^<]+)/gi;
const log = { current: [], rise: 0 };
let page;

class Node {
  constructor(tag) {
    Object.assign(this, { tag, attrs: {}, kids: [], parentNode: null, style: {} });
  }
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
  setAttribute(name, value) {
    const changed = this.attrs[name] !== value;
    if (name === "aria-current" && changed) log.current.push([this.textContent, value]);
    this.attrs[name] = value;
  }
  get dataset() {
    const key = (name) => "data-" + name.replace(/[A-Z]/g, (c) => "-" + c.toLowerCase());
    return new Proxy(this, { get: (node, name) => node.attrs[key(String(name))] });
  }
  get hidden() { return "hidden" in this.attrs; }
  set hidden(on) { if (on) this.attrs.hidden = ""; else delete this.attrs.hidden; }
  get classList() {
    const node = this, list = () => (node.attrs.class || "").split(/\s+/).filter(Boolean);
    return {
      contains: (c) => list().includes(c),
      add(c) { if (!list().includes(c)) node.attrs.class = [...list(), c].join(" "); },
      remove(c) { node.attrs.class = list().filter((x) => x !== c).join(" "); },
    };
  }
  get textContent() {
    return this.kids.map((k) => (typeof k === "string" ? k : k.textContent)).join("");
  }
  set textContent(value) { this.kids = [String(value)]; }
  set innerHTML(html) { this.kids = parse(html, this); }
  set outerHTML(html) {
    const fresh = parse(html, this.parentNode);
    this.parentNode.kids.splice(this.parentNode.kids.indexOf(this), 1, ...fresh);
    this.parentNode = null;
  }
  remove() {
    this.parentNode.kids = this.parentNode.kids.filter((k) => k !== this);
    this.parentNode = null;
  }
  all() { return this.kids.flatMap((k) => (typeof k === "string" ? [] : [k, ...k.all()])); }
  contains(node) { return !!node && (node === this || this.contains(node.parentNode)); }
  matches(selector) {
    return selector.split(",").some((one) => {
      const parts = one.trim().split(/\s+/);
      if (!fits(this, parts.pop())) return false;
      let up = this.parentNode;
      for (; parts.length && up; up = up.parentNode) if (fits(up, parts.at(-1))) parts.pop();
      return !parts.length;
    });
  }
  closest(selector) {
    if (this.matches(selector)) return this;
    return this.parentNode ? this.parentNode.closest(selector) : null;
  }
  querySelectorAll(selector) { return this.all().filter((node) => node.matches(selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  getBoundingClientRect() {
    const section = this.attrs["data-section"];
    return { left: 0, top: section ? 200 + section * input.height - page.scrollY : 0 };
  }
  scrollBy() {}
  addEventListener() {}
  focus() { focused = this; }
}
function fits(node, compound) {
  return (compound.match(/[#.]?[\w-]+|\[[^\]]+\]/g) || []).every((part) => {
    if (part[0] === "#") return node.attrs.id === part.slice(1);
    if (part[0] === ".") return node.classList.contains(part.slice(1));
    if (part[0] !== "[") return node.tag === part;
    const [, name, value] = part.match(/\[([\w-]+)(?:="([^"]*)")?\]/);
    return name in node.attrs && (value === undefined || node.attrs[name] === value);
  });
}
function parse(html, parent) {
  const root = { kids: [] }, stack = [root];
  for (const [, comment, close, tag, attrs, selfClose, text] of html.matchAll(TAG)) {
    const top = stack[stack.length - 1];
    if (comment) continue;
    if (text) { top.kids.push(unescape(text)); continue; }
    if (close) { stack.pop(); continue; }
    const node = new Node(tag);
    for (const [, name, value] of attrs.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) {
      node.attrs[name] = unescape(value || "");
    }
    if (node.classList.contains("rise")) log.rise += 1;
    node.parentNode = top === root ? parent : top;
    top.kids.push(node);
    if (!selfClose && !VOID.has(tag)) stack.push(node);
  }
  return root.kids;
}

const body = new Node("body");
body.innerHTML = input.body;
const texts = new Node("script");
texts.textContent = input.texts;
let focused = body;
const listeners = { document: {}, window: {} };
const listen = (where) => (type, run) => { (listeners[where][type] ??= []).push(run); };
const fire = (where, type, event) => (listeners[where][type] || []).forEach((run) => run(event));
const entries = [null];
const push = (state) => entries.push(state);
page = {
  document: {
    documentElement: { scrollHeight: 200 + input.height * 3 + 132, lang: "" },
    getElementById: (id) => (id === "menu-texts" ? texts : null),
    querySelector: (s) => body.querySelector(s), querySelectorAll: (s) => body.querySelectorAll(s),
    addEventListener: listen("document"),
    get activeElement() { return body.contains(focused) ? focused : body; },
  },
  location: { pathname: "/g/hotel/101/menu", hash: "", href: "" },
  history: {
    get state() { return entries[entries.length - 1]; },
    pushState: push, replaceState: (state) => { entries.pop(); push(state); },
    // Как браузер: сначала popstate, потом прокрутка, на которой гость уходил с экрана.
    go(steps) {
      setTimeout(() => {
        entries.splice(steps);
        fire("window", "popstate", { state: page.history.state });
        scroll(kept);
      }, 0);
    },
  },
  sessionStorage: { getItem: (key) => (key === "rs-lang" ? '"ru"' : null), setItem() {} },
  navigator: { languages: ["ru"] }, crypto: { randomUUID: () => "key-key-key" },
  fetch: async () => ({ ok: true, status: 200, json: async () => structuredClone(input.data) }),
  requestAnimationFrame: (run) => setTimeout(run, 0), cancelAnimationFrame: clearTimeout,
  setTimeout, clearTimeout, scrollY: 0, innerHeight: 800,
  scrollTo(x, y) { scroll(y); }, addEventListener: listen("window"),
};
page.window = page;
let kept = 0;
function scroll(y) { if (page.scrollY !== y) { page.scrollY = y; fire("window", "scroll", {}); } }

const $ = (selector) => body.querySelector(selector);
const dish = () => $('[data-open="' + input.item + '"]').closest(".dish");
async function click(node) {
  node.focus();
  fire("document", "click", { target: node });
  await settle();
  await settle();
}
const photos = () => body.querySelectorAll(".dish img");
let before = [], cartButton = null;
const steps = {
  shop: () => click($('[data-tab="shop"]')),
  // Гость у третьего раздела: блюдо теста — там.
  scroll: () => { kept = input.scroll; scroll(kept); },
  mark: () => {
    before = photos(); cartButton = $('[data-act="cart"]'); log.current = []; log.rise = 0;
  },
  add: () => click(dish().querySelector("[data-add]")),
  dec: () => click(dish().querySelector("[data-dec]")),
  open: () => click(dish().querySelector(".dish-open")),
  "sheet-add": () => click($("#sheet-add")),
  cart: () => click($('[data-act="cart"]')),
  back: () => click($('[data-act="menu"]')),
  clear: () => click($('[data-act="clear"]')),
  undo: () => click($('[data-act="undo"]')),
  kk: () => click($('[data-lang="kk"]')),
  "sold-out": () => { input.data.catalogs[0].sections[2].items[0].is_available = false; },
  broken: () => fire("document", "error", { target: dish().querySelector("img") }),
};
(async () => {
  vm.runInNewContext(input.js, page);
  await settle();
  for (const name of input.steps) { await steps[name](); await settle(); }
  const now = photos(), shown = dish().querySelector(".stepper .num"), bar = $('[data-act="cart"]');
  const photo = (node) => ({
    waiting: node.classList.contains("has-photo"), image: !!node.querySelector("img"),
    letter: node.textContent,
  });
  console.log(JSON.stringify({
    photos: now.length,
    same_photos: now.length === before.length && now.every((node, i) => node === before[i]),
    chip_changes: log.current, chip: $('.chip[aria-current="true"]').textContent,
    qty: shown ? Number(shown.textContent) : 0,
    bar: bar && bar.textContent, same_bar: !!bar && bar === cartButton,
    bar_hidden: $("#bar").hidden, rises: log.rise, scroll: page.scrollY,
    focus: page.document.activeElement.dataset.add || null,
    dish: photo(dish().querySelector(".photo")),
    plain: photo(body.querySelectorAll(".dish .photo")[2]),
    sold_out: !!$(".dish.stopped"),
  }));
})();
"""


def play(*steps: str, catalog: str = "restaurant") -> dict[str, Any]:
    """Открыть страницу, пройти шаги; блюдо теста — первое в третьем разделе каталога."""
    html = page.render()
    payload = {
        "body": html[html.index("<body>") + len("<body>") : html.index('<script id="menu-texts"')],
        "texts": html.split('type="application/json">', 1)[1].split("</script>", 1)[0],
        "js": page.JS,
        "data": MenuData.model_validate(DATA).model_dump(mode="json"),
        "item": _uuid(BASES[catalog] + 20),
        "height": SECTION_HEIGHT,
        "scroll": AT_THIRD_SECTION,
        "steps": ["shop", *steps] if catalog == "shop" else steps,
    }
    done = subprocess.run(  # noqa: S603 — своя заглушка и свой скрипт
        ["node", "-e", _HARNESS],  # noqa: S607 — node из PATH, как js_check
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    result: dict[str, Any] = json.loads(done.stdout)
    return result


@pytest.mark.parametrize("catalog", ["restaurant", "shop"])
def test_plus_changes_only_the_dish_button_and_the_bar(catalog: str) -> None:
    """Три «+»: узлы фото те же, чипс не двигался, полоса выехала один раз и дальше та же."""
    result = play("scroll", "mark", "add", "add", "add", catalog=catalog)
    assert result["photos"] == SECTIONS * (ITEMS - 1) and result["same_photos"]
    assert result["chip"] == "Раздел 2" and result["chip_changes"] == []
    assert result["scroll"] == AT_THIRD_SECTION
    assert result["qty"] == 3 and result["bar"] == "3Корзина3 000 ₸"
    assert result["rises"] == 1
    # Фокус клавиатуры — на «+» того же блюда, хотя кнопка сменилась на счётчик.
    assert result["focus"] == _uuid(BASES[catalog] + 20)


def test_bar_button_stays_the_same_node_after_it_appeared() -> None:
    result = play("scroll", "add", "mark", "add", "dec")
    assert result["same_bar"] and result["rises"] == 0
    assert result["qty"] == 1 and result["bar"] == "1Корзина1 000 ₸"


def test_minus_to_zero_returns_the_plus_button_and_hides_the_bar() -> None:
    result = play("scroll", "add", "mark", "dec")
    assert result["same_photos"] and result["qty"] == 0 and result["bar_hidden"]
    assert result["focus"] == _uuid(1020)


def test_adding_from_the_dish_sheet_keeps_the_photos() -> None:
    result = play("scroll", "mark", "open", "sheet-add")
    assert result["same_photos"] and result["qty"] == 1 and result["chip_changes"] == []


def test_undo_after_clear_keeps_the_photos() -> None:
    result = play("scroll", "add", "add", "cart", "clear", "mark", "undo")
    assert result["same_photos"] and result["chip_changes"] == []
    assert result["qty"] == 2 and result["bar"] == "2Корзина2 000 ₸"


def test_back_from_the_cart_stands_at_the_same_section() -> None:
    """«Назад» к меню: прокрутка та же, чипс сразу верный, полоса не выезжает заново."""
    result = play("scroll", "add", "cart", "mark", "back")
    assert result["scroll"] == AT_THIRD_SECTION
    assert result["chip"] == "Раздел 2" and result["chip_changes"] == []
    assert result["rises"] == 0 and result["qty"] == 1


def test_language_switch_draws_the_right_section_at_once() -> None:
    result = play("scroll", "add", "mark", "kk")
    assert result["chip"] == "Бөлім 2" and result["chip_changes"] == []
    assert result["bar"] == "1Себет1 000 ₸" and result["rises"] == 0


def test_menu_is_redrawn_only_when_the_hotel_changed_it() -> None:
    """Фоновое обновление после «Назад»: то же меню — узлы те же, «Нет в наличии» — на экране."""
    assert not play("scroll", "add", "cart", "back")["sold_out"]
    changed = play("scroll", "add", "cart", "sold-out", "back")
    assert changed["sold_out"] and changed["qty"] == 0


def test_letter_only_without_a_photo_or_after_a_failed_one() -> None:
    """Пока фото грузится, под ним спокойный фон без буквы; не загрузилось — буква вернулась."""
    loading = play("scroll")
    assert loading["dish"] == {"waiting": True, "image": True, "letter": "Б"}
    assert loading["plain"] == {"waiting": False, "image": False, "letter": "Б"}
    assert play("scroll", "broken")["dish"] == {"waiting": False, "image": False, "letter": "Б"}
    # Букву под фото прячет стиль класса: в разметке она остаётся на случай ошибки загрузки.
    rule = page.CSS.split(".photo.has-photo {", 1)[1].split("}", 1)[0]
    assert "color: transparent" in rule and "background: var(--surface-2)" in rule
