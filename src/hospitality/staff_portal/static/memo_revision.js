/* Доработка записки (spec 0095 §5, §5.2, §8; #1397, #1957; templates/_memo_revision.html,
 * _memo_rework.html, _memo_dock.html, memos_revision_api.py). Грузится до static/memos.js.
 *   «Изменить» — [data-revision-open] показывает форму, [data-revision-close] прячет.
 *   Новая редакция — [data-revision-edit]: заголовок (нет поля — не меняется), текст, файлы
 *     (window.NecturnMemoRevisionFiles, static/memo_revision_files.js), у «Возврата депозита» три поля
 *     [data-revision-deposit]; расчёт — POST data-calc-api строкой от сервера (функция расчёта одна —
 *     модуль). Ничего не изменилось — data-msg-unchanged без запроса. Отправка — окном подтверждения
 *     (window.NecturnMemoConfirm.run с «{id}/revision», {kind: "revise", base_revision, body, title?,
 *     attachment_ids?, deposit?}).
 *   «На доработку» — [data-rework-open] открывает окно [data-rework]; в нём [data-revision-assign]:
 *     галочка [data-revision-person] ставит человека в конец цепочки [data-revision-chain] с полем
 *     «Что исправить» (<template data-revision-step>), снятая — убирает; порядок цепочки — порядок
 *     выбора. Комментарий, уже набранный в панели, переезжает первому. POST {id}/revision/assign
 *     {steps: [{user_id, note}]} без подтверждения — не подпись.
 *   Примечание — [data-revision-note]: POST {id}/revision/note {text}.
 *   «Подтвердить» утверждающего — [data-revision-approve]: окно подтверждения с
 *     «{id}/revision/approval», {kind: "approve_revision", revision: data-revision}.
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

  /* ---------- Новая редакция ---------- */

  var editForm = card.querySelector("[data-revision-edit]");
  var openButton = card.querySelector("[data-revision-open]");
  if (openButton) {
    openButton.addEventListener("click", function () {
      editForm.hidden = false;
      openButton.hidden = true;
      editForm.scrollIntoView({ block: "nearest" });
    });
    editForm.querySelector("[data-revision-close]").addEventListener("click", function () {
      editForm.hidden = true;
      openButton.hidden = false;
    });
  }

  if (editForm) {
    var status = editForm.querySelector("[data-revision-status]");
    var depositBox = editForm.querySelector("[data-revision-deposit]");
    var files = window.NecturnMemoRevisionFiles || null;
    var field = function (name) { return editForm.querySelector("[name=" + name + "]"); };
    /* Поля возврата: сумма — тенге с тиынами, «150 000,5» → «150000.5»; не заполнено — null. */
    var depositFields = function () {
      var amount = field("prepayment").value.replace(/\s/g, "").replace(",", ".");
      var event = field("event_date").value;
      var cancel = field("cancel_date").value;
      if (!event || !cancel || !/^\d{1,12}(\.\d{1,2})?$/.test(amount) || Number(amount) <= 0) return null;
      return { event_date: event, cancel_date: cancel, prepayment: amount };
    };
    /* Правка целиком; что-то не заполнено — null. Чего в форме нет, того нет и в запросе. */
    var values = function () {
      var data = { body: field("body").value.trim() };
      if (field("title")) data.title = field("title").value.trim();
      if (!data.body || data.title === "") return null;
      if (depositBox) {
        data.deposit = depositFields();
        if (!data.deposit) return null;
      }
      if (files) data.attachment_ids = files.ids();
      return data;
    };
    /* «150000» и «150000.00» — одна сумма: сравнивается числом. */
    var fingerprint = function (data) {
      var deposit = data.deposit && [data.deposit.event_date, data.deposit.cancel_date, Number(data.deposit.prepayment)];
      return JSON.stringify([data.title, data.body, deposit, data.attachment_ids]);
    };
    /* Файл, приложенный до перезагрузки страницы, — уже правка: прежние — только не приложенные. */
    var initial = values();
    if (initial && files) {
      initial.attachment_ids = Array.prototype.map.call(
        editForm.querySelectorAll("[data-file]:not([data-staged])"),
        function (row) { return row.dataset.id; }
      );
    }

    if (depositBox) {
      var calc = depositBox.querySelector("[data-revision-calc]");
      var timer = null;
      depositBox.addEventListener("input", function () {
        window.clearTimeout(timer);
        timer = window.setTimeout(async function () {
          var fields = depositFields();
          if (!fields) { calc.textContent = ""; return; }
          try {
            var response = await fetch(depositBox.dataset.calcApi, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(fields)
            });
            calc.textContent = response.ok ? (await response.json()).line : "";
          } catch (error) {
            calc.textContent = "";
          }
        }, 300);
      });
    }

    editForm.addEventListener("submit", async function (event) {
      event.preventDefault();
      show(status, "");
      var data = values();
      var wait = files ? files.hold() : "";
      if (!data) { show(status, editForm.dataset.msgFill); return; }
      if (wait) { show(status, wait); return; }
      if (initial && fingerprint(data) === fingerprint(initial)) {
        show(status, editForm.dataset.msgUnchanged);
        return;
      }
      var intent = Object.assign({ kind: "revise", base_revision: Number(editForm.dataset.base) }, data);
      if (await window.NecturnMemoConfirm.run(cmsg.memoId + "/revision", intent)) window.location.reload();
    });
  }

  /* ---------- «Подтвердить» утверждающего ---------- */

  var approve = card.querySelector("[data-revision-approve]");
  if (approve) {
    approve.addEventListener("click", async function () {
      var intent = { kind: "approve_revision", revision: Number(approve.dataset.revision) };
      if (await window.NecturnMemoConfirm.run(cmsg.memoId + "/revision/approval", intent)) window.location.reload();
    });
  }

  /* ---------- Окно «На доработку» ---------- */

  var rework = document.querySelector("[data-rework]");
  if (rework) {
    var assign = rework.querySelector("[data-revision-assign]");
    var amsg = assign.dataset;
    var chain = assign.querySelector("[data-revision-chain]");
    var blank = assign.querySelector("[data-revision-step]");
    var astatus = assign.querySelector("[data-revision-status]");
    var send = assign.querySelector("button[type=submit]");
    var comment = card.querySelector(".memo-dock textarea[name=comment]");
    var reasons = { not_a_member: amsg.msgMembers, author_revises: amsg.msgAuthor };
    card.querySelector("[data-rework-open]").addEventListener("click", function () { rework.showModal(); });
    rework.querySelector("[data-rework-close]").addEventListener("click", function () { rework.close(); });

    var add = function (box) {
      var item = blank.content.firstElementChild.cloneNode(true);
      var text = item.querySelector("textarea");
      item.dataset.userId = box.value;
      item.querySelector("[data-step-name]").textContent = box.dataset.name;
      item.querySelector("[data-step-remove]").addEventListener("click", function () {
        box.checked = false;
        item.remove();
      });
      if (!chain.children.length && comment) text.value = comment.value.trim();
      chain.append(item);
      text.focus();
    };
    assign.addEventListener("change", function (event) {
      var box = event.target;
      if (!box.matches("[data-revision-person]")) return;
      show(astatus, "");
      if (!box.checked) {
        var item = chain.querySelector("[data-user-id='" + box.value + "']");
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
      send.disabled = true;
      try {
        await sent(await post("/revision/assign", { steps: steps }), astatus, reasons);
      } catch (error) {
        show(astatus, cmsg.msgFailed);
      }
      send.disabled = false;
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
