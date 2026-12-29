/* «Провести по шагам» «Помощника» (spec 0094 §12, #1780; _staff_help.html, staff_help.js).
 *
 * Шаги приходят в ответе сервера (каталог ai/staff_help/tours.py): ссылка страницы, элемент
 * [data-hint], подпись, click и optional. Кнопка «Провести по шагам» у реплики шлёт событие
 * staff-help-tour; здесь панель закрывается, а ход хранится во вкладке (sessionStorage под
 * data-storage-key + ":tour") и переживает переход на страницу следующего шага. Шаг — рамка
 * .tour-target у элемента и плашка [data-help-tour-bar]: «Шаг N из M» и подпись.
 *
 * Помощник сам ничего не нажимает (P-9): шаг click идёт дальше, когда человек нажал элемент
 * или закрыл окно каркаса, в котором элемент стоит; остальные — по «Далее»; «Закрыть» —
 * в любой момент, у последнего шага — «Готово». Элемента нет — шаг optional пропускается,
 * иначе всплывашка data-msg-not-found и конец. Элемент под открытым окном — шаг ждёт, пока
 * окно закроют. Страница не та, что у шага (человек ушёл), или снова открыта панель
 * помощника — конец. Разметки JS не рисует: плашка — в шаблоне, тексты — textContent.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-staff-help]");
  var bar = document.querySelector("[data-help-tour-bar]");
  if (!root || !bar) return;

  var KEY = root.dataset.storageKey + ":tour";
  var HINT = /^[a-z0-9-]+$/;
  /* Окно каркаса открывается не мгновенно: элемент шага ищется до секунды. */
  var LOOK_TRIES = 10;
  var LOOK_MS = 100;
  /* Просвет между плашкой и элементом. */
  var GAP_PX = 16;
  var countLine = bar.querySelector("[data-tour-count]");
  var textLine = bar.querySelector("[data-tour-text]");
  var nextButton = bar.querySelector("[data-tour-next]");
  var doneButton = bar.querySelector("[data-tour-done]");
  /* { steps, i } — шаги и номер текущего. */
  var tour = null;
  var target = null;
  /* Окно каркаса, в котором стоит элемент шага click: его закрытие — шаг сделан. */
  var holder = null;
  /* Номер показа: отложенный поиск прежнего шага молчит. */
  var token = 0;

  function store() {
    try { return window.sessionStorage; } catch (error) { return null; }
  }

  function save() {
    var box = store();
    if (!box) return;
    try { box.setItem(KEY, JSON.stringify(tour)); } catch (error) { /* полно */ }
  }

  /* Шаги — только кабинета: путь /staff/, элемент по образцу, подпись строкой. */
  function clean(steps) {
    if (!Array.isArray(steps) || !steps.length) return null;
    var out = [];
    for (var i = 0; i < steps.length; i += 1) {
      var step = steps[i] || {};
      if (typeof step.href !== "string" || step.href.indexOf("/staff/") !== 0) return null;
      if (typeof step.hint !== "string" || !HINT.test(step.hint) || typeof step.text !== "string") return null;
      out.push({ href: step.href, hint: step.hint, text: step.text, click: step.click === true, optional: step.optional === true });
    }
    return out;
  }

  function load() {
    var box = store();
    if (!box) return null;
    try {
      var data = JSON.parse(box.getItem(KEY) || "null");
      var steps = data ? clean(data.steps) : null;
      var i = data ? data.i : -1;
      return steps && Number.isInteger(i) && i >= 0 && i < steps.length ? { steps: steps, i: i } : null;
    } catch (error) {
      return null;
    }
  }

  function trimmed(path) { return path.replace(/\/+$/, "") || "/"; }

  function here(step) {
    return trimmed(new URL(step.href, window.location.href).pathname) === trimmed(window.location.pathname);
  }

  function visible(element) {
    return !element.closest("[hidden]") && element.getClientRects().length > 0;
  }

  function onScreen(hint) {
    return Array.prototype.filter.call(document.querySelectorAll('[data-hint="' + hint + '"]'), visible);
  }

  function release() {
    if (target) target.classList.remove("tour-target");
    if (holder) holder.removeEventListener("staff-window-close", advance);
    target = null;
    holder = null;
  }

  function stop() {
    token += 1;
    release();
    tour = null;
    var box = store();
    if (box) box.removeItem(KEY);
    bar.hidden = true;
  }

  /* Плашка внизу, а если закрыла бы элемент — вверху. Низ видимой части — с клавиатурой
   * телефона (visualViewport), но не ниже окна. */
  function place() {
    if (!target || bar.hidden) return;
    var box = target.getBoundingClientRect();
    var view = window.visualViewport;
    var bottom = view ? Math.min(window.innerHeight, view.offsetTop + view.height) : window.innerHeight;
    var room = bar.offsetHeight + GAP_PX;
    bar.classList.toggle("tour-bar-top", box.bottom > bottom - room && box.top > room);
  }

  function render(step) {
    var last = tour.i === tour.steps.length - 1;
    countLine.textContent = bar.dataset.count
      .replace("{n}", String(tour.i + 1))
      .replace("{total}", String(tour.steps.length));
    textLine.textContent = step.text;
    nextButton.hidden = step.click || last;
    doneButton.hidden = !last;
    bar.hidden = false;
  }

  function mark(element, step) {
    target = element;
    target.classList.add("tour-target");
    holder = step.click ? target.closest("[data-window]") : null;
    if (holder) holder.addEventListener("staff-window-close", advance);
    render(step);
    var still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    target.scrollIntoView({ block: "center", behavior: still ? "auto" : "smooth" });
    place();
  }

  function show() {
    if (!tour) return;
    release();
    var mine = (token += 1);
    var step = tour.steps[tour.i];
    var tries = 0;
    (function look() {
      if (mine !== token) return;
      var found = onScreen(step.hint);
      var open = document.querySelector("[data-window]:not([hidden])");
      var reachable = found.filter(function (element) { return !open || open.contains(element); });
      if (reachable.length) {
        mark(reachable[0], step);
        return;
      }
      if (found.length) {
        /* Элемент под открытым окном: подпись видна, рамка — когда окно закроют. */
        render(step);
        open.addEventListener("staff-window-close", function () { if (mine === token) show(); }, { once: true });
        return;
      }
      bar.hidden = true;
      tries += 1;
      if (tries < LOOK_TRIES) {
        setTimeout(look, LOOK_MS);
      } else if (step.optional) {
        go(tour.i + 1);
      } else {
        if (window.StaffWindows) window.StaffWindows.toast(root.dataset.msgNotFound, null);
        stop();
      }
    })();
  }

  /* Шаг i: на этой странице — показать, на другой — перейти туда. */
  function go(i) {
    if (!tour) return;
    if (i >= tour.steps.length) {
      stop();
      return;
    }
    tour.i = i;
    save();
    var step = tour.steps[i];
    if (here(step)) {
      show();
      return;
    }
    token += 1;
    release();
    bar.hidden = true;
    window.location.assign(step.href);
  }

  /* Человек сделал шаг click. Переход на страницу следующего шага делает сам его клик. */
  function advance() {
    if (!tour) return;
    release();
    if (tour.i + 1 >= tour.steps.length) {
      stop();
      return;
    }
    tour.i += 1;
    save();
    token += 1;
    bar.hidden = true;
    /* Окно, которое открыл этот клик, успевает открыться до поиска. */
    if (here(tour.steps[tour.i])) setTimeout(show, 0);
  }

  document.addEventListener("click", function (event) {
    if (!tour || !target || !tour.steps[tour.i].click || !target.contains(event.target)) return;
    advance();
  }, true);

  nextButton.addEventListener("click", function () { if (tour) go(tour.i + 1); });
  doneButton.addEventListener("click", stop);
  bar.querySelector("[data-tour-close]").addEventListener("click", stop);

  document.addEventListener("staff-help-tour", function (event) {
    var steps = clean(event.detail);
    if (!steps) return;
    if (window.StaffWindows) window.StaffWindows.close(true);
    tour = { steps: steps, i: 0 };
    go(0);
  });

  /* Человек снова спрашивает помощника — ведение закончено. */
  root.addEventListener("staff-window-open", stop);

  var placing = false;
  function placeSoon() {
    if (placing) return;
    placing = true;
    window.requestAnimationFrame(function () { placing = false; place(); });
  }
  document.addEventListener("scroll", placeSoon, { capture: true, passive: true });
  window.addEventListener("resize", placeSoon);
  if (window.visualViewport) window.visualViewport.addEventListener("resize", placeSoon);

  function resume() {
    tour = load();
    if (!tour) return;
    if (here(tour.steps[tour.i])) show();
    else stop();
  }

  if (document.readyState === "complete") resume();
  else document.addEventListener("DOMContentLoaded", resume);
})();
