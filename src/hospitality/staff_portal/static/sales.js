/* «Продажи» (spec 0098 §4, §7; #1513): запросы, карточка запроса, клиенты.
 *
 * Ванильный JS без сборки (ADR-014, канон timesheet.js): кнопка раскрывает панель, формы и
 * кнопки уходят POST по CSRF-контракту (Content-Type: application/json + Origin от fetch),
 * после успеха страница перезагружается; форма с data-go открывает адрес из ответа (новый
 * запрос или клиент). Поля формы — по name: пустое уходит null, data-number — числом.
 * Сервер — последнее слово: здесь только ловим пустое обязательное до отправки.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-endpoint]");
  if (!root) return;
  var endpoint = root.dataset.endpoint;

  var MESSAGES = {
    "ERR-AUTH-002": "Сессия истекла — войдите заново.",
    "ERR-AUTH-009": "Страница устарела — обновите её.",
    "ERR-PLATFORM-002": "Проверьте поля — не сохранили.",
    "ERR-SALES-001": "Запрос или клиент не найден — обновите страницу.",
    "ERR-SALES-002": "Пока вы смотрели, запрос изменился — обновите страницу.",
    "ERR-SALES-006": "Это действие вам недоступно: запрос ведёт другой отдел или менеджер.",
    "ERR-SALES-007": "Дата уже прошла — проверьте даты.",
    "ERR-SALES-008": "В настройках отдела этого нет — обратитесь к руководителю отдела.",
    "ERR-SALES-009": "Сначала отметьте «Проверено в PMS».",
    "ERR-SALES-011": "Клиента или контакта уже нет в списке — обновите страницу."
  };

  function setBusy(busy) {
    root.querySelectorAll("button").forEach(function (button) { button.disabled = busy; });
  }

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
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    if (response.ok) return { data: data };
    var code = data && data.error && data.error.code;
    return {
      failure: MESSAGES[code] || "Не получилось (" + (code || response.status) + "). Попробуйте ещё раз."
    };
  }

  async function act(path, payload, status, go) {
    setBusy(true);
    show(status, "");
    try {
      var result = await post(path, payload);
      if (!result.failure) {
        if (go && result.data && result.data.href) window.location.assign(result.data.href);
        else window.location.reload();
        return;
      }
      show(status, result.failure);
    } catch (error) {
      show(status, "Нет связи — попробуйте ещё раз.");
    }
    setBusy(false);
  }

  /* ---------- Панели: «Добавить запрос», «Изменить», «Отказ», «Передать другому» ---------- */
  root.querySelectorAll("[data-toggle]").forEach(function (button) {
    var panel = root.querySelector('[data-panel="' + button.dataset.toggle + '"]');
    if (!panel) return;
    button.addEventListener("click", function () {
      var open = panel.hidden;
      panel.hidden = !open;
      button.setAttribute("aria-expanded", String(open));
      var first = open && panel.querySelector("input:not([type=hidden]), select, textarea");
      if (first) first.focus();
    });
  });

  /* ---------- Отбор канала и вида уходит сразу ---------- */
  root.querySelectorAll("select[data-autosubmit]").forEach(function (select) {
    select.addEventListener("change", function () { select.form.submit(); });
  });

  /* ---------- Смена заказчика сбрасывает контакт прежнего ---------- */
  root.querySelectorAll("select[data-clears]").forEach(function (select) {
    select.addEventListener("change", function () {
      var target = select.form.querySelector('[name="' + select.dataset.clears + '"]');
      if (target) target.value = "";
    });
  });

  /* ---------- Формы с полями по name ---------- */
  function collect(form) {
    var payload = {};
    form.querySelectorAll("[name]").forEach(function (field) {
      var value = field.value.trim();
      if (value === "") payload[field.name] = null;
      else payload[field.name] = "number" in field.dataset ? Number(value) : value;
    });
    var rows = form.querySelectorAll("[data-rate]");
    if (rows.length) {
      payload.rates = [];
      rows.forEach(function (row) {
        var type = row.querySelector("[data-rate-type]").value.trim();
        var rate = row.querySelector("[data-rate-value]").value.trim().replace(/\s/g, "").replace(",", ".");
        if (type || rate) payload.rates.push({ room_type: type, rate: rate });
      });
    }
    return payload;
  }

  root.querySelectorAll("[data-sales-form]").forEach(function (form) {
    var status = form.querySelector("[data-form-status]");
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var missing = Array.prototype.some.call(form.querySelectorAll("[required]"), function (field) {
        return !field.value.trim();
      });
      if (missing) {
        show(status, "Заполните обязательные поля.");
        return;
      }
      act(form.dataset.path, collect(form), status, "go" in form.dataset);
    });
  });

  /* ---------- Кнопки одного действия: «Взять себе», шаг, статус, передача ---------- */
  var pageStatus = root.querySelector("[data-page-status]");
  root.querySelectorAll("[data-sales-act]").forEach(function (button) {
    button.addEventListener("click", function () {
      if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
      var payload = button.dataset.payload ? JSON.parse(button.dataset.payload) : {};
      act(button.dataset.path, payload, pageStatus, false);
    });
  });
})();
