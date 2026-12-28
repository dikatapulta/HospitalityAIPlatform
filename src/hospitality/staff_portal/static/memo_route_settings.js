/* «Шаблоны записок» — карточка «Порядки подписи» (spec 0117 §3, #1883;
 * templates/_memo_route_settings.html, memos_execution_api.py). Три списка шагов: подпись после
 * этапов (steps) и бухгалтерия по способам (cash, invoice). «Добавить шаг» — строка из <template>,
 * не больше data-max списка; «Выше» меняет порядок, «Убрать» убирает строку с экрана; людей на шаге —
 * не больше data-max-step-people. «Сохранить порядок» — POST целиком с паролем того, кто сохраняет;
 * до него — проверки сервера, у которых есть свой текст: название и люди у каждого шага, один
 * человек на одном шаге подписи, не больше data-max-people людей, документ ровно у одного шага
 * способа. Ответ — ключи шагов исполнения в порядке строк: новые запоминают свой, и повторное
 * сохранение не заводит шаг заново. Шаг, которого ждут записки, сервер не удалит (step_in_use) —
 * название убранного шага помнит titles. Тексты — data-msg-*; всё — textContent.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-route-settings]");
  if (!form) return;
  var msg = form.dataset;
  var status = form.querySelector("[data-route-status]");
  var warning = form.querySelector("[data-route-warning]");
  var save = form.querySelector("button[type=submit]");
  var password = form.querySelector("[name=password]");
  var maxStepPeople = Number(msg.maxStepPeople);
  var PASSWORD_REFUSALS = { "ERR-AUTH-017": msg.msgRefused, "ERR-AUTH-006": msg.msgBudget };
  var REFUSALS = {
    not_self: msg.msgNotSelf,
    own_step: msg.msgOwnStep,
    not_a_member: msg.msgMember,
    invalid: msg.msgInvalid
  };
  var titles = {};

  function all(root, selector) { return Array.prototype.slice.call(root.querySelectorAll(selector)); }

  function show(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  function list(name) { return form.querySelector('[data-route-list][data-list="' + name + '"]'); }

  function rows(name) { return all(list(name), "[data-route-row]"); }

  function people(row) {
    return all(row, "[data-step-person]").filter(function (box) { return box.checked; })
      .map(function (box) { return box.value; });
  }

  /* «Добавить шаг» у полного списка и «Выше» у первой строки — неактивны. */
  function sync() {
    all(form, "[data-route-add]").forEach(function (button) {
      button.disabled = rows(button.dataset.list).length >= Number(list(button.dataset.list).dataset.max);
    });
    all(form, "[data-route-list]").forEach(function (box) {
      all(box, "[data-route-row]").forEach(function (row, place) {
        row.querySelector("[data-route-up]").disabled = place === 0;
      });
    });
  }

  function limit(row) {
    var full = people(row).length >= maxStepPeople;
    all(row, "[data-step-person]").forEach(function (box) { box.disabled = !box.checked && full; });
  }

  function bind(row) {
    if (row.dataset.key) titles[row.dataset.key] = row.querySelector("[name=title]").value;
    row.addEventListener("change", function () { limit(row); });
    row.querySelector("[data-route-delete]").addEventListener("click", function () {
      row.remove();
      show("");
      sync();
    });
    row.querySelector("[data-route-up]").addEventListener("click", function () {
      if (row.previousElementSibling) row.parentNode.insertBefore(row, row.previousElementSibling);
      show("");
      sync();
    });
    limit(row);
  }

  all(form, "[data-route-row]").forEach(bind);
  sync();

  all(form, "[data-route-add]").forEach(function (button) {
    button.addEventListener("click", function () {
      var name = button.dataset.list;
      var blank = form.querySelector('[data-route-blank="' + (name === "steps" ? "steps" : "chain") + '"]');
      var row = blank.content.firstElementChild.cloneNode(true);
      list(name).appendChild(row);
      window.NecturnPeopleSearch.setup(row.querySelector("[data-people-search]"));
      bind(row);
      sync();
      show("");
      row.querySelector("[name=title]").focus();
    });
  });

  function step(row) {
    return { title: row.querySelector("[name=title]").value.trim(), people_ids: people(row) };
  }

  function chainStep(row) {
    var data = step(row);
    data.key = row.dataset.key || null;
    data.document = row.querySelector("[name=document]").value || null;
    return data;
  }

  /* Что не так — теми же правилами, что у сервера (memo_routes_config.py); пусто — всё верно. */
  function problem(data) {
    var steps = data.steps.concat(data.cash, data.invoice);
    var filled = steps.every(function (row) { return row.title && row.people_ids.length; });
    if (!data.steps.length || !data.cash.length || !data.invoice.length || !filled) return msg.msgFill;
    var signers = [];
    data.steps.forEach(function (row) { signers = signers.concat(row.people_ids); });
    if (new Set(signers).size !== signers.length) return msg.msgTwice;
    if (signers.length > Number(msg.maxPeople)) return msg.msgMany;
    var documents = [data.cash, data.invoice].every(function (chain) {
      return chain.filter(function (row) { return row.document; }).length === 1;
    });
    return documents ? "" : msg.msgDocument;
  }

  function refusal(envelope) {
    var detail = (envelope.details && envelope.details[0]) || {};
    if (detail.reason === "step_in_use") {
      return msg.msgInUse.replace("{step}", titles[detail.field] || "").replace("{count}", detail.count);
    }
    return REFUSALS[detail.reason] || msg.msgFailed;
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    var data = {
      steps: rows("steps").map(step),
      cash: rows("cash").map(chainStep),
      invoice: rows("invoice").map(chainStep)
    };
    var wrong = problem(data);
    if (wrong) { show(wrong); return; }
    if (!password.value) { show(msg.msgPassword); password.focus(); return; }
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
        ["cash", "invoice"].forEach(function (name) {
          rows(name).forEach(function (row, place) {
            row.dataset.key = answer[name][place];
            titles[row.dataset.key] = data[name][place].title;
          });
        });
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
})();
