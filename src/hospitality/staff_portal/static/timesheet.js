/* «Табель» (spec 0096 §6, §8): работники, номера терминала, графики (#1477 PR 1), «Сверка» (#1479),
 * «Загрузить список из Excel» (#1477).
 *
 * Ванильный JS без сборки (ADR-014, канон knowledge.js): кнопка раскрывает панель, формы
 * уходят POST по CSRF-контракту (Content-Type: application/json + Origin от fetch), после
 * успеха страница перезагружается. Разметку JS не рисует — только прячет и показывает
 * готовую из шаблона; строки дней сменного цикла — копии <template> той же разметки.
 * Поля формы — по name: пустое уходит null, флажок — true/false. Сервер — последнее слово:
 * проверки здесь только ловят пустое до отправки. «Сверка»: файл уходит multipart (Origin от
 * fetch), итог рисует сервер — JS кладёт готовый фрагмент в [data-result] без перезагрузки:
 * итог сверки нигде не хранится; причина расхождения сохраняется JSON-действием.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-endpoint]");
  if (!root) return;
  var endpoint = root.dataset.endpoint;

  var TAKEN = "ERR-TIMESHEET-006";
  var MESSAGES = {
    "ERR-AUTH-002": "Сессия истекла — войдите заново.",
    "ERR-AUTH-003": "Править табель может только ведущий табель.",
    "ERR-AUTH-009": "Страница устарела — обновите её.",
    "ERR-PLATFORM-002": "Проверьте поля — не сохранили.",
    "ERR-TIMESHEET-001": "Запись не найдена — обновите страницу."
  };

  function setBusy(busy) {
    root.querySelectorAll("button").forEach(function (button) { button.disabled = busy; });
  }

  function show(status, text) {
    if (!status) return;
    status.textContent = text;
    status.hidden = !text;
  }

  async function post(path, payload, taken) {
    var response = await fetch(endpoint + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    if (response.ok) return null;
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    var code = data && data.error && data.error.code;
    if (code === TAKEN && taken) return taken;
    return MESSAGES[code] || "Не получилось (" + (code || response.status) + "). Попробуйте ещё раз.";
  }

  async function act(path, payload, status, taken) {
    setBusy(true);
    show(status, "");
    try {
      var failure = await post(path, payload, taken);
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

  /* ---------- Панели: «Добавить работника», «Изменить», «Создать график» ---------- */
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
  function collect(form) {
    var payload = {};
    form.querySelectorAll("[name]").forEach(function (field) {
      if (field.hidden) return;
      if (field.type === "checkbox") {
        payload[field.name] = field.checked;
        return;
      }
      var value = field.value.trim();
      payload[field.name] = value === "" ? null : value;
    });
    return payload;
  }

  root.querySelectorAll("[data-ts-form]").forEach(function (form) {
    var status = form.querySelector("[data-form-status]");
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var missing = Array.prototype.some.call(form.querySelectorAll("[required]"), function (field) {
        return !field.hidden && !field.value.trim();
      });
      if (missing) {
        show(status, "Заполните обязательные поля.");
        return;
      }
      act(form.dataset.path, collect(form), status, form.dataset.taken);
    });
  });

  /* ---------- «Загрузить список из Excel» (#1477) ----------
   * Файл уходит multipart (Origin от fetch), ответ — счётчики; отказ — тот же разбор, что у
   * «Сверки» (uploadFailure, надписи — data-problem-* формы). После успеха страница
   * перезагружается, чтобы таблица показала новый список, а итог переживает перезагрузку
   * в sessionStorage и встаёт в [data-import-note]. */
  var LIST_NOTE = "timesheet-employee-list";

  var listNote = root.querySelector("[data-import-note]");
  if (listNote) {
    var saved = null;
    try {
      saved = window.sessionStorage.getItem(LIST_NOTE);
      window.sessionStorage.removeItem(LIST_NOTE);
    } catch (error) { /* хранилище закрыто — итог не показываем */ }
    if (saved) {
      listNote.querySelector("p").textContent = saved;
      listNote.hidden = false;
    }
  }

  root.querySelectorAll("[data-import-form]").forEach(function (form) {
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
          show(status, await uploadFailure(response, form));
        } else {
          var data = await response.json();
          if (data.in_file) {
            try {
              window.sessionStorage.setItem(LIST_NOTE, "Список загружен: добавлено " + data.added +
                ", обновлено " + data.updated + ", без изменений " + data.unchanged + ".");
            } catch (error) { /* хранилище закрыто — список обновится без итога */ }
            window.location.reload();
            return;
          }
          show(status, "В файле не нашлось ни одного работника — проверьте, что это список из 1С.");
        }
      } catch (error) {
        show(status, "Нет связи — попробуйте ещё раз.");
      }
      setBusy(false);
    });
  });

  /* Первый день цикла — только у сменного графика. */
  root.querySelectorAll("[data-schedule-select]").forEach(function (select) {
    var form = select.form;
    function sync() {
      var option = select.options[select.selectedIndex];
      var cycle = Boolean(option && option.dataset.cycle);
      form.querySelectorAll("[data-cycle-only]").forEach(function (item) { item.hidden = !cycle; });
    }
    select.addEventListener("change", sync);
    sync();
  });

  /* ---------- Номера терминала ---------- */
  root.addEventListener("click", function (event) {
    var unmap = event.target.closest("[data-unmap]");
    var notEmployee = event.target.closest("[data-not-employee]");
    if (unmap) {
      var number = unmap.dataset.unmap;
      if (!window.confirm("Отвязать номер " + number + "? Его отметки снова будут ждать сопоставления.")) return;
      act("/clock-ids/unmap", { clock_user_id: number },
        unmap.closest(".form").querySelector("[data-form-status]"));
    } else if (notEmployee) {
      var clockId = notEmployee.dataset.notEmployee;
      if (!window.confirm("Номер " + clockId + " — не работник? Отметки этого номера в табель не попадут.")) return;
      act("/clock-ids", { clock_user_id: clockId, employee_id: null },
        notEmployee.form.querySelector("[data-form-status]"));
    }
  });

  /* ---------- «Сверка»: файл уходит multipart, ответ — готовый фрагмент итога ---------- */
  var FILE_PROBLEMS = {
    format: "файл не прочитан — нужен CSV или XLSX.",
    size: "файл слишком большой или охватывает больше двух месяцев — разбейте выгрузку по неделям.",
    columns: "не нашли колонки номера в терминале и времени отметки.",
    time: "время отметки не прочитано, старше 400 дней или в будущем.",
    value: "номер в терминале, терминал или направление не подходят."
  };
  /* Отказ «columns» с details.missing — какой колонки нет и под какими названиями мы её узнаём (#1479). */
  var MISSING_COLUMNS = {
    number: "не нашли колонку номера в терминале — например, «User ID», «AC-No.» или «Номер в терминале».",
    time: "не нашли колонку времени отметки — например, «Punch Time», «Date/Time» или «Время отметки».",
    both: "не нашли колонки номера в терминале и времени отметки — например, «User ID» и «Punch Time»."
  };

  function missingColumns(missing) {
    if (!Array.isArray(missing) || !missing.length) return null;
    return missing.length > 1 ? MISSING_COLUMNS.both : MISSING_COLUMNS[missing[0]] || null;
  }

  function capitalize(text) {
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  async function uploadFailure(response, form) {
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    var code = data && data.error && data.error.code;
    var detail = (code === "ERR-TIMESHEET-005" && data.error.details && data.error.details[0]) || null;
    var problem = response.status === 413 || code === "ERR-FILES-001" ? "size" : detail && detail.problem;
    if (!problem) return MESSAGES[code] || "Не получилось (" + (code || response.status) + "). Попробуйте ещё раз.";
    var key = "problem" + capitalize(problem);
    var text = form.dataset[key] || (problem === "columns" && detail && missingColumns(detail.missing)) ||
      FILE_PROBLEMS[problem] || FILE_PROBLEMS.format;
    return detail && detail.line ? "Строка " + detail.line + ": " + text : capitalize(text);
  }

  root.querySelectorAll("[data-upload-form]").forEach(function (form) {
    var status = form.querySelector("[data-form-status]");
    var result = root.querySelector('[data-result="' + form.dataset.uploadForm + '"]');
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      var file = form.querySelector("input[type=file]");
      if (!file.files.length) {
        show(status, "Выберите файл.");
        return;
      }
      setBusy(true);
      show(status, "");
      result.hidden = true;
      try {
        var response = await fetch(endpoint + form.dataset.path, { method: "POST", body: new FormData(form) });
        if (response.ok) {
          result.innerHTML = await response.text();
          result.hidden = false;
        } else {
          show(status, await uploadFailure(response, form));
        }
      } catch (error) {
        show(status, "Нет связи — попробуйте ещё раз.");
      }
      setBusy(false);
    });
  });

  /* Причина расхождения итогов сохраняется сразу, без перезагрузки: итог сверки не хранится.
     Сохранённая на сервере — option.defaultSelected; отказ возвращает список к ней. */
  function savedReason(select) {
    var saved = Array.prototype.find.call(select.options, function (option) { return option.defaultSelected; });
    return saved ? saved.value : select.options[0].value;
  }

  root.addEventListener("change", async function (event) {
    var select = event.target.closest("[data-reason]");
    if (!select) return;
    var table = select.closest("[data-month]");
    var status = table.closest("[data-result]").querySelector("[data-reason-status]");
    var failure;
    select.disabled = true;
    try {
      failure = await post("/reconcile/reasons", {
        month: table.dataset.month,
        personnel_number: select.dataset.number,
        reason: select.value || null
      });
    } catch (error) {
      failure = "Нет связи — попробуйте ещё раз.";
    }
    if (failure) {
      select.value = savedReason(select);
    } else {
      Array.prototype.forEach.call(select.options, function (option) {
        option.defaultSelected = option.selected;
      });
    }
    show(status, failure || "Причина сохранена.");
    select.disabled = false;
  });

  /* ---------- Новый график ---------- */
  var scheduleForm = root.querySelector("[data-schedule-form]");
  if (!scheduleForm) return;
  var kind = scheduleForm.querySelector("[name=kind]");
  var cycleDays = scheduleForm.querySelector("[name=cycle_days]");
  var accounting = scheduleForm.querySelector("[name=accounting]");
  var weekly = scheduleForm.querySelector("[data-days-weekly]");
  var cycle = scheduleForm.querySelector("[data-days-cycle]");
  var template = scheduleForm.querySelector("[data-day-template]");
  var scheduleStatus = scheduleForm.querySelector("[data-form-status]");
  var maxDays = Number(cycleDays.max);

  function bindRest(row) {
    var rest = row.querySelector("[data-rest]");
    function sync() {
      row.querySelectorAll("[data-start], [data-end], [data-break]").forEach(function (input) {
        input.disabled = rest.checked;
      });
    }
    rest.addEventListener("change", sync);
    sync();
  }

  function buildCycle() {
    var count = Math.min(Math.max(Number(cycleDays.value) || 2, 2), maxDays);
    while (cycle.children.length > count) cycle.removeChild(cycle.lastElementChild);
    while (cycle.children.length < count) {
      var row = template.content.firstElementChild.cloneNode(true);
      row.querySelector("[data-day-label]").textContent = "День " + (cycle.children.length + 1);
      cycle.appendChild(row);
      bindRest(row);
    }
  }

  function syncKind() {
    var isCycle = kind.value === "cycle";
    scheduleForm.querySelectorAll("[data-cycle-only]").forEach(function (item) { item.hidden = !isCycle; });
    weekly.hidden = isCycle;
    cycle.hidden = !isCycle;
    if (isCycle) buildCycle();
  }

  function syncAccounting() {
    var summarized = accounting.value === "summarized";
    scheduleForm.querySelectorAll("[data-summarized-only]").forEach(function (item) { item.hidden = !summarized; });
  }

  weekly.querySelectorAll("[data-day]").forEach(bindRest);
  kind.addEventListener("change", syncKind);
  cycleDays.addEventListener("change", buildCycle);
  accounting.addEventListener("change", syncAccounting);
  syncKind();
  syncAccounting();

  function readDays() {
    var rows = (kind.value === "cycle" ? cycle : weekly).querySelectorAll("[data-day]");
    var days = [];
    for (var index = 0; index < rows.length; index += 1) {
      var row = rows[index];
      if (row.querySelector("[data-rest]").checked) {
        days.push(null);
        continue;
      }
      var start = row.querySelector("[data-start]").value;
      var end = row.querySelector("[data-end]").value;
      if (!start || !end) return "У рабочего дня «" + row.querySelector("[data-day-label]").textContent +
        "» нужны начало и конец — или отметьте его выходным.";
      var pause = row.querySelector("[data-break]").value;
      days.push({ start: start, end: end, break_minutes: pause === "" ? null : Number(pause) });
    }
    if (days.every(function (day) { return day === null; })) return "Нужен хотя бы один рабочий день.";
    return days;
  }

  scheduleForm.addEventListener("submit", function (event) {
    event.preventDefault();
    var name = scheduleForm.querySelector("[name=name]").value.trim();
    if (!name) {
      show(scheduleStatus, "Напишите название графика.");
      return;
    }
    var days = readDays();
    if (typeof days === "string") {
      show(scheduleStatus, days);
      return;
    }
    act("/schedules", {
      name: name,
      kind: kind.value,
      accounting: accounting.value,
      period_months: accounting.value === "summarized"
        ? Number(scheduleForm.querySelector("[name=period_months]").value) : 1,
      holidays_off: scheduleForm.querySelector("[name=holidays_off]").checked,
      days: days
    }, scheduleStatus);
  });
})();
