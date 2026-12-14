/* Доработка записки о возврате депозита (spec 0095 §5, §8; PR 4б серии #1397;
 * templates/_memo_revision.html, memos_revision_api.py). Грузится до static/memos.js.
 *   «Изменить» / «Поручить доработку» — [data-revision-open] (data-target) открывает форму,
 *     [data-revision-close] прячет.
 *   Новая редакция — [data-revision-edit]: текст и три поля; расчёт — POST data-calc-api строкой
 *     от сервера (функция расчёта одна — модуль). Ничего не изменилось — data-msg-unchanged без
 *     запроса. Отправка — окном подтверждения (window.NecturnMemoConfirm.run с «{id}/revision»,
 *     {kind: "revise", base_revision, body, deposit}).
 *   Поручение — [data-revision-assign]: галочка [data-revision-person] ставит человека в конец
 *     цепочки [data-revision-chain] с полем «Что исправить — {имя}» (<template
 *     data-revision-step>), снятая — убирает; порядок цепочки — порядок выбора. POST
 *     {id}/revision/assign {steps: [{user_id, note}]} без подтверждения — не подпись.
 *   Примечание — [data-revision-note]: POST {id}/revision/note {text}.
 * «Пропустить» и «Забрать доработку» — [data-memo-post] static/memos.js. Тексты — data-msg-*;
 * всё — textContent и узлы DOM, разметки строкой нет.
 */
(function () {
  "use strict";

  var card = document.querySelector("[data-memo-card]");
  if (!card) return;
  var cmsg = card.dataset;

  function show(node, text) {
    if (!node) return;
    node.textContent = text || "";
    node.hidden = !text;
  }

  async function post(path, body) {
    return fetch(cmsg.api + "/" + cmsg.memoId + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
  }

  /* Ответ API: успех — страница заново; отказ — текст по коду конверта ошибки. */
  async function sent(response, status, reasons) {
    if (response.ok) { window.location.reload(); return; }
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    var envelope = (data && data.error) || {};
    var reason = envelope.details && envelope.details[0] ? envelope.details[0].reason : null;
    if (envelope.code === "ERR-PLATFORM-002" && reasons && reasons[reason]) {
      show(status, reasons[reason]);
    } else {
      show(status, envelope.code === "ERR-MEMO-002" ? cmsg.msgChanged : cmsg.msgFailed);
    }
  }

  var forms = {
    edit: card.querySelector("[data-revision-edit][hidden]"),
    assign: card.querySelector("[data-revision-assign]")
  };
  card.querySelectorAll("[data-revision-open]").forEach(function (button) {
    button.addEventListener("click", function () {
      Object.keys(forms).forEach(function (key) {
        if (forms[key]) forms[key].hidden = key !== button.dataset.target;
      });
    });
  });
  card.querySelectorAll("[data-revision-close]").forEach(function (button) {
    button.addEventListener("click", function () { button.closest("form").hidden = true; });
  });

  /* ---------- Новая редакция ---------- */

  card.querySelectorAll("[data-revision-edit]").forEach(function (form) {
    var status = form.querySelector("[data-revision-status]");
    var calc = form.querySelector("[data-revision-calc]");
    var field = function (name) { return form.querySelector("[name=" + name + "]"); };
    /* Сумма — тенге с тиынами: «150 000,5» → «150000.5»; иначе null, как и пустые даты. */
    var values = function () {
      var amount = field("prepayment").value.replace(/\s/g, "").replace(",", ".");
      var event = field("event_date").value;
      var cancel = field("cancel_date").value;
      var body = field("body").value.trim();
      if (!body || !event || !cancel || !/^\d{1,12}(\.\d{1,2})?$/.test(amount) || Number(amount) <= 0) {
        return null;
      }
      return { body: body, deposit: { event_date: event, cancel_date: cancel, prepayment: amount } };
    };
    var initial = values();
    var same = function (data) {
      return initial && data.body === initial.body &&
        data.deposit.event_date === initial.deposit.event_date &&
        data.deposit.cancel_date === initial.deposit.cancel_date &&
        Number(data.deposit.prepayment) === Number(initial.deposit.prepayment);
    };
    var timer = null;
    ["event_date", "cancel_date", "prepayment"].forEach(function (name) {
      field(name).addEventListener("input", function () {
        window.clearTimeout(timer);
        timer = window.setTimeout(async function () {
          var data = values();
          if (!data) { calc.textContent = ""; return; }
          try {
            var response = await fetch(form.dataset.calcApi, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(data.deposit)
            });
            calc.textContent = response.ok ? (await response.json()).line : "";
          } catch (error) {
            calc.textContent = "";
          }
        }, 300);
      });
    });
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      show(status, "");
      var data = values();
      if (!data) { show(status, form.dataset.msgFill); return; }
      if (same(data)) { show(status, form.dataset.msgUnchanged); return; }
      var intent = {
        kind: "revise",
        base_revision: Number(form.dataset.base),
        body: data.body,
        deposit: data.deposit
      };
      var done = await window.NecturnMemoConfirm.run(cmsg.memoId + "/revision", intent);
      if (done) window.location.reload();
    });
  });

  /* ---------- Поручить доработку ---------- */

  var assign = forms.assign;
  if (assign) {
    var amsg = assign.dataset;
    var chain = assign.querySelector("[data-revision-chain]");
    var blank = assign.querySelector("[data-revision-step]");
    var astatus = assign.querySelector("[data-revision-status]");
    var stepOf = function (id) { return chain.querySelector("[data-user-id='" + id + "']"); };
    var add = function (box) {
      var item = blank.content.firstElementChild.cloneNode(true);
      item.dataset.userId = box.value;
      item.querySelector("[data-step-name]").textContent = amsg.noteLabel.replace("{name}", box.dataset.name);
      item.querySelector("[data-step-remove]").addEventListener("click", function () {
        box.checked = false;
        item.remove();
      });
      chain.append(item);
      item.querySelector("textarea").focus();
    };
    assign.addEventListener("change", function (event) {
      var box = event.target;
      if (!box.matches("[data-revision-person]")) return;
      show(astatus, "");
      if (!box.checked) {
        var item = stepOf(box.value);
        if (item) item.remove();
        return;
      }
      if (chain.children.length >= Number(amsg.max)) { box.checked = false; return; }
      add(box);
    });
    assign.addEventListener("submit", async function (event) {
      event.preventDefault();
      show(astatus, "");
      var steps = Array.prototype.map.call(chain.children, function (item) {
        return { user_id: item.dataset.userId, note: item.querySelector("textarea").value.trim() };
      });
      if (!steps.length) { show(astatus, amsg.msgPick); return; }
      if (steps.some(function (step) { return !step.note; })) { show(astatus, amsg.msgNotes); return; }
      try {
        await sent(await post("/revision/assign", { steps: steps }), astatus, { not_a_member: amsg.msgMembers });
      } catch (error) {
        show(astatus, cmsg.msgFailed);
      }
    });
  }

  /* ---------- Примечание ---------- */

  var note = card.querySelector("[data-revision-note]");
  if (note) {
    var nstatus = note.querySelector("[data-revision-status]");
    note.addEventListener("submit", async function (event) {
      event.preventDefault();
      show(nstatus, "");
      var text = note.querySelector("textarea").value.trim();
      if (!text) { show(nstatus, note.dataset.msgNoteEmpty); return; }
      try {
        await sent(await post("/revision/note", { text: text }), nstatus);
      } catch (error) {
        show(nstatus, cmsg.msgFailed);
      }
    });
  }
})();
