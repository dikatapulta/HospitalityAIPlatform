/* Поиск сотрудника в списке с галочками и плашки выбранных (#1368; окна выбора черновика —
 * templates/_memo_picker.html, поручение и настройка шаблона возврата). Фильтр — в браузере по уже отданному списку, без запросов к серверу; кого
 * можно выбрать, решает сервер, как и раньше. Контракт внутри [data-people-search]:
 *   [data-people-search-input] — поле; [data-people-search-note] (data-all; data-found с {count});
 *   [data-people-search-empty] — «Никого не нашли»; [data-people-group] — группа «Этап N»,
 *   скрыта, когда в ней никого не нашли; [data-person] — строка с галочкой, data-search —
 *   должность и имя строчными, «ё» как «е» (memos_people.search_key); [data-person-main]
 *   и [data-person-sub] — строки, где подсвечено совпадение; data-person-required —
 *   обязательный: его плашка без «Убрать»; [data-people-chips] (data-remove, data-required) —
 *   плашки отмеченных, их фильтр не прячет; стоят вне корня — их id в data-chips корня (#1786).
 * «Убрать» снимает галочку событием change — его же слушает счётчик static/memos.js.
 * Тексты — data-*; всё — textContent и узлы DOM, разметки строкой нет.
 */
(function () {
  "use strict";

  /* ё и е — одна буква, регистр не важен: как memos_people.search_key на сервере. */
  function norm(text) { return text.toLowerCase().replace(/ё/g, "е"); }

  function words(query) { return norm(query).split(/\s+/).filter(Boolean); }

  /* Текст строки заново, совпадения — в <mark>. Исходный текст — в data-text. */
  function highlight(node, needles) {
    if (node.dataset.text === undefined) node.dataset.text = node.textContent;
    var text = node.dataset.text;
    var low = norm(text);
    var ranges = [];
    if (low.length === text.length) {  /* иначе позиции разъедутся — без подсветки */
      needles.forEach(function (needle) {
        for (var at = low.indexOf(needle); at >= 0; at = low.indexOf(needle, at + needle.length)) {
          ranges.push([at, at + needle.length]);
        }
      });
    }
    ranges.sort(function (a, b) { return a[0] - b[0]; });
    node.textContent = "";
    var last = 0;
    ranges.forEach(function (range) {
      var start = Math.max(range[0], last);
      if (range[1] <= start) return;
      if (start > last) node.append(text.slice(last, start));
      var mark = document.createElement("mark");
      mark.textContent = text.slice(start, range[1]);
      node.append(mark);
      last = range[1];
    });
    node.append(text.slice(last));
  }

  function chip(box, row, texts) {
    var item = document.createElement("span");
    item.className = "chip";
    var label = row.querySelector("[data-person-main]").textContent;
    var required = row.hasAttribute("data-person-required");
    item.textContent = required ? label + " · " + texts.required : label;
    if (!required) {
      var remove = document.createElement("button");
      remove.type = "button";
      remove.className = "memo-chip-remove";
      remove.textContent = "×";
      remove.title = texts.remove;
      remove.setAttribute("aria-label", texts.remove + ": " + label);
      remove.addEventListener("click", function () {
        box.checked = false;
        box.dispatchEvent(new Event("change", { bubbles: true }));
      });
      item.append(remove);
    }
    return item;
  }

  function setup(root) {
    var input = root.querySelector("[data-people-search-input]");
    var note = root.querySelector("[data-people-search-note]");
    var empty = root.querySelector("[data-people-search-empty]");
    var chips = root.dataset.chips
      ? document.getElementById(root.dataset.chips) : root.querySelector("[data-people-chips]");
    var groups = Array.prototype.slice.call(root.querySelectorAll("[data-people-group]"));
    var rows = Array.prototype.slice.call(root.querySelectorAll("[data-person]"));

    var filter = function () {
      var needles = words(input.value);
      var found = 0;
      rows.forEach(function (row) {
        var hit = needles.every(function (needle) { return row.dataset.search.indexOf(needle) >= 0; });
        row.hidden = !hit;
        if (hit) found += 1;
        row.querySelectorAll("[data-person-main], [data-person-sub]").forEach(function (node) {
          highlight(node, needles);
        });
      });
      groups.forEach(function (group) { group.hidden = !group.querySelector("[data-person]:not([hidden])"); });
      if (note) {
        note.textContent = needles.length ? note.dataset.found.replace("{count}", found) : note.dataset.all;
        note.hidden = found === 0 || !note.textContent;
      }
      if (empty) empty.hidden = found > 0;
    };

    var syncChips = function () {
      if (!chips) return;
      chips.textContent = "";
      rows.forEach(function (row) {
        var box = row.querySelector("input[type=checkbox]");
        if (box && box.checked) chips.append(chip(box, row, chips.dataset));
      });
      chips.hidden = !chips.childElementCount;
    };

    if (input) {
      input.addEventListener("input", filter);
      /* Enter в поле не отправляет форму черновика. */
      input.addEventListener("keydown", function (event) { if (event.key === "Enter") event.preventDefault(); });
    }
    root.addEventListener("change", function (event) {
      if (event.target.matches("input[type=checkbox]")) syncChips();
    });
    syncChips();
  }

  document.querySelectorAll("[data-people-search]").forEach(setup);
  /* Строка, добавленная на страницу позже (static/memo_route_settings.js), настраивается сама. */
  window.NecturnPeopleSearch = { setup: setup };
})();
