/* Банкет (spec 0117 §6, #1897; memos_banquet_api.py): форма «Новый банкет»
 * (templates/memo_banquet_new.html), «Изменить» и «Отменить мероприятие» (memo_banquet_event.html) и
 * «Стандарты банкетов» (memo_banquets.html).
 *   Форма: гости или сумма изменились — POST {api}/calc, строки расчёта присылает сервер: функция
 *     расчёта одна, в модуле. «Создать три записки» — POST {api} → правка первого черновика;
 *     data-base — от чего доля в стандарте: сменился — отказ base_changed, а не чужое число.
 *     С data-event («{id записки}/banquet») та же форма изменяет мероприятие: окно подтверждения
 *     (static/memo_confirm.js), намерение change; отмена — своя форма [data-banquet-cancel].
 *   Стандарты: «Отправить на утверждение» — POST {api} с числами вида; «Утвердить» — окном
 *     подтверждения (static/memo_confirm.js, адрес banquets/standards/{id}).
 * Числа — с пробелами и запятой, как их пишут: «12 000,50». Тексты — data-msg-*; всё —
 * textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  function show(node, text) {
    node.textContent = text || "";
    node.hidden = !text;
  }

  /* «1 000 000,5» → «1000000.5»; не число или ноль — null. */
  function decimal(value, digits) {
    var plain = value.replace(/\s/g, "").replace(",", ".");
    var right = new RegExp("^\\d{1," + digits + "}(\\.\\d{1,2})?$").test(plain);
    return right && Number(plain) > 0 ? plain : null;
  }

  function whole(input) {
    var plain = input.value.replace(/\s/g, "");
    var number = /^\d{1,6}$/.test(plain) ? Number(plain) : 0;
    return number > 0 && number <= Number(input.dataset.max) ? number : null;
  }

  async function post(url, body) {
    var response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    var envelope = (data && data.error) || {};
    var detail = (envelope.details && envelope.details[0]) || {};
    return { ok: response.ok, data: data, code: envelope.code, reason: detail.reason };
  }

  /* «Изменить» или «Отменить мероприятие»: отказ говорит само окно, закрыли его — ничего не было. */
  async function closeEvent(path, intent) {
    var done = await window.NecturnMemoConfirm.run(path, intent);
    if (done) window.location.assign(done.href);
  }

  function setUpCancel(form) {
    var status = form.querySelector("[data-banquet-status]");
    var button = form.querySelector("button[type=submit]");
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      var reason = form.querySelector("[name=reason]").value.trim();
      show(status, reason ? "" : form.dataset.msgReason);
      if (!reason) return;
      button.disabled = true;
      await closeEvent(form.dataset.event, { kind: "cancel", reason: reason });
      button.disabled = false;
    });
  }

  /* ---------- «Новый банкет» ---------- */

  function setUpNew(form) {
    var msg = form.dataset;
    var status = form.querySelector("[data-banquet-status]");
    var box = form.querySelector("[data-banquet-calc]");
    var create = form.querySelector("button[type=submit]");
    var field = function (name) { return form.querySelector("[name=" + name + "]"); };
    var timer = null;
    var asked = 0;

    function draw(kinds) {
      box.textContent = "";
      if (!kinds.length) {
        var hint = document.createElement("p");
        hint.className = "hint";
        hint.textContent = box.dataset.hint;
        box.appendChild(hint);
        return;
      }
      kinds.forEach(function (kind) {
        var name = document.createElement("h3");
        var list = document.createElement("dl");
        name.textContent = kind.name;
        list.className = "memo-deposit";
        kind.rows.forEach(function (row) {
          var label = document.createElement("dt");
          var value = document.createElement("dd");
          label.textContent = row[0];
          value.textContent = row[1];
          list.append(label, value);
        });
        box.append(name, list);
      });
    }

    async function recalc() {
      var mine = ++asked;
      var guests = whole(field("guests"));
      var found = null;
      if (guests) {
        try {
          found = await post(msg.api + "/calc", { guests: guests, amount: decimal(field("amount").value, 12) });
        } catch (error) { /* связи нет — расчёта тоже */ }
      }
      if (mine === asked) draw(found && found.ok ? found.data.kinds : []);
    }

    ["guests", "amount"].forEach(function (name) {
      field(name).addEventListener("input", function () {
        window.clearTimeout(timer);
        timer = window.setTimeout(recalc, 300);
      });
    });
    recalc(); // «Назад» в браузере возвращает форму заполненной

    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      var method = form.querySelector("[name=supply_method]:checked");
      var data = {
        title: field("title").value.trim(),
        day: field("day").value,
        start: field("start").value,
        hall: field("hall").value.trim(),
        guests: whole(field("guests")),
        amount: decimal(field("amount").value, 12),
        amount_base: msg.base,
        supply_method: method ? method.value : ""
      };
      if (Object.keys(data).some(function (key) { return !data[key]; })) {
        show(status, msg.msgFill);
        return;
      }
      create.disabled = true;
      show(status, "");
      if (msg.event) {
        await closeEvent(msg.event, { kind: "change", event: data });
        create.disabled = false;
        return;
      }
      try {
        var done = await post(msg.api, data);
        if (done.ok) { window.location.assign(done.data.href); return; }
        var changed = done.reason === "base_changed" || done.reason === "standard_required";
        show(status, changed ? msg.msgStandard : msg.msgFailed);
      } catch (error) {
        show(status, msg.msgFailed);
      }
      create.disabled = false;
    });
  }

  /* ---------- «Стандарты банкетов» ---------- */

  function rulesOf(form) {
    var rules = { kind: form.dataset.kind };
    var complete = true;
    form.querySelectorAll("[name^=norm-]").forEach(function (input) {
      var name = input.name.slice("norm-".length);
      var norm = whole(input);
      var rate = decimal(form.querySelector("[name=rate-" + name + "]").value, 8);
      complete = complete && Boolean(norm && rate);
      rules[name] = { guests_per_person: norm, rate: rate };
    });
    var percent = form.querySelector("[name=percent]");
    if (percent) {
      rules.percent = decimal(percent.value, 3);
      rules.base = form.querySelector("[name=base]:checked").value;
      complete = Boolean(rules.percent) && Number(rules.percent) <= 100;
    }
    return complete ? rules : null;
  }

  function setUpStandards(root) {
    var msg = root.dataset;
    root.querySelectorAll("[data-standard-form]").forEach(function (form) {
      var status = form.querySelector("[data-standard-status]");
      var button = form.querySelector("button[type=submit]");
      form.addEventListener("submit", async function (event) {
        event.preventDefault();
        var rules = rulesOf(form);
        if (!rules) { show(status, msg.msgFill); return; }
        button.disabled = true;
        show(status, "");
        try {
          var done = await post(msg.api, { rules: rules });
          if (done.ok) { window.location.reload(); return; }
          if (done.reason === "unchanged") show(status, msg.msgUnchanged);
          else show(status, done.code === "ERR-MEMO-002" ? msg.msgChanged : msg.msgFailed);
        } catch (error) {
          show(status, msg.msgFailed);
        }
        button.disabled = false;
      });
    });
    root.querySelectorAll("[data-standard-approve]").forEach(function (button) {
      button.addEventListener("click", async function () {
        button.disabled = true;
        var path = "banquets/standards/" + button.dataset.id;
        var done = await window.NecturnMemoConfirm.run(path, { kind: "approve" });
        if (done) { window.location.reload(); return; }
        button.disabled = false;
      });
    });
  }

  document.querySelectorAll("[data-banquet-new]").forEach(setUpNew);
  document.querySelectorAll("[data-banquet-cancel]").forEach(setUpCancel);
  document.querySelectorAll("[data-banquet-standards]").forEach(setUpStandards);
})();
