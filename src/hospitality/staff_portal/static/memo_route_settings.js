/* «Шаблоны записок» — карточки «Порядки подписи» (spec 0117 §3, #1883, #1894, #1897;
 * memos_execution_api.py, memos_banquet_api.py): денежная записка (templates/_memo_route_settings.html,
 * data-kind="payment"), выплаты (_memo_payout_settings.html, data-kind="payout") и банкеты
 * (_memo_banquet_settings.html, data-kind="banquet"); строки шагов — _memo_route_rows.html. Каждая
 * [data-route-settings] — своя форма со своей кнопкой, пароль у каждой свой.
 *   Списки шагов: подпись (steps) и бухгалтерия — по способам (cash, invoice) или на все выплаты
 *   (payroll). «Добавить шаг» — строка из <template>, не больше data-max списка; «Выше» меняет
 *   порядок, «Убрать» убирает строку с экрана; людей на шаге — не больше data-max-step-people.
 *   Выплаты: порядок службы [data-payout-item] — заголовок, заготовка, кто подаёт (не больше
 *   data-max-authors) и свой список steps; «Добавить порядок» — из <template data-payout-blank>.
 *   Банкеты: три порядка [data-banquet-item] (data-kind) — заголовок, заготовка, список steps; кто
 *   ведёт банкеты, кто утверждает стандарт и отметка о графике — одни на карточку.
 * Сохранение — POST целиком с паролем того, кто сохраняет; до него — проверки сервера, у которых
 * есть свой текст: пустое поле, один человек на одном шаге подписи, не больше data-max-people
 * людей в порядке, документ ровно у одного шага цепочки. Ответ — ключи в порядке строк: новые
 * запоминают свой, и повторное сохранение ничего не заводит заново. Шаг, которого ждут записки,
 * сервер не удалит (step_in_use) — название убранного помнит titles. С карточкой уходят и ключи,
 * что на ней были (seen: шаги цепочек и порядки выплат, после сохранения — из ответа): другой
 * менеджер за это время добавил или убрал порядок либо шаг — отказ stale, и старая страница его
 * правку не сотрёт. У банкета ключей нет. Тексты — data-msg-*; всё — textContent.
 */
