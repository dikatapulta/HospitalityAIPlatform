/* «Жалобы» (spec 0119 §7, #1938; templates/complaint_new.html, complaint.html, complaints_api.py).
 *
 * Ванильный JS без сборки (ADR-014, канон queue.js): один POST по CSRF-контракту
 * (Content-Type: application/json + Origin от fetch), тексты отказов — по коду каталога.
 * Слова гостя, меры и итог набраны руками и живут только в полях: действие, после которого
 * страница перечитывается, не уходит, пока в соседней форме есть несохранённое.
 */
(function () {
  "use strict";

  var MESSAGES = {
    "ERR-COMPLAINT-001": "Жалобы у отеля выключены — новую записать нельзя.",
    "ERR-COMPLAINT-002": "Дело не найдено или вам закрыто.",
    "ERR-COMPLAINT-003": "Дело уже изменил кто-то другой — обновите страницу.",
    "ERR-REQUESTS-001": "Такой службы у отеля нет — обновите страницу.",
    "ERR-REQUESTS-011": "Слишком много записей подряд — подождите несколько минут и отправьте снова.",
    "ERR-PLATFORM-002": "Проверьте поля — запись не приняли.",
    "ERR-AUTH-002": "Сессия истекла — войдите заново.",
    "ERR-AUTH-003": "Нет доступа к этому действию."
  };
  var CARD_FAILED = "ERR-COMPLAINT-006";
  /* Дело есть, людей ещё не позвали (ERR-COMPLAINT-006): «передали» говорить рано. */
  var CARD_FAILED_NEW = "Жалоба записана, но людей позвать не получилось. Нажмите «Записать жалобу» ещё раз — второй жалобы не будет. Не поможет — позовите дежурного менеджера сами.";
  var CARD_FAILED_CASE = "Дело записано, но людей позвать не получилось. Обновите страницу и нажмите «Взять дело».";
  var OFFLINE = "Нет связи — попробуйте ещё раз.";
  var UNSAVED = "Есть несохранённые изменения. Сначала сохраните их.";
  var UNCHANGED = "Вы ничего не поменяли.";
  var REQUIRED = "Заполните поле «{name}».";

  function show(element, text) {
    if (!element) return;
    element.textContent = text;
    element.hidden = !text;
    if (text) element.scrollIntoView({ block: "nearest" });
  }

  /* { data } — успех, { code, text } — отказ; code null — сеть. */
  async function post(url, body) {
    var data = null;
    var response;
    try {
      response = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      });
      try { data = await response.json(); } catch (error) { /* не конверт */ }
    } catch (error) {
      return { code: null, text: OFFLINE };
    }
    if (response.ok) return { data: data };
    var code = (data && data.error && data.error.code) || String(response.status);
    return { code: code, text: MESSAGES[code] || "Не получилось (" + code + "). Попробуйте ещё раз." };
  }

  /* ---------- «Записать жалобу» ---------- */
  function bindNew(form) {
    var fields = form.elements;
    var holder = form.querySelector("[data-fields]");
    var status = form.querySelector("[data-form-status]");
    var submit = form.querySelector("button[type=submit]");
    var textError = form.querySelector("[data-field-error]");
    /* Ключ отправки (P-8) — у содержимого: повтор после обрыва связи — то же дело, а
       исправленный текст — новое, иначе правка пропала бы молча. */
    var sent = { body: "", key: "" };

    function payload() {
      return {
        text: fields.text.value.trim(),
        room_number: fields.room_number.value.trim() || null,
        place_key: (fields.place_key && fields.place_key.value) || null,
        cause: fields.cause.value,
        category_id: fields.category_id.value || null,
        is_serious: fields.is_serious.checked,
        wants_person: fields.wants_person.checked
      };
    }

    fields.text.addEventListener("input", function () {
      if (!fields.text.value.trim()) return;
      textError.hidden = true;
      fields.text.removeAttribute("aria-invalid");
    });

    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      if (submit.disabled) return;
      show(status, "");
      var body = payload();
      if (!body.text) {
        textError.hidden = false;
        fields.text.setAttribute("aria-invalid", "true");
        fields.text.focus();
        return;
      }
      var content = JSON.stringify(body);
      if (content !== sent.body) sent = { body: content, key: window.crypto.randomUUID() };
      body.client_key = sent.key;
      submit.disabled = true;
      var result = await post(form.dataset.endpoint, body);
      if (!result.data) {
        submit.disabled = false;
        /* Дело уже записано: текст в нём не сменить, кнопка только дозовётся людей. */
        if (result.code === CARD_FAILED) holder.disabled = true;
        show(status, result.code === CARD_FAILED ? CARD_FAILED_NEW : result.text);
        return;
      }
      if (result.data.href) {
        window.location.href = result.data.href;
        return;
      }
      var recorded = document.querySelector("[data-recorded]");
      var title = recorded.querySelector("[data-recorded-text]");
      title.textContent = "Жалоба №" + result.data.number + " записана и передана";
      form.hidden = true;
      recorded.hidden = false;
      title.focus();
    });
  }

  /* ---------- дело ---------- */
  function named(form) {
    return Array.from(form.elements).filter(function (field) { return field.name; });
  }

  function isDirty(form) {
    return named(form).some(function (field) { return field.value !== field.dataset.initial; });
  }

  function remember(form) {
    named(form).forEach(function (field) { field.dataset.initial = field.value; });
  }

  function bindCase(root) {
    var status = root.querySelector("[data-case-status]");
    var forms = Array.from(root.querySelectorAll("form[data-action]"));
    var busy = false;
    var leaving = false;
    forms.forEach(remember);

    function unsaved(except) {
      return forms.find(function (form) {
        return form !== except && form.hasAttribute("data-guard") && isDirty(form);
      });
    }

    /* Поле, без которого этого действия нет; пустые проверяются до запроса. */
    function missing(form, action) {
      return named(form).find(function (field) {
        var needs = (field.dataset.required || "").split(" ").indexOf(action) !== -1;
        return needs && !field.value.trim();
      });
    }

    async function act(form, button) {
      var own = button && button.dataset.action ? button : form;
      var action = own.dataset.action;
      var line = form.querySelector("[data-form-status]") || status;
      var saved = form.querySelector("[data-form-saved]");
      forms.forEach(function (other) { show(other.querySelector("[data-form-status]"), ""); });
      show(status, "");
      if (saved) saved.hidden = true;
      var empty = missing(form, action);
      if (empty) {
        show(line, REQUIRED.replace("{name}", empty.labels[0].textContent.trim()));
        empty.focus();
        return;
      }
      /* Страница перечитается: набранное рядом пропало бы. «Сохранить меры» её не трогает. */
      var stays = own.hasAttribute("data-stay");
      var other = stays ? null : unsaved(form);
      if (other) {
        show(line, UNSAVED);
        named(other)[0].focus();
        return;
      }
      if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) return;
      var body = {};
      named(form).forEach(function (field) {
        if (own.dataset.only && field.name !== own.dataset.only) return;
        if (form.hasAttribute("data-changed-only") && field.value === field.dataset.initial) return;
        body[field.name] = field.name === "category_id" ? field.value || null : field.value.trim();
      });
      if (!Object.keys(body).length && form.hasAttribute("data-changed-only")) {
        show(line, UNCHANGED);
        return;
      }
      busy = true;
      var result = await post(root.dataset.endpoint + "/" + action, body);
      busy = false;
      if (!result.data) {
        show(line, result.code === CARD_FAILED ? CARD_FAILED_CASE : result.text);
        return;
      }
      if (!stays) {
        leaving = true;
        window.location.reload();
        return;
      }
      named(form).forEach(function (field) {
        if (field.name in body) field.dataset.initial = field.value;
      });
      if (saved) saved.hidden = false;
    }

    forms.forEach(function (form) {
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        if (!busy) act(form, null);
      });
      form.querySelectorAll("button[data-action]").forEach(function (button) {
        button.addEventListener("click", function () { if (!busy) act(form, button); });
      });
    });

    /* Закрыли вкладку с набранными мерами — браузер спросит сам. */
    window.addEventListener("beforeunload", function (event) {
      if (!leaving && unsaved(null)) event.preventDefault();
    });
  }

  var newForm = document.querySelector("[data-complaint-new]");
  if (newForm) bindNew(newForm);
  var caseRoot = document.querySelector("[data-complaint]");
  if (caseRoot) bindCase(caseRoot);
})();
