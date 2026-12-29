/* «Продажи» (spec 0098 §4, §7; spec 0106, spec 0107; #1513, #1642): запросы, карточка
 * запроса с предложением и деньгами, клиенты, вкладка «Деньги».
 *
 * Ванильный JS без сборки (ADR-014, канон timesheet.js): кнопка раскрывает панель, формы и
 * кнопки уходят POST по CSRF-контракту (Content-Type: application/json + Origin от fetch),
 * после успеха страница перезагружается; форма с data-go открывает адрес из ответа (новый
 * запрос или клиент). Поля формы — по name: пустое уходит null, data-number — числом,
 * data-money — суммой без пробелов с точкой, data-bool — true/false. Черновик предложения
 * (form[data-quote-form]) несёт строки [data-quote-line] полями [data-field]; пустое поле
 * строки не уходит — действует умолчание модуля. «Подтвердить оплату» ([data-sales-confirm]) —
 * окно подтверждения действия под именем (window.NecturnMemoConfirm из memo_confirm.js).
 * Группа (spec 0098 §6): «Загрузить список» ([data-sales-upload]) уходит FormData сразу после
 * выбора файла, отметка PMS ([data-pms-form]) — по отмеченным строкам [data-row]. «Листы для
 * служб» берут этот же файл: «Принято» — кнопка [data-sales-act].
 * Форма с data-confirm («Объединить с…», spec 0098 §7) спрашивает подтверждение перед отправкой.
 * «Вернуть клиенту» по ссылке (form[data-sales-refund], spec 0100 §6) и «Повторить возврат»
 * ([data-sales-refund-retry]) — то же окно подтверждения; «Скопировать ссылку» — [data-sales-copy].
 * «Подписаться на календарь» ([data-sales-calendar], spec 0100 §9) страницу не перезагружает:
 * адрес ленты из ответа показывается в [data-calendar-link] один раз.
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
    "ERR-SALES-004": "Файл не прочитан как список гостей — проверьте шапку по шаблону отеля или скачайте шаблон.",
    "ERR-SALES-060": "Отчёт о рынке не прочитан:",
    "ERR-SALES-006": "Это действие вам недоступно: запрос ведёт другой отдел или менеджер.",
    "ERR-SALES-007": "Дата уже прошла — проверьте даты.",
    "ERR-SALES-008": "В настройках отдела этого нет — обратитесь к руководителю отдела.",
    "ERR-SALES-009": "Сначала отметьте «Проверено в PMS».",
    "ERR-SALES-010": "Эти записи не объединить: запрос уже закрыт или из другого отдела, у обоих своё предложение, деньги или список гостей, либо у клиентов разные реквизиты.",
    "ERR-SALES-011": "Клиента или контакта уже нет в списке — обновите страницу.",
    "ERR-SALES-030": "Эта версия уже не черновик — обновите страницу.",
    "ERR-SALES-031": "Эту версию сначала утверждает сотрудник с правом утверждать цену — нажмите «На утверждение».",
    "ERR-SALES-032": "Свою версию утверждает другой сотрудник отдела с правом утверждать цену.",
    "ERR-SALES-033": "Срок действия предложения в прошлом — поправьте дату или нажмите «Продлить».",
    "ERR-SALES-034": "Бланк отеля для предложений не настроен — обратитесь к руководителю отдела.",
    "ERR-SALES-040": "Это больше, чем осталось в поступлении, — проверьте сумму.",
    "ERR-SALES-041": "Это поступление уже учтено иначе — обновите страницу.",
    "ERR-SALES-042": "Сначала ответьте, то же ли это поступление, что и похожее.",
    "ERR-SALES-043": "Подтверждённое распределение не снимается: ошибку исправляют возвратом.",
    "ERR-SALES-044": "Вернуть можно не больше, чем получено по запросу.",
    "ERR-SALES-045": "Этой вехе ссылка не выпускается: она уже закрыта, это возврат или плательщик работает по договору — ему выставляют счёт.",
    "ERR-PAYMENTS-001": "Онлайн-оплата сейчас выключена.",
    "ERR-PAYMENTS-002": "Платёжный провайдер не ответил — попробуйте позже или выставьте счёт.",
    "ERR-PAYMENTS-003": "По ссылке этой вехи уже заплатили. На остаток добавьте новую веху.",
    "ERR-FILES-001": "Файл больше 10 МБ — сохраните список без лишних листов."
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
    return answer(response);
  }

  async function answer(response) {
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    if (response.ok) return { data: data };
    var code = data && data.error && data.error.code;
    var reason = data && data.error && data.error.details && data.error.details[0] && data.error.details[0].reason;
    var text = MESSAGES[code] || "Не получилось (" + (code || response.status) + "). Попробуйте ещё раз.";
    return { failure: reason ? text + " " + reason : text };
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
  function fieldValue(field, value) {
    if ("number" in field.dataset || "int" in field.dataset) return Number(value);
    if ("money" in field.dataset) return value.replace(/\s/g, "").replace(",", ".");
    if ("bool" in field.dataset) return value === "true";
    return value;
  }

  function collect(form) {
    var payload = {};
    form.querySelectorAll("[name]").forEach(function (field) {
      var value = field.value.trim();
      payload[field.name] = value === "" ? null : fieldValue(field, value);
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
    if ("quoteForm" in form.dataset) {
      payload.lines = [];
      form.querySelectorAll("[data-quote-line]").forEach(function (row) {
        var line = { kind: row.dataset.lineKind };
        row.querySelectorAll("[data-field]").forEach(function (field) {
          var value = field.value.trim();
          if (value !== "") line[field.dataset.field] = fieldValue(field, value);
        });
        payload.lines.push(line);
      });
    }
    return payload;
  }

  /* ---------- Строки черновика предложения: «+ Номера», «+ Строка сметы», «Убрать» ---------- */
  root.querySelectorAll("[data-line-add]").forEach(function (button) {
    var form = button.closest("form");
    var template = form.querySelector('template[data-line-template="' + button.dataset.lineAdd + '"]');
    var list = form.querySelector("[data-lines]");
    if (!template || !list) return;
    button.addEventListener("click", function () {
      list.appendChild(template.content.cloneNode(true));
      var first = list.lastElementChild && list.lastElementChild.querySelector("input, select");
      if (first) first.focus();
    });
  });
  root.addEventListener("click", function (event) {
    var remove = event.target.closest("[data-line-remove]");
    var row = remove && remove.closest("[data-quote-line]");
    if (row) row.remove();
  });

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
      if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) return;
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

  /* ---------- «Загрузить список» гостей группы: файл уходит сразу после выбора ---------- */
  root.querySelectorAll("[data-sales-upload]").forEach(function (form) {
    var input = form.querySelector("[data-upload-input]");
    var status = form.querySelector("[data-form-status]");
    if (!input) return;
    input.addEventListener("change", async function () {
      if (!input.files.length) return;
      setBusy(true);
      show(status, "");
      try {
        var body = new FormData();
        body.append("file", input.files[0]);
        var result = await answer(await fetch(endpoint + form.dataset.path, { method: "POST", body: body }));
        if (!result.failure && result.data && result.data.created === false) {
          show(status, "Этот список уже загружен — версия " + result.data.version + ".");
        } else if (!result.failure) {
          window.location.reload();
          return;
        } else {
          show(status, result.failure);
        }
      } catch (error) {
        show(status, "Нет связи — попробуйте ещё раз.");
      }
      input.value = "";
      setBusy(false);
    });
  });

  /* ---------- Отметка PMS по строкам списка: выбранные строки и одна отметка ---------- */
  root.querySelectorAll("[data-pms-form]").forEach(function (form) {
    var status = form.querySelector("[data-form-status]");
    var all = form.querySelector("[data-rows-all]");
    if (all) {
      all.addEventListener("change", function () {
        form.querySelectorAll("[data-row]").forEach(function (box) { box.checked = all.checked; });
      });
    }
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var ids = Array.prototype.map.call(form.querySelectorAll("[data-row]:checked"), function (box) {
        return box.value;
      });
      if (!ids.length) {
        show(status, "Выберите строки списка.");
        return;
      }
      var choice = form.querySelector('[name="status"]').value;
      var reason = form.querySelector('[name="reason"]').value.trim();
      if (choice === "rejected" && !reason) {
        show(status, "Напишите, почему PMS не приняла.");
        return;
      }
      act(form.dataset.path, { row_ids: ids, status: choice || null, reason: reason || null }, status, false);
    });
  });

  /* ---------- «Подтвердить оплату {сумма}»: вопрос, затем окно ключа или пароля ---------- */
  async function confirmed(question, receipt, intent) {
    if (question && !window.confirm(question)) return;
    if (!window.NecturnMemoConfirm) {
      show(pageStatus, "Страница устарела — обновите её.");
      return;
    }
    var done = await window.NecturnMemoConfirm.run(receipt, intent);
    if (done) window.location.reload();
  }

  root.querySelectorAll("[data-sales-confirm]").forEach(function (button) {
    button.addEventListener("click", function () {
      confirmed(button.dataset.confirm, button.dataset.receipt, {
        kind: "confirm",
        allocation_ids: JSON.parse(button.dataset.allocations)
      });
    });
  });

  /* ---------- «Вернуть клиенту» по ссылке: сумма и записка, вопрос, то же окно ---------- */
  root.querySelectorAll("form[data-sales-refund]").forEach(function (form) {
    var status = form.querySelector("[data-form-status]");
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      show(status, "");
      var data = collect(form);
      if (!data.amount || !data.memo_number) {
        show(status, "Заполните обязательные поля.");
        return;
      }
      if (!(Number(data.amount) > 0)) {
        show(status, "Проверьте сумму.");
        return;
      }
      if (Number(data.amount) > Number(form.dataset.limit)) {
        show(status, form.dataset.tooMuch);
        return;
      }
      confirmed(form.dataset.confirm.replace("{sum}", data.amount), form.dataset.receipt, {
        kind: "refund",
        amount: data.amount,
        memo_number: data.memo_number
      });
    });
  });
  root.querySelectorAll("[data-sales-refund-retry]").forEach(function (button) {
    button.addEventListener("click", function () {
      confirmed(button.dataset.confirm, button.dataset.receipt, {
        kind: "refund_retry",
        refund_id: button.dataset.refund
      });
    });
  });

  /* ---------- «Скопировать ссылку» на оплату: буфер недоступен — поле выделено ---------- */
  root.querySelectorAll("[data-sales-copy]").forEach(function (button) {
    button.addEventListener("click", async function () {
      var source = button.closest("[data-copy-box]").querySelector("[data-copy-source]");
      try {
        await navigator.clipboard.writeText(source.value);
        button.textContent = "Ссылка скопирована";
      } catch (error) {
        source.focus();
        source.select();
        button.textContent = "Скопируйте выделенное";
      }
    });
  });

  /* ---------- «Подписаться на календарь»: адрес ленты — из ответа, один раз ---------- */
  root.querySelectorAll("[data-sales-calendar]").forEach(function (button) {
    button.addEventListener("click", async function () {
      if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
      var box = root.querySelector("[data-calendar-link]");
      setBusy(true);
      show(pageStatus, "");
      try {
        var result = await post(button.dataset.path, {});
        if (result.failure) show(pageStatus, result.failure);
        else if (box && result.data && result.data.url) {
          box.querySelector("[data-calendar-url]").value = result.data.url;
          box.querySelector("[data-calendar-open]").href = result.data.url.replace(/^https?:/, "webcal:");
          box.hidden = false;
        }
      } catch (error) {
        show(pageStatus, "Нет связи — попробуйте ещё раз.");
      }
      setBusy(false);
    });
  });
})();