(function () {
  "use strict";

  function all(root, selector) { return Array.prototype.slice.call(root.querySelectorAll(selector)); }

  function picked(root, selector) {
    return all(root, selector).filter(function (box) { return box.checked; })
      .map(function (box) { return box.value; });
  }

  /* Отмечено до предела — остальные галочки неактивны. */
  function cap(root, selector, max) {
    var full = picked(root, selector).length >= max;
    all(root, selector).forEach(function (box) { box.disabled = !box.checked && full; });
  }

  function value(root, name) { return root.querySelector("[name=" + name + "]").value.trim(); }

  function setUp(form) {
    var msg = form.dataset;
    var status = form.querySelector("[data-route-status]");
    var warning = form.querySelector("[data-route-warning]");
    var save = form.querySelector("button[type=submit]");
    var password = form.querySelector("[name=password]");
    var payouts = form.querySelector("[data-payout-list]");
    var addPayout = form.querySelector("[data-payout-add]");
    var PASSWORD_REFUSALS = { "ERR-AUTH-017": msg.msgRefused, "ERR-AUTH-006": msg.msgBudget };
    var REFUSALS = {
      not_self: msg.msgNotSelf,
      own_step: msg.msgOwnStep,
      own_route: msg.msgOwnRoute,
      not_a_member: msg.msgMember,
      stale: msg.msgStale,
      invalid: msg.msgInvalid
    };
    var titles = {};

    function show(text) {
      status.textContent = text || "";
      status.hidden = !text;
    }

    /* Список `name` формы или одного порядка выплаты. */
    function list(name, root) {
      return (root || form).querySelector('[data-route-list][data-list="' + name + '"]');
    }

    function rows(name, root) { return all(list(name, root), "[data-route-row]"); }

    /* «Добавить…» у полного списка и «Выше» у первой строки — неактивны. */
    function sync() {
      all(form, "[data-route-list]").forEach(function (box) {
        var steps = all(box, "[data-route-row]");
        box.nextElementSibling.disabled = steps.length >= Number(box.dataset.max);
        steps.forEach(function (row, place) {
          row.querySelector("[data-route-up]").disabled = place === 0;
        });
      });
      if (payouts) addPayout.disabled = payouts.childElementCount >= Number(payouts.dataset.max);
    }

    function changed() { show(""); sync(); }

    function bindRow(row) {
      var limit = function () { cap(row, "[data-step-person]", Number(msg.maxStepPeople)); };
      if (row.dataset.key) titles[row.dataset.key] = row.querySelector("[name=title]").value;
      row.addEventListener("change", limit);
      row.querySelector("[data-route-delete]").addEventListener("click", function () {
        row.remove();
        changed();
      });
      row.querySelector("[data-route-up]").addEventListener("click", function () {
        if (row.previousElementSibling) row.parentNode.insertBefore(row, row.previousElementSibling);
        changed();
      });
      limit();
    }

    function bindAdd(button) {
      button.addEventListener("click", function () {
        var kind = button.dataset.list === "steps" ? "steps" : "chain";
        var blank = form.querySelector('[data-route-blank="' + kind + '"]');
        var row = blank.content.firstElementChild.cloneNode(true);
        button.previousElementSibling.appendChild(row);
        window.NecturnPeopleSearch.setup(row.querySelector("[data-people-search]"));
        bindRow(row);
        changed();
        row.querySelector("[name=title]").focus();
      });
    }

    function bindPayout(item) {
      var limit = function () { cap(item, "[data-route-author]", Number(msg.maxAuthors)); };
      item.addEventListener("change", limit);
      item.querySelector("[data-payout-delete]").addEventListener("click", function () {
        item.remove();
        changed();
      });
      limit();
    }

    all(form, "[data-route-row]").forEach(bindRow);
    all(form, "[data-route-add]").forEach(bindAdd);
    all(form, "[data-payout-item]").forEach(bindPayout);
    if (msg.kind === "banquet") {
      var limitAuthors = function () { cap(form, "[data-route-author]", Number(msg.maxAuthors)); };
      form.addEventListener("change", limitAuthors);
      limitAuthors();
    }
    if (payouts) {
      addPayout.addEventListener("click", function () {
        var blank = form.querySelector("[data-payout-blank]");
        var item = blank.content.firstElementChild.cloneNode(true);
        payouts.appendChild(item);
        all(item, "[data-people-search]").forEach(window.NecturnPeopleSearch.setup);
        all(item, "[data-route-row]").forEach(bindRow);
        all(item, "[data-route-add]").forEach(bindAdd);
        bindPayout(item);
        changed();
        item.querySelector("[name=route_title]").focus();
      });
    }
    sync();

    function step(row) {
      return { title: value(row, "title"), people_ids: picked(row, "[data-step-person]") };
    }

    function chainStep(row) {
      var data = step(row);
      data.key = row.dataset.key || null;
      data.document = row.querySelector("[name=document]").value || null;
      return data;
    }

    function payout(item) {
      return {
        key: item.dataset.key || null,
        title: value(item, "route_title"),
        body: value(item, "route_body"),
        author_ids: picked(item, "[data-route-author]"),
        steps: rows("steps", item).map(step)
      };
    }

    function filled(steps) {
      return steps.length > 0 && steps.every(function (row) { return row.title && row.people_ids.length; });
    }

    function signersWrong(steps) {
      var signers = [];
      steps.forEach(function (row) { signers = signers.concat(row.people_ids); });
      if (new Set(signers).size !== signers.length) return msg.msgTwice;
      return signers.length > Number(msg.maxPeople) ? msg.msgMany : "";
    }

    function documented(chain) {
      return chain.filter(function (row) { return row.document; }).length === 1;
    }

    /* Карточка денежной записки и карточка выплат: что послать, что не так (теми же правилами, что
     * у сервера, memo_routes_config.py; пусто — всё верно) и куда лечь ключам ответа. */
    var payment = {
      collect: function () {
        return {
          steps: rows("steps").map(step),
          cash: rows("cash").map(chainStep),
          invoice: rows("invoice").map(chainStep)
        };
      },
      problem: function (data) {
        if (![data.steps, data.cash, data.invoice].every(filled)) return msg.msgFill;
        var wrong = signersWrong(data.steps);
        return wrong || (documented(data.cash) && documented(data.invoice) ? "" : msg.msgDocument);
      },
      chains: ["cash", "invoice"]
    };
    var payroll = {
      collect: function () {
        return {
          routes: all(payouts, "[data-payout-item]").map(payout),
          payroll: rows("payroll").map(chainStep)
        };
      },
      problem: function (data) {
        var empty = data.routes.some(function (route) {
          return !route.title || !route.body || !route.author_ids.length || !route.steps.length;
        });
        if (empty) return msg.msgFill;
        if (!filled(data.payroll) || !data.routes.every(function (route) { return filled(route.steps); })) {
          return msg.msgFillSteps;
        }
        var wrong = data.routes.map(function (route) { return signersWrong(route.steps); }).filter(Boolean);
        return wrong[0] || (documented(data.payroll) ? "" : msg.msgDocument);
      },
      chains: ["payroll"]
    };
    var banquets = {
      collect: function () {
        return {
          routes: all(form, "[data-banquet-item]").map(function (item) {
            return {
              kind: item.dataset.kind,
              title: value(item, "route_title"),
              body: value(item, "route_body"),
              steps: rows("steps", item).map(step)
            };
          }),
          author_ids: picked(form, "[data-route-author]"),
          standard_approver_id: value(form, "standard_approver_id") || null,
          calendar_service_keys: picked(form, "[data-calendar-service]"),
          calendar_shows_pending: form.querySelector("[name=calendar_shows_pending]").checked
        };
      },
      problem: function (data) {
        if (data.routes.some(function (route) {
          return !route.title || !route.body || !route.steps.length;
        })) return msg.msgFill;
        if (!data.routes.every(function (route) { return filled(route.steps); })) return msg.msgFillSteps;
        return data.routes.map(function (route) { return signersWrong(route.steps); }).filter(Boolean)[0] || "";
      },
      chains: []
    };
    var kind = { payment: payment, payout: payroll, banquet: banquets }[msg.kind];

    /* Ключи шагов цепочек и порядков выплат, что сейчас на странице. */
    function keysOnPage() {
      var found = [];
      kind.chains.forEach(function (name) {
        rows(name).forEach(function (row) { if (row.dataset.key) found.push(row.dataset.key); });
      });
      all(form, "[data-payout-item]").forEach(function (item) {
        if (item.dataset.key) found.push(item.dataset.key);
      });
      return found;
    }
    var seen = keysOnPage();

    function refusal(envelope) {
      var detail = (envelope.details && envelope.details[0]) || {};
      if (detail.reason === "step_in_use") {
        return msg.msgInUse.replace("{step}", titles[detail.field] || "").replace("{count}", detail.count);
      }
      return REFUSALS[detail.reason] || msg.msgFailed;
    }

    function remember(answer, data) {
      kind.chains.forEach(function (name) {
        rows(name).forEach(function (row, place) {
          row.dataset.key = answer[name][place];
          titles[row.dataset.key] = data[name][place].title;
        });
      });
      all(form, "[data-payout-item]").forEach(function (item, place) {
        item.dataset.key = answer.routes[place];
      });
      seen = keysOnPage();
    }

    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      var data = kind.collect();
      var wrong = kind.problem(data);
      if (wrong) { show(wrong); return; }
      if (!password.value) { show(msg.msgPassword); password.focus(); return; }
      if (kind.chains.length) data.seen = seen;
      data.password = password.value;
      save.disabled = true;
      show("");
      try {
        var response = await fetch(msg.api, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data)
        });
        var answer = null;
        try { answer = await response.json(); } catch (error) { /* не конверт */ }
        var envelope = (answer && answer.error) || {};
        if (response.ok && answer) {
          remember(answer, data);
          password.value = "";
          if (warning && warning.hasAttribute("data-until-saved")) warning.hidden = true;
          show(msg.msgSaved);
        } else if (PASSWORD_REFUSALS[envelope.code]) {
          password.value = "";
          password.focus();
          show(PASSWORD_REFUSALS[envelope.code]);
        } else {
          show(refusal(envelope));
        }
      } catch (error) {
        show(msg.msgFailed);
      }
      save.disabled = false;
    });
  }

  document.querySelectorAll("[data-route-settings]").forEach(setUp);
})();
