/* Экран «Касса» модуля передачи смены (spec 0103 §4, #1561; templates/handover.html).
 *
 * Формул здесь нет: ушли из поля — POST {api}/fields {name, value}; ответ сервера —
 * {values, cells, checks}: вписанное строкой бланка, посчитанные ячейки и обе проверки.
 * Поле с курсором скрипт не трогает — второй человек на стойке не сбивает первого, а его
 * поля приходят с ответом на любую правку. Вписанное, чего сервер ещё не принял (unsaved),
 * не затирается, и пока такое есть, ни фиксации, ни смены вида нет: иначе касса замерла бы
 * с прежней суммой, а ошибка пропала бы с перезагрузкой. Вид бланка — поле kind
 * и перезагрузка: раскладка у видов разная. Кнопки — POST действия и перезагрузка той же
 * смены; «Зафиксировать и напечатать» печатает после перезагрузки (?print=1). «Подтянуть из
 * Opera» (#1566) ждёт приёма вписанного, как фиксация, и перезагружает: колонка «Опера» и пометки
 * приходят со страницей. Исправление после закрытия — окно подтверждения (memo_confirm.js,
 * window.NecturnMemoConfirm.run). «Подписать здесь паролем» — окно коллеги (colleague_confirm.js,
 * window.NecturnColleagueConfirm.run) с намерением {kind: "sign_here", signer, revision, remark}.
 * Тексты — data-msg-*, всё — textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-handover-cash]");
  if (!root) return;
  var api = root.dataset.api;
  var errorBox = root.querySelector("[data-error]");

  function show(text) {
    errorBox.textContent = text || "";
    errorBox.hidden = !text;
  }

  async function post(url, body) {
    var response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
    var data = await response.json().catch(function () { return null; });
    if (!response.ok) {
      var envelope = (data && data.error) || {};
      var failure = new Error(envelope.code || String(response.status));
      failure.code = envelope.code;
      failure.problem = ((envelope.details || [])[0] || {}).problem;
      throw failure;
    }
    return data;
  }

  // Перезагрузка той же смены: открытая в 19:59 страница после 20:00 не уйдёт на новую.
  function reload(extra) {
    var url = new URL(window.location.href);
    url.search = "";
    url.searchParams.set("date", root.dataset.shiftDate);
    url.searchParams.set("shift", root.dataset.shiftKey);
    if (extra) url.searchParams.set(extra, "1");
    window.location.assign(url.toString());
  }

  function refused(error) {
    if (error.code === "ERR-HANDOVER-002") {
      show(root.dataset.msgStale);
      window.setTimeout(function () { reload(); }, 1500);
    } else if (error.problem === "note_required") {
      show(root.dataset.msgNote);
    } else if (error.problem === "signer_twice") {
      show(root.dataset.msgSignerTwice);
    } else if (error.problem === "signer") {
      show(root.dataset.msgSigner);
    } else if (error.problem === "roster") {
      show(root.dataset.msgRoster);
    } else if (error.code === "ERR-HANDOVER-006" && error.problem === "no_report") {
      show(root.dataset.msgPms);
    } else {
      show(root.dataset.msgFailed);
    }
  }

  var unsaved = new Set(); // поля, вписанное в которые сервер ещё не принял
  var queue = Promise.resolve(); // поля уходят по одному: ответы не обгоняют друг друга

  function apply(view) {
    Object.keys(view.cells).forEach(function (key) {
      root.querySelectorAll('[data-cell="' + CSS.escape(key) + '"]').forEach(function (el) {
        el.textContent = view.cells[key];
      });
    });
    root.querySelectorAll("[data-field]").forEach(function (el) {
      if (el === document.activeElement || unsaved.has(el)) return;
      el.value = view.values[el.dataset.field] || "";
    });
    ["card", "cash"].forEach(function (key) {
      var el = root.querySelector('[data-check="' + key + '"]');
      if (!el) return;
      var check = view.checks[key];
      el.hidden = !check;
      el.textContent = check ? check.text : "";
      el.classList.toggle("sheet-check-ok", Boolean(check && check.ok));
      el.classList.toggle("sheet-check-bad", Boolean(check && !check.ok));
    });
  }

  async function send(el) {
    var typed = el.value;
    try {
      var view = await post(api + "/fields", { name: el.dataset.field, value: typed });
      // Пока ответ шёл, поле могли поправить снова — тогда оно ждёт своей отправки.
      if (el.value === typed) {
        unsaved.delete(el);
        el.classList.remove("is-invalid");
        el.value = view.values[el.dataset.field] || "";
      }
      if (!root.querySelector(".is-invalid")) show("");
      apply(view);
    } catch (error) {
      el.classList.add("is-invalid");
      refused(error);
    }
  }

  function save(el) {
    unsaved.add(el);
    queue = queue.then(function () { return send(el); });
    return queue;
  }

  // Всё вписанное принято сервером? Непринятое отправляется ещё раз (связь могла вернуться);
  // отказ — ошибка на экране и курсор в поле, а действие не идёт.
  async function settled() {
    var active = document.activeElement;
    if (active && active.dataset.field !== undefined) active.blur(); // change ещё не ушёл
    await queue;
    unsaved.forEach(save);
    await queue;
    if (!unsaved.size) return true;
    unsaved.values().next().value.focus();
    return false;
  }

  root.addEventListener("change", function (event) {
    var el = event.target;
    if (el.dataset.field !== undefined && !el.readOnly) save(el);
  });
  // Enter — к следующему полю, как Tab на ручном бланке; в примечании — новая строка.
  root.addEventListener("keydown", function (event) {
    var el = event.target;
    if (event.key !== "Enter" || el.dataset.field === undefined || el.tagName === "TEXTAREA") return;
    event.preventDefault();
    var fields = Array.from(root.querySelectorAll("[data-field]:not([readonly])"));
    var next = fields[fields.indexOf(el) + 1];
    if (next) next.focus();
    else el.blur();
  });

  root.querySelectorAll("[data-kind]").forEach(function (button) {
    button.addEventListener("click", async function () {
      if (button.getAttribute("aria-pressed") === "true") return;
      try {
        if (!(await settled())) return;
        await post(api + "/fields", { name: "kind", value: button.dataset.kind });
        reload();
      } catch (error) {
        refused(error);
      }
    });
  });

  var actions = {
    freeze: async function () {
      if (!(await settled())) return;
      await post(api + "/freeze");
      reload("print");
    },
    "pull-pms": async function () {
      if (!(await settled())) return;
      await post(api + "/pull-pms");
      reload();
    },
    reopen: function () { return post(api + "/reopen", { reason: "" }).then(function () { reload(); }); },
    "sign-on-paper": function () {
      return post(api + "/signed-on-paper").then(function () { reload(); });
    },
    "pass-on-paper": function (button) {
      if (!window.confirm(button.dataset.confirmText)) return Promise.resolve();
      return post(root.dataset.paperApi, {
        shift_date: root.dataset.shiftDate,
        shift_key: root.dataset.shiftKey
      }).then(function () { reload(); });
    },
    correct: async function () {
      var box = root.querySelector("[data-correct-reason]");
      var reason = box.value.trim();
      if (!reason) { show(root.dataset.msgReason); box.focus(); return; }
      var done = await window.NecturnMemoConfirm.run(root.dataset.id, { kind: "correct", reason: reason });
      if (done) reload();
    },
    "sign-here": async function (button) {
      var done = await window.NecturnColleagueConfirm.run(api, function (answer) {
        return {
          kind: "sign_here",
          signer: answer.signer,
          revision: Number(button.dataset.revision),
          remark: answer.remark
        };
      });
      if (done) reload();
    },
    print: function () { window.print(); return Promise.resolve(); }
  };
  root.querySelectorAll("[data-action]").forEach(function (button) {
    button.addEventListener("click", async function () {
      button.disabled = true;
      try {
        await actions[button.dataset.action](button);
      } catch (error) {
        refused(error);
      } finally {
        button.disabled = false;
      }
    });
  });

  var params = new URLSearchParams(window.location.search);
  if (params.get("print") === "1") {
    params.delete("print");
    window.history.replaceState(null, "", window.location.pathname + "?" + params.toString());
    window.addEventListener("load", function () { window.print(); });
  }

  // Лист A4 в мм: колонка уже листа — лист ужимается целиком (--sheet-zoom, demo_handover.css).
  var sheetBox = root.querySelector(".handover-sheets");
  var sheet = root.querySelector(".sheet");
  function fitSheet() {
    if (!sheet || sheetBox.clientWidth === 0) return;
    sheetBox.style.setProperty("--sheet-zoom", "1");
    var zoom = Math.min(1, sheetBox.clientWidth / sheet.offsetWidth);
    sheetBox.style.setProperty("--sheet-zoom", zoom.toFixed(3));
  }
  if (sheetBox && "ResizeObserver" in window) new ResizeObserver(fitSheet).observe(sheetBox);
})();
