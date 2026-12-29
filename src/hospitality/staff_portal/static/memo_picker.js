/* Выбор людей в черновике записки (#1786; templates/_memo_picker.html — контракт селекторов).
 *
 * В форме — кнопка «Добавить на ознакомление» или «Кто подписывает», а после выбора — «11
 * человек · Изменить» с плашками; сам список — в окне каркаса (app_windows.js). Счёт — без
 * повторов: человек из двух отмеченных служб — один, а подписанты из ознакомления выпадают
 * (spec 0077 §13.1). Поиск ищет разом по службам и сотрудникам, поэтому переключатель на
 * это время прячется, а группы видны обе.
 *
 * Открытое окно — шаг в истории: «Назад» телефона закрывает его, а не уходит с черновика
 * (канон — file_viewer.js). Грузится после memo_people_search.js и до memos.js: тот берёт
 * число людей из window.NecturnMemoPicker.count(id окна).
 */
(function () {
  "use strict";

  var windows = Array.prototype.slice.call(document.querySelectorAll("[data-memo-picker]"));
  if (!windows.length || !window.StaffWindows) return;
  var plural = new Intl.PluralRules("ru");

  function picked(win) {
    var people = {};
    win.querySelectorAll("input[type=checkbox]:checked").forEach(function (box) {
      var ids = box.dataset.members === undefined ? [box.value] : box.dataset.members.split(" ");
      ids.forEach(function (id) { if (id) people[id] = true; });
    });
    return people;
  }

  function count(id) {
    var win = document.getElementById(id);
    if (!win) return 0;
    var people = picked(win);
    var except = document.getElementById(win.dataset.except);
    if (except) Object.keys(picked(except)).forEach(function (one) { delete people[one]; });
    return Object.keys(people).length;
  }

  function sync(win) {
    var opener = document.querySelector('[data-pick-open][aria-controls="' + win.id + '"]');
    var text = opener.querySelector("[data-pick-text]");
    var more = opener.querySelector("[data-pick-more]");
    var done = win.querySelector("[data-pick-done]");
    var any = Boolean(win.querySelector("input[type=checkbox]:checked"));
    var total = count(win.id);
    var form = plural.select(total);
    var people = (win.dataset[form] || win.dataset.many).replace("{count}", total);
    opener.closest("[data-memo-pick]").querySelector("[data-pick-label]").hidden = !any;
    text.textContent = any ? people : text.dataset.empty;
    more.textContent = any ? more.dataset.picked : more.dataset.empty;
    done.textContent = any ? done.dataset.picked.replace("{people}", people) : done.dataset.empty;
  }

  function isStep(state) { return Boolean(state && state.memoPicker); }

  function setup(win) {
    var opener = document.querySelector('[data-pick-open][aria-controls="' + win.id + '"]');
    var input = win.querySelector("[data-people-search-input]");
    var body = win.querySelector(".app-window-body");
    var bar = win.querySelector("[data-pick-tabs]");
    var tabs = Array.prototype.slice.call(win.querySelectorAll("[data-pick-tab]"));
    var current = tabs.length ? tabs[0].dataset.pickTab : "";

    var layout = function () {
      if (!bar) return;
      var searching = Boolean(input.value.trim());
      bar.hidden = searching;
      win.classList.toggle("is-searching", searching);
      tabs.forEach(function (tab) {
        tab.setAttribute("aria-pressed", String(tab.dataset.pickTab === current));
      });
      win.querySelectorAll("[data-pick-panel]").forEach(function (panel) {
        panel.hidden = !searching && panel.dataset.pickPanel !== current;
      });
    };
    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () {
        current = tab.dataset.pickTab;
        layout();
        body.scrollTop = 0;
      });
    });
    input.addEventListener("input", function () {
      layout();
      body.scrollTop = 0;
    });
    layout();

    opener.addEventListener("click", function () { window.StaffWindows.open(win.id, opener); });
    win.addEventListener("staff-window-open", function () {
      if (input.value) {
        input.value = "";
        input.dispatchEvent(new Event("input"));
      }
      history.pushState({ memoPicker: true }, "");
    });
    win.addEventListener("staff-window-close", function () {
      if (isStep(history.state)) history.back();
    });
    window.addEventListener("popstate", function () {
      if (window.StaffWindows.isOpen(win.id) && !isStep(history.state)) window.StaffWindows.close();
    });
    // Подписант выпадает из ознакомления — пересчитать оба окна.
    win.addEventListener("change", function () { windows.forEach(sync); });
    sync(win);
  }

  /* Страницу перезагрузили при открытом окне — шаг истории без окна. */
  if (isStep(history.state)) history.replaceState(null, "");
  windows.forEach(setup);

  window.NecturnMemoPicker = { count: count };
})();
