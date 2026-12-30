/* Welcome-тренинг (spec 0118 §11): начало, шаг, «Можно или нельзя», дела первой недели.
 *
 * Дочитал карточку — место уходит на сервер в фоне: вернётся сотрудник на неё. «Дальше» сначала
 * записывает «шаг пройден», а потом открывает следующий: адрес отдаёт сервер. Нет связи — страница
 * остаётся на месте и говорит об этом; повтор безопасен. Разметка и слова — шаблоны welcome_*.html.
 */
(function () {
  "use strict";

  var status = document.querySelector("[data-welcome-status]");

  function say(text) {
    if (!status) return;
    status.textContent = text;
    status.hidden = !text;
  }

  /* Ответ действия или null — нет связи. Вышла сессия — страницу соберёт заново сервер; шаг или
   * курс сменился (404, 409) — сначала сказать об этом, потом открыть заново: иначе человек нажал
   * кнопку и молча оказался в начале другой страницы. Ответа тогда нет: кнопка остаётся занятой. */
  var RELOAD_PAUSE_MS = 1500;

  function reloadSoon(text) {
    say(text || "");
    window.setTimeout(function () { window.location.reload(); }, text ? RELOAD_PAUSE_MS : 0);
    return new Promise(function () {});
  }

  async function post(url, body) {
    var response;
    try {
      response = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      });
    } catch (error) {
      return null;  /* нет связи */
    }
    if (response.ok) return response.json();
    if (response.status === 401) return reloadSoon("");
    if (response.status === 404 || response.status === 409) return reloadSoon(status && status.dataset.changed);
    return null;
  }

  function onStep(step) {
    var saved = Number(step.dataset.card);
    var next = document.querySelector("[data-welcome-next]");
    var busy = false;

    if (!("done" in step.dataset) && "IntersectionObserver" in window) {
      /* Полоса у середины экрана: карточка бывает выше экрана целиком. */
      var watcher = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          var card = Number(entry.target.dataset.welcomeCard);
          if (!entry.isIntersecting || card <= saved || busy) return;
          saved = card;
          fetch(step.dataset.api + "/card", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ card: card, digest: step.dataset.digest }),
            keepalive: true
          }).catch(function () { /* место — удобство: не ушло, уйдёт со следующей карточкой */ });
        });
      }, { rootMargin: "-45% 0px -45% 0px" });
      step.querySelectorAll("[data-welcome-card]").forEach(function (card) { watcher.observe(card); });
    }

    next.addEventListener("click", async function (event) {
      if ("done" in step.dataset) return;  /* пройден раньше — обычная ссылка */
      event.preventDefault();
      if (busy) return;
      busy = true;
      next.setAttribute("aria-busy", "true");
      say("");
      var result = await post(step.dataset.api + "/finish", { digest: step.dataset.digest });
      if (result) { window.location.assign(result.href); return; }
      busy = false;
      next.removeAttribute("aria-busy");
      say(status.dataset.failed);
    });

    step.querySelectorAll("[data-welcome-choice]").forEach(function (choice) {
      var why = choice.querySelector("[data-why]");
      var verdict = choice.querySelector("[data-verdict]");
      var buttons = choice.querySelectorAll("[data-answer]");
      buttons.forEach(function (button) {
        button.addEventListener("click", function () {
          var right = button.dataset.answer === choice.dataset.welcomeChoice;
          buttons.forEach(function (one) {
            one.setAttribute("aria-pressed", one === button ? "true" : "false");
          });
          choice.dataset.answered = right ? "right" : "wrong";
          verdict.textContent = right ? verdict.dataset.right : verdict.dataset.wrong;
          why.hidden = false;
        });
      });
    });
  }

  function onStart(form) {
    var groups = Array.prototype.slice.call(form.querySelectorAll("[data-group]"));
    var submit = form.querySelector("[type=submit]");

    function picked(group) { return group.querySelector("input:checked"); }

    /* Место работы не спрашиваем у того, кто не на дорожке. */
    function asked() {
      var job = groups.filter(function (group) { return group.dataset.group === "job"; })[0];
      var other = job && picked(job) && !picked(job).value;
      return groups.filter(function (group) { return group === job || !other; });
    }

    function refresh() {
      var open = asked();
      groups.forEach(function (group) { group.hidden = open.indexOf(group) === -1; });
      var missing = open.filter(function (group) { return !picked(group); })[0];
      submit.disabled = !!missing;
      say(missing ? missing.dataset.missing : "");
    }

    form.addEventListener("change", refresh);
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      submit.disabled = true;
      var tracks = asked().map(function (group) { return picked(group).value; }).filter(Boolean);
      var result = await post(form.dataset.api, { tracks: tracks });
      if (result) { window.location.assign(result.href); return; }
      submit.disabled = false;
      say(status.dataset.failed);
    });
    refresh();
  }

  function onTasks(list) {
    list.addEventListener("click", async function (event) {
      var button = event.target.closest("[data-task-done]");
      if (!button || button.disabled) return;
      button.disabled = true;
      say("");
      var key = button.closest("[data-task]").dataset.task;
      var done = button.dataset.taskDone === "true";
      if (await post(list.dataset.welcomeTasks + "/" + key, { done: done })) {
        window.location.reload();
        return;
      }
      button.disabled = false;
      say(status.dataset.failed);
    });
  }

  var step = document.querySelector("[data-welcome-step]");
  var start = document.querySelector("[data-welcome-start]");
  var tasks = document.querySelector("[data-welcome-tasks]");
  /* Вернулись «назад» на страницу из памяти браузера: на ней всё ещё «сохраняем». */
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) window.location.reload();
  });
  if (step) onStep(step);
  if (start) onStart(start);
  if (tasks) onTasks(tasks);
})();
