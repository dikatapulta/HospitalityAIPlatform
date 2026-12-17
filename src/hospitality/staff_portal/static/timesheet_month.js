/* Вкладки месяца «Табеля» (spec 0096 §6, #1477): карточка дня, «Исправить день», «Закрыть месяц»,
 * «Открыть месяц заново».
 *
 * Ванильный JS без сборки (ADR-014). Разметку рисует сервер: карточка дня — HTML-фрагмент
 * GET {data-day-href}/{работник}/{ГГГГ-ММ-ДД}, его JS кладёт в панель справа (#ts-day-panel,
 * window.StaffWindows из app_windows.js). Действия — POST JSON по CSRF-контракту
 * (Content-Type: application/json + Origin от fetch), после успеха страница перезагружается:
 * клетка, итоги и плашки считает сервер. Закрытие — окно подтверждения действия под именем
 * (window.NecturnMemoConfirm.run из memo_confirm.js, адрес — data-api окна = …/months):
 * begin и complete с намерением {kind: "close"}. Контракт селекторов — шапки
 * _timesheet_month_head.html и _timesheet_day.html. Сервер — последнее слово: здесь только
 * пустые поля ловятся до отправки.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-endpoint]");
  var panel = document.getElementById("ts-day-panel");
  if (!root || !panel) return;
  var endpoint = root.dataset.endpoint;
  var panelBody = panel.querySelector("[data-panel-body]");
  var panelTitle = panel.querySelector("[data-panel-title]");
  var panelSub = panel.querySelector("[data-panel-sub]");
  var panelStatus = panel.querySelector("[data-panel-status]");

  var MESSAGES = {
    "ERR-AUTH-002": "Сессия истекла — войдите заново.",
    "ERR-AUTH-003": "Исправлять табель может только ведущий табель.",
    "ERR-AUTH-009": "Страница устарела — обновите её.",
    "ERR-PLATFORM-002": "Проверьте поля — не сохранили.",
    "ERR-TIMESHEET-001": "Запись не найдена — обновите страницу.",
    "ERR-TIMESHEET-002": "Месяц закрыт — день не исправляется.",
    "ERR-TIMESHEET-004": "Сначала разберите дни на вкладке «Требует внимания»."
  };
  var PROBLEMS = {
    reason: "Выберите причину из списка.",
    comment: "Напишите комментарий — причина «Другое».",
    code: "Такого кода нет в настройке отеля.",
    future: "Этот день ещё не наступил.",
    no_shift: "В этот день по графику нет смены — «Считать по графику» не подходит.",
    not_ended: "Месяц ещё идёт — закрыть его можно после последнего дня.",
    not_closed: "Месяц уже открыт — обновите страницу."
  };

  function show(status, text) {
    if (!status) return;
    status.textContent = text;
    status.hidden = !text;
  }

  async function post(path, payload) {
    var response = await fetch(endpoint + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (response.ok) return null;
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    var envelope = (data && data.error) || {};
    var problem = envelope.code === "ERR-TIMESHEET-003" && envelope.details && envelope.details[0];
    if (problem && PROBLEMS[problem.problem]) return PROBLEMS[problem.problem];
    return MESSAGES[envelope.code] || "Не получилось (" + (envelope.code || response.status) + "). Попробуйте ещё раз.";
  }

  async function act(path, payload, status, buttons) {
    buttons.forEach(function (button) { button.disabled = true; });
    show(status, "");
    try {
      var failure = await post(path, payload);
      if (!failure) {
        window.location.reload();
        return;
      }
      show(status, failure);
    } catch (error) {
      show(status, "Нет связи — попробуйте ещё раз.");
    }
    buttons.forEach(function (button) { button.disabled = false; });
  }

  /* ---------- Карточка дня ---------- */
  async function openDay(employee, day, opener) {
    show(panelStatus, "");
    panelBody.replaceChildren();
    panelTitle.textContent = "";
    panelSub.textContent = "";
    window.StaffWindows.open("ts-day-panel", opener);
    try {
      var response = await fetch(panel.dataset.dayHref + "/" + employee + "/" + day);
      if (!response.ok) {
        show(panelStatus, response.status === 404 ? MESSAGES["ERR-TIMESHEET-001"] : "Не получилось открыть день — попробуйте ещё раз.");
        return;
      }
      panelBody.innerHTML = await response.text();
    } catch (error) {
      show(panelStatus, "Нет связи — попробуйте ещё раз.");
      return;
    }
    var card = panelBody.querySelector("[data-card-title]");
    if (!card) return;
    panelTitle.textContent = card.dataset.cardTitle;
    panelSub.textContent = card.dataset.cardSub;
    bindCorrection(card);
  }

  root.addEventListener("click", function (event) {
    var opener = event.target.closest("[data-open-day]");
    if (!opener) return;
    var row = opener.closest("[data-employee]");
    if (row) openDay(row.dataset.employee, opener.dataset.openDay, opener);
  });

  /* ---------- «Исправить день» ---------- */
  function bindCorrection(card) {
    var toggle = card.querySelector("[data-correct-toggle]");
    var form = card.querySelector("[data-correct-form]");
    if (!toggle || !form) return;
    var fields = form.elements;
    var status = form.querySelector("[data-form-status]");

    toggle.addEventListener("click", function () {
      form.hidden = !form.hidden;
      toggle.setAttribute("aria-expanded", String(!form.hidden));
      if (!form.hidden) fields.namedItem("kind").focus();
    });

    function syncKind() {
      var kind = fields.namedItem("kind").value;
      form.querySelectorAll("[data-kind-only]").forEach(function (block) {
        var on = block.dataset.kindOnly === kind;
        block.hidden = !on;
        block.querySelectorAll("input, select").forEach(function (input) { input.disabled = !on; });
      });
    }
    fields.namedItem("kind").addEventListener("change", syncKind);
    syncKind();

    function value(name) {
      return fields.namedItem(name).value.trim();
    }

    /* Полезная нагрузка вида; строка — что не заполнено. */
    function payload() {
      var kind = value("kind");
      var data = {
        employee_id: form.dataset.employee,
        kind: kind,
        work_date: form.dataset.day,
        reason: value("reason"),
        comment: value("comment") || null
      };
      if (kind === "time") {
        data.came = value("came");
        data.left = value("left");
        if (!data.came || !data.left) return "Укажите, когда пришёл и когда ушёл.";
      } else if (kind === "absence") {
        data.work_date = value("work_date");
        data.date_to = value("date_to");
        data.code = value("code");
        if (!data.work_date || !data.date_to) return "Укажите даты «С» и «По».";
      } else if (kind === "overtime") {
        data.minutes = Number(value("minutes"));
        if (!data.minutes) return "Укажите, сколько минут признать.";
      } else if (kind === "shift") {
        var pause = value("break_minutes");
        data.shift = { start: value("start"), end: value("end"), break_minutes: pause === "" ? null : Number(pause) };
        if (!data.shift.start || !data.shift.end) return "Укажите начало и конец смены.";
      }
      if (!data.reason) return PROBLEMS.reason;
      if (data.reason === form.dataset.other && !data.comment) return PROBLEMS.comment;
      return data;
    }

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var data = payload();
      if (typeof data === "string") {
        show(status, data);
        return;
      }
      act("/corrections", data, status, [form.querySelector("button[type=submit]")]);
    });
  }

  /* ---------- Месяц: закрыть и открыть заново ---------- */
  var state = root.querySelector("[data-month-state]");
  if (!state) return;
  var month = state.dataset.month;
  var monthStatus = state.querySelector("[data-month-status]");

  var closeButton = state.querySelector("[data-close-month]");
  if (closeButton) {
    closeButton.addEventListener("click", async function () {
      if (!window.confirm(closeButton.dataset.confirmText)) return;
      if (!window.NecturnMemoConfirm) {
        show(monthStatus, "Страница устарела — обновите её.");
        return;
      }
      var closed = await window.NecturnMemoConfirm.run(month, { kind: "close" });
      if (closed) window.location.reload();
    });
  }

  var reopenToggle = state.querySelector("[data-reopen-toggle]");
  var reopenForm = state.querySelector("[data-reopen-form]");
  if (reopenToggle && reopenForm) {
    reopenToggle.addEventListener("click", function () {
      reopenForm.hidden = !reopenForm.hidden;
      reopenToggle.setAttribute("aria-expanded", String(!reopenForm.hidden));
      if (!reopenForm.hidden) reopenForm.elements.namedItem("reason").focus();
    });
    reopenForm.addEventListener("submit", function (event) {
      event.preventDefault();
      var status = reopenForm.querySelector("[data-form-status]");
      var reason = reopenForm.elements.namedItem("reason").value.trim();
      if (!reason) {
        show(status, "Напишите причину.");
        return;
      }
      act("/months/" + month + "/reopen", { reason: reason }, status, [reopenForm.querySelector("button[type=submit]")]);
    });
  }
})();
