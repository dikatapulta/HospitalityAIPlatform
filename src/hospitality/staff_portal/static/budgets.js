/* «Бюджеты» (spec 0093 §8): «Задать лимит», «Перенести между подразделениями», справочники
 * подразделений и статей, распорядители, «Закупка завершена»; оплаты из учёта (§7) —
 * «Загрузить оплаты», решения «Сверки», «Названия из учёта».
 *
 * Ванильный JS без сборки (ADR-014, канон timesheet.js): кнопка раскрывает панель, формы
 * уходят POST по CSRF-контракту (Content-Type: application/json + Origin от fetch), после
 * успеха страница перезагружается. Разметку JS не рисует. Поля формы — по name: пустое
 * уходит null, флажок — true/false, флажки data-many с одним name — список отмеченных,
 * поле data-money — сумма без пробелов и с точкой. Файл оплат уходит multipart, итог словами
 * присылает сервер: он переживает перезагрузку в sessionStorage. Сервер — последнее слово:
 * здесь только пустое ловится до отправки.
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
  /* Отказ с объяснением для человека — словами сервера: файл оплат и его размер. */
  var SERVER_WORDS = ["ERR-BUDGET-005", "ERR-FILES-001"];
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
    if (SERVER_WORDS.indexOf(code) !== -1 && message) return message;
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
    return response.ok ? null : refusal(response);
  }

  async function refusal(response) {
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

  /* ---------- Действие без формы: «Закупка завершена», решения «Сверки» ---------- */
  root.querySelectorAll("[data-budget-post]").forEach(function (button) {
    var scope = button.closest("[data-post-scope]") || button.closest(".page-section");
    var status = scope.querySelector("[data-post-status]");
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

  /* ---------- «Загрузить оплаты» ---------- */
  var NOTE = "budgets-expenses";
  var note = root.querySelector("[data-import-note]");

  function takeNote() {
    try {
      var saved = window.sessionStorage.getItem(NOTE);
      window.sessionStorage.removeItem(NOTE);
      return saved && JSON.parse(saved);
    } catch (error) {
      return null; /* хранилище закрыто — страница обновится без итога */
    }
  }

  var loaded = note && takeNote();
  if (loaded) {
    note.querySelector("[data-import-text]").textContent = loaded.message;
    note.querySelector("[data-import-review]").hidden = !loaded.to_review;
    note.hidden = false;
  }

  root.querySelectorAll("[data-budget-upload]").forEach(function (form) {
    var status = form.querySelector("[data-form-status]");
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      if (!form.querySelector("input[type=file]").files.length) {
        show(status, "Выберите файл.");
        return;
      }
      setBusy(true);
      show(status, "");
      try {
        var response = await fetch(endpoint + form.dataset.path, { method: "POST", body: new FormData(form) });
        if (!response.ok) {
          show(status, await refusal(response));
        } else {
          var data = await response.json();
          if (data.changed) {
            try { window.sessionStorage.setItem(NOTE, JSON.stringify(data)); } catch (error) { /* без итога */ }
            window.location.reload();
            return;
          }
          show(status, data.message);
        }
      } catch (error) {
        show(status, "Нет связи — попробуйте ещё раз.");
      }
      setBusy(false);
    });
  });

  /* ---------- «Запомнить: «…» в учёте — это …» ----------
   * Отметка появляется, когда есть что запомнить: выбрано подразделение (или статья),
   * у которого в учёте своё название. Сервер запоминает обе пары, поэтому обе и названы. */
  root.querySelectorAll("[data-remember]").forEach(function (label) {
    var form = label.closest("form");
    var box = label.querySelector("input");

    function pair(source, select, word) {
      var chosen = select.value && select.options[select.selectedIndex].text;
      return source && chosen ? "«" + source + "» в учёте — это " + word + "«" + chosen + "»" : null;
    }

    function sync() {
      var pairs = [
        pair(label.dataset.sourceDepartment, form.elements.department_id, ""),
        pair(label.dataset.sourceArticle, form.elements.article_id, "статья ")
      ].filter(Boolean);
      label.hidden = !pairs.length;
      if (!pairs.length) box.checked = false;
      label.querySelector("[data-remember-text]").textContent = "Запомнить: " + pairs.join("; ");
    }

    form.elements.department_id.addEventListener("change", sync);
    form.elements.article_id.addEventListener("change", sync);
    sync();
  });
})();
