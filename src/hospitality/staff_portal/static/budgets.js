/* «Бюджеты» (spec 0093 §8): «Задать лимит», «Перенести между подразделениями», справочники
 * подразделений и статей, распорядители, «Закупка завершена».
 *
 * Ванильный JS без сборки (ADR-014, канон timesheet.js): кнопка раскрывает панель, формы
 * уходят POST по CSRF-контракту (Content-Type: application/json + Origin от fetch), после
 * успеха страница перезагружается. Разметку JS не рисует. Поля формы — по name: пустое
 * уходит null, флажок — true/false, флажки data-many с одним name — список отмеченных,
 * поле data-money — сумма без пробелов и с точкой. Сервер — последнее слово: здесь только
 * пустое ловится до отправки.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-endpoint]");
  if (!root) return;
  var endpoint = root.dataset.endpoint;

  var MESSAGES = {
    "ERR-AUTH-002": "Сессия истекла — войдите заново.",
    "ERR-AUTH-009": "Страница устарела — обновите её.",
    "ERR-BUDGET-001": "Запись не найдена — обновите страницу.",
    "ERR-BUDGET-002": "Подразделение выключено или запись уже изменилась — обновите страницу."
  };
  var VALIDATION = "ERR-PLATFORM-002";
  var CYRILLIC = /[а-яё]/i;

  function setBusy(busy) {
    root.querySelectorAll("button").forEach(function (button) { button.disabled = busy; });
  }

  function show(status, text) {
    if (!status) return;
    status.textContent = text;
    status.hidden = !text;
  }

  function failureText(code, message, status) {
    if (MESSAGES[code]) return MESSAGES[code];
    /* Отказ сервиса («Такое название уже есть.») — его словами; разбор тела запроса — общей. */
    if (code === VALIDATION) {
      return message && CYRILLIC.test(message) ? message : "Проверьте поля — не сохранили.";
    }
    return "Не получилось (" + (code || status) + "). Попробуйте ещё раз.";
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
    var error = data && data.error;
    return failureText(error && error.code, error && error.message, response.status);
  }

  async function act(path, payload, status) {
    setBusy(true);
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
    setBusy(false);
  }

  /* ---------- «Закупка завершена»: действие без формы, с вопросом ---------- */
  root.querySelectorAll("[data-budget-post]").forEach(function (button) {
    var status = button.closest(".page-section").querySelector("[data-post-status]");
    button.addEventListener("click", function () {
      if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
      act(button.dataset.path, {}, status);
    });
  });

  /* ---------- Панели: «Задать лимит», «Перенести», «Изменить», «Распорядители» ---------- */
  root.querySelectorAll("[data-toggle]").forEach(function (button) {
    var panel = root.querySelector('[data-panel="' + button.dataset.toggle + '"]');
    if (!panel) return;
    button.addEventListener("click", function () {
      var open = panel.hidden;
      panel.hidden = !open;
      button.setAttribute("aria-expanded", String(open));
      var first = open && panel.querySelector("input:not([type=hidden]), select");
      if (first) first.focus();
    });
  });

  /* ---------- Формы с полями по name ---------- */
  function money(text) {
    return text.replace(/[\s\u00a0\u202f]/g, "").replace(",", ".").replace("\u2212", "-");
  }

  function collect(form) {
    var payload = {};
    form.querySelectorAll("[name]").forEach(function (field) {
      if (field.dataset.many !== undefined) {
        if (!payload[field.name]) payload[field.name] = [];
        if (field.checked) payload[field.name].push(field.value);
        return;
      }
      if (field.type === "checkbox") {
        payload[field.name] = field.checked;
        return;
      }
      var value = field.value.trim();
      if (field.dataset.money !== undefined) value = money(value);
      payload[field.name] = value === "" ? null : value;
    });
    return payload;
  }

  root.querySelectorAll("[data-budget-form]").forEach(function (form) {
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
      act(form.dataset.path, collect(form), status);
    });
  });
})();
