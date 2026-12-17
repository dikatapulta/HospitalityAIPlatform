/* «Шаблоны записок» — карточка «Возврат депозита за банкет» (spec 0095 §3, §8; PR 4а серии #1397;
 * templates/_memo_deposit_settings.html, memos_deposit_api.py). Правила — строки «дней — %»,
 * «Добавить правило» — из <template>, не больше data-max-tiers; люди на шагах — галочки с поиском
 * (static/memo_people_search.js): на шаге «Решение» — один человек, новая галочка снимает
 * прежнюю; на других — не больше data-max. «Сохранить шаблон» — POST настройки целиком; до него
 * — те же проверки, что у сервера: люди на всех шагах, сроки не повторяются, ближе к
 * мероприятию процент не меньше. Сохранение — с паролем того, кто сохраняет (sec#44): пустое
 * поле — до запроса, отказ (ERR-AUTH-017, бюджет — ERR-AUTH-006) — по коду ответа. Тексты —
 * data-msg-*; всё — textContent.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-deposit-settings]");
  if (!form) return;
  var msg = form.dataset;
  var list = form.querySelector("[data-tier-list]");
  var blank = form.querySelector("[data-tier-blank]");
  var add = form.querySelector("[data-tier-add]");
  var status = form.querySelector("[data-deposit-status]");
  var save = form.querySelector("button[type=submit]");
  var password = form.querySelector("[name=password]");
  var PASSWORD_REFUSALS = { "ERR-AUTH-017": msg.msgRefused, "ERR-AUTH-006": msg.msgBudget };
  var steps = Array.prototype.slice.call(form.querySelectorAll("[data-deposit-step]"));
  var maxTiers = Number(msg.maxTiers);

  function show(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  function rows() { return Array.prototype.slice.call(list.querySelectorAll("[data-tier]")); }

  function sync() { add.disabled = rows().length >= maxTiers; }

  function bind(row) {
    row.querySelector("[data-tier-delete]").addEventListener("click", function () {
      row.remove();
      show("");
      sync();
    });
  }

  rows().forEach(bind);
  sync();

  add.addEventListener("click", function () {
    if (rows().length >= maxTiers) return;
    var row = blank.content.firstElementChild.cloneNode(true);
    list.appendChild(row);
    bind(row);
    sync();
    show("");
    row.querySelector("[name=within_days]").focus();
  });

  function boxes(step) {
    return Array.prototype.slice.call(step.querySelectorAll("[data-step-person]"));
  }

  function picked(step) {
    return boxes(step).filter(function (box) { return box.checked; }).map(function (box) { return box.value; });
  }

  steps.forEach(function (step) {
    var max = Number(step.dataset.max);
    var limit = function () {
      var full = picked(step).length >= max;
      boxes(step).forEach(function (box) { box.disabled = !box.checked && full; });
    };
    step.addEventListener("change", function (event) {
      var box = event.target;
      if (max === 1 && box.checked) {
        boxes(step).forEach(function (other) {
          if (other !== box && other.checked) {
            other.checked = false;
            other.dispatchEvent(new Event("change", { bubbles: true }));
          }
        });
      }
      if (max > 1) limit();
    });
    if (max > 1) limit();
  });

  function stepIds(key) {
    var step = steps.filter(function (item) { return item.dataset.key === key; })[0];
    return step ? picked(step) : [];
  }

  /* Как у сервера (memo_deposit_config.DepositRefundTemplate): сроки не повторяются, ближе
   * к мероприятию процент не меньше. */
  function tiersInOrder(tiers) {
    var sorted = tiers.slice().sort(function (a, b) { return a.within_days - b.within_days; });
    for (var i = 1; i < sorted.length; i += 1) {
      if (sorted[i].within_days === sorted[i - 1].within_days) return false;
      if (sorted[i].percent > sorted[i - 1].percent) return false;
    }
    return sorted.every(function (tier) {
      return Number.isInteger(tier.within_days) && Number.isInteger(tier.percent) &&
        tier.within_days >= 0 && tier.percent >= 1 && tier.percent <= 100;
    });
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    var tiers = rows().map(function (row) {
      return {
        within_days: Number(row.querySelector("[name=within_days]").value),
        percent: Number(row.querySelector("[name=percent]").value)
      };
    });
    var data = {
      title: form.querySelector("[name=title]").value.trim(),
      body: form.querySelector("[name=body]").value.trim(),
      tiers: tiers,
      check_ids: stepIds("check"),
      decider_id: stepIds("decide")[0] || null,
      execute_ids: stepIds("execute")
    };
    if (!data.title || !data.body) { show(msg.msgFill); return; }
    if (!data.check_ids.length || !data.decider_id || !data.execute_ids.length) {
      show(msg.msgPeople);
      return;
    }
    if (!tiersInOrder(tiers)) { show(msg.msgTiers); return; }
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
      if (response.ok) {
        password.value = "";
        show(msg.msgSaved);
      } else if (PASSWORD_REFUSALS[envelope.code]) {
        password.value = "";
        password.focus();
        show(PASSWORD_REFUSALS[envelope.code]);
      } else {
        var detail = envelope.details && envelope.details[0];
        var reason = detail ? detail.reason : "";
        show({ fill: msg.msgFill, people: msg.msgPeople, tiers: msg.msgTiers }[reason] || msg.msgFailed);
      }
    } catch (error) {
      show(msg.msgFailed);
    }
    save.disabled = false;
  });
})();
