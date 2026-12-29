/* «Помощник» кабинета (spec 0094 §2–§4, §6; _staff_help.html, staff_help_api.py).
 *
 * Панель — окно каркаса (window.StaffWindows, app_windows.js): кнопка «?» [data-help-open]
 * открывает его. Вопрос → POST data-endpoint {question, history, page} по CSRF-контракту
 * кабинета (JSON + Origin от fetch); ответ — реплика разговора и, если сервер собрал ссылку,
 * кнопка «Показать, где это». Разговор живёт только в этой вкладке (sessionStorage) под ключом
 * data-storage-key с user_id: другой вошедший прежний разговор не видит, «Выйти» и «Новый
 * разговор» его стирают; сервер разговор не хранит. Отказ — текст по коду из data-msg-*:
 * ERR-HELP-001 (50 вопросов сотрудника) и ERR-AI-002 (потолок отеля) — «на сегодня всё»,
 * остальное — «недоступен»; отказы в историю для модели не идут. После ответа на сенсорном
 * экране поле теряет фокус — клавиатура уходит, ответ виден с первой строки (#1779).
 * Ответ с шагами (§12) — ещё кнопка «Провести по шагам» [data-help-tour]: она шлёт документу
 * событие staff-help-tour с шагами, дальше ведёт staff_help_tour.js; его состояние — под
 * ключом data-storage-key + ":tour", и стирается оно вместе с разговором.
 *
 * Подсветка (§4) — на любой странице с панелью: адрес с #hint=<элемент> → видимый
 * [data-hint="<элемент>"]; спрятан в закрытом меню — клик по видимой кнопке
 * [data-hint-opener="<элемент>"] (у «Уведомлений» их две: профиль и «Ещё»); прокрутка к нему
 * и три вспышки рамкой. Не нашёлся — всплывашка data-msg-not-found. Меню открывает shell.js,
 * его обработчики ставятся на DOMContentLoaded — подсветка идёт после них.
 * Разметки JS не рисует: реплики — клоны <template>, только textContent (канон signal.js).
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-staff-help]");
  if (!root) return;

  var PREFIX = "staff-help:";
  var WINDOW_ID = "staff-help";
  /* Сколько реплик держит вкладка: модели уходят только последние data-history-max. */
  var KEPT = 30;
  var FLASH_MS = 2000;
  /* Просвет над ответом, показанным с начала. */
  var ANSWER_GAP_PX = 12;
  var msg = root.dataset;
  var key = msg.storageKey;
  var historyMax = Number(msg.historyMax) || 6;
  var questionMax = Number(msg.questionMax) || 500;
  var answerMax = Number(msg.answerMax) || 1000;
  var log = root.querySelector("[data-help-log]");
  var list = root.querySelector("[data-help-turns]");
  var busy = root.querySelector("[data-help-busy]");
  var form = root.querySelector("[data-help-form]");
  var field = form.querySelector("textarea");
  var send = form.querySelector("button[type=submit]");
  var rowTemplate = root.querySelector("template[data-help-turn]");
  var pending = false;

  function store() {
    try { return window.sessionStorage; } catch (error) { return null; }
  }

  /* `except` — ключ, который оставить (с шагами под ним); null — стереть все разговоры. */
  function forget(except) {
    var box = store();
    if (!box) return;
    for (var i = box.length - 1; i >= 0; i -= 1) {
      var name = box.key(i);
      if (name && name.indexOf(PREFIX) === 0 && !(except && name.indexOf(except) === 0)) box.removeItem(name);
    }
  }

  function load() {
    var box = store();
    if (!box) return [];
    try {
      var data = JSON.parse(box.getItem(key) || "[]");
      return Array.isArray(data) ? data : [];
    } catch (error) {
      return [];
    }
  }

  function save(turns) {
    var box = store();
    if (!box) return;
    try { box.setItem(key, JSON.stringify(turns.slice(-KEPT))); } catch (error) { /* полно */ }
  }

  /* Ссылку собирает сервер; чужой адрес кнопкой не станет. */
  function ownHref(link) {
    return link && typeof link.href === "string" && link.href.indexOf("/staff/") === 0 ? link.href : null;
  }

  function render(turn) {
    var node = rowTemplate.content.firstElementChild.cloneNode(true);
    node.querySelector("[data-help-q]").textContent = turn.q;
    node.querySelector("[data-help-a]").textContent = turn.a;
    if (Array.isArray(turn.tour) && turn.tour.length) {
      var tour = node.querySelector("[data-help-tour]");
      tour.hidden = false;
      tour.addEventListener("click", function () {
        document.dispatchEvent(new CustomEvent("staff-help-tour", { detail: turn.tour }));
      });
    }
    var href = ownHref(turn.link);
    if (href) {
      var link = node.querySelector("[data-help-link]");
      link.href = href;
      link.title = turn.link.label || "";
      link.hidden = false;
    }
    list.appendChild(node);
  }

  /* Клавиатура сжимает и разжимает окно: кто был у конца разговора, остаётся у конца. */
  var atEnd = true;
  function noteEnd() { atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 8; }
  function scrollDown() { log.scrollTop = log.scrollHeight; atEnd = true; }
  log.addEventListener("scroll", noteEnd);
  if (window.ResizeObserver) new ResizeObserver(function () { if (atEnd) scrollDown(); }).observe(log);

  /* Ответ — с первой строки: короткий виден вместе с вопросом, длинный — от своего начала. */
  function showAnswer() {
    var answer = list.lastElementChild.querySelector("[data-help-a]");
    log.scrollTop += answer.getBoundingClientRect().top - log.getBoundingClientRect().top - ANSWER_GAP_PX;
    noteEnd();
  }

  var turns = load();
  forget(key);
  turns.forEach(render);

  function refusal(code) {
    if (code === "ERR-HELP-001" || code === "ERR-AI-002") return msg.msgDone;
    return msg.msgUnavailable;
  }

  async function askServer(question) {
    var history = turns.filter(function (turn) { return turn.h; }).slice(-historyMax).map(function (turn) {
      return { q: turn.q.slice(0, questionMax), a: turn.a.slice(0, answerMax) };
    });
    var turn = { q: question, a: msg.msgUnavailable, link: null, tour: null, h: false };
    try {
      var response = await fetch(msg.endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: question, history: history, page: window.location.pathname }),
      });
      var data = null;
      try { data = await response.json(); } catch (error) { /* не JSON */ }
      if (response.ok && data && typeof data.reply === "string") {
        turn.a = data.reply;
        turn.link = data.link || null;
        turn.tour = Array.isArray(data.tour) ? data.tour : null;
        turn.h = true;
      } else {
        turn.a = refusal(data && data.error ? data.error.code : null);
      }
    } catch (error) { /* сеть: «недоступен» */ }
    return turn;
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    var question = field.value.trim().slice(0, questionMax);
    if (!question || pending) return;
    pending = true;
    send.disabled = true;
    busy.hidden = false;
    scrollDown();
    var turn = await askServer(question);
    turns.push(turn);
    save(turns);
    render(turn);
    field.value = "";
    pending = false;
    send.disabled = false;
    busy.hidden = true;
    showAnswer();
    if (window.matchMedia("(pointer: coarse)").matches) field.blur();
    else field.focus();
  });

  /* Enter — спросить, Shift+Enter — новая строка. */
  field.addEventListener("keydown", function (event) {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    form.requestSubmit();
  });

  root.querySelector("[data-help-new]").addEventListener("click", function () {
    turns = [];
    forget(null);
    list.textContent = "";
    field.value = "";
    field.focus();
  });

  root.addEventListener("staff-window-open", scrollDown);

  document.addEventListener("click", function (event) {
    var opener = event.target.closest("[data-help-open]");
    if (opener && window.StaffWindows) {
      window.StaffWindows.open(WINDOW_ID, opener);
      return;
    }
    var link = event.target.closest("[data-help-link]");
    if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey) return;
    var url = new URL(link.href, window.location.href);
    if (window.StaffWindows) window.StaffWindows.close(true);
    /* Та же страница — перехода не будет: подсветка по hashchange. */
    if (url.pathname === window.location.pathname) {
      event.preventDefault();
      window.location.hash = url.hash;
    }
  });

  document.querySelectorAll('form[action="/staff/logout"]').forEach(function (logout) {
    logout.addEventListener("submit", function () { forget(null); });
  });

  function visible(element) {
    return !element.closest("[hidden]") && element.getClientRects().length > 0;
  }

  function firstVisible(selector) {
    return Array.prototype.find.call(document.querySelectorAll(selector), visible) || null;
  }

  function highlight() {
    var match = /^#hint=([a-z0-9-]+)$/.exec(window.location.hash);
    if (!match) return;
    var name = match[1];
    /* Обновление страницы вспышку не повторяет. */
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
    var selector = '[data-hint="' + name + '"]';
    var target = firstVisible(selector);
    if (!target) {
      var menu = firstVisible('[data-hint-opener="' + name + '"]');
      if (menu) {
        menu.click();
        target = firstVisible(selector);
      }
    }
    if (!target) {
      if (window.StaffWindows) window.StaffWindows.toast(msg.msgNotFound, null);
      return;
    }
    var still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    target.scrollIntoView({ block: "center", behavior: still ? "auto" : "smooth" });
    target.classList.remove("hint-flash");
    void target.offsetWidth;
    target.classList.add("hint-flash");
    setTimeout(function () { target.classList.remove("hint-flash"); }, FLASH_MS);
  }

  window.addEventListener("hashchange", highlight);
  if (document.readyState === "complete") highlight();
  else document.addEventListener("DOMContentLoaded", highlight);
})();
