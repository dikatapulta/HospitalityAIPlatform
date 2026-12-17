/* «Возврат депозита за банкет» (spec 0095 §3, §4, §8; PR 4а серии #1397; templates/memo_draft.html,
 * memo_card.html, memos_deposit_api.py, memos_actions_api.py). Грузится до static/memos.js.
 *   Черновик: шаблон с data-deposit в [data-template] показывает [data-deposit-fields] (даты,
 *     предоплата, расчёт, порядок шагов) и прячет [data-recipients-block] — получателей задаёт
 *     шаблон. Расчёт — POST data-calc-api по полям, строкой от сервера: функция расчёта одна
 *     (модуль). memos.js берёт поля из window.NecturnMemoDeposit: active(), fields() (null —
 *     поля не заполнены), fillText.
 *   Карточка ГМ: [data-memo-decide-form] (data-other — вариант с обязательным комментарием,
 *     data-msg-pick) — «Решить» окном подтверждения ({kind: "decide", decision, comment, revision} —
 *     revision из data-revision карточки);
 *     «Вопрос» — POST без него; «На переделку» и «Отказ» — окном подтверждения, с комментарием.
 * Тексты — data-msg-*; всё — textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  function show(node, text) {
    node.textContent = text || "";
    node.hidden = !text;
  }

  async function post(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
  }

  /* ---------- Черновик ---------- */

  var draft = document.querySelector("[data-memo-draft]");
  var block = draft && draft.querySelector("[data-deposit-fields]");
  if (block) {
    var template = draft.querySelector("[data-template]");
    var title = draft.querySelector("#memo-title");
    var recipients = draft.querySelector("[data-recipients-block]");
    var calc = block.querySelector("[data-deposit-calc]");
    var field = function (name) { return block.querySelector("[name=" + name + "]"); };
    var active = function () {
      var option = template.selectedOptions[0];
      return Boolean(option && option.hasAttribute("data-deposit"));
    };
    var sync = function () {
      var on = active();
      block.hidden = !on;
      if (recipients) recipients.hidden = on;
      if (on && !title.value.trim()) title.value = template.selectedOptions[0].textContent.trim();
    };
    /* Сумма — тенге с тиынами: «150 000,5» → «150000.5»; иначе null, как и пустые даты. */
    var fields = function () {
      var amount = field("prepayment").value.replace(/\s/g, "").replace(",", ".");
      var event = field("event_date").value;
      var cancel = field("cancel_date").value;
      if (!event || !cancel || !/^\d{1,12}(\.\d{1,2})?$/.test(amount) || Number(amount) <= 0) {
        return null;
      }
      return { event_date: event, cancel_date: cancel, prepayment: amount };
    };
    var timer = null;
    var recalc = function () {
      window.clearTimeout(timer);
      timer = window.setTimeout(async function () {
        var data = fields();
        if (!data) { calc.textContent = ""; return; }
        try {
          var response = await post(block.dataset.calcApi, data);
          calc.textContent = response.ok ? (await response.json()).line : "";
        } catch (error) {
          calc.textContent = "";
        }
      }, 300);
    };
    ["event_date", "cancel_date", "prepayment"].forEach(function (name) {
      field(name).addEventListener("input", recalc);
    });
    template.addEventListener("change", sync);
    sync();
    window.NecturnMemoDeposit = { active: active, fields: fields, fillText: block.dataset.msgFill };
  }

  /* ---------- Карточка: решение ГМ ---------- */

  var card = document.querySelector("[data-memo-card]");
  var form = card && card.querySelector("[data-memo-decide-form]");
  if (!form) return;
  var cmsg = card.dataset;
  var status = card.querySelector("[data-memo-status]");

  async function confirmed(intent) {
    intent.revision = Number(cmsg.revision); // показанная редакция (§5): изменили — отказ
    var done = await window.NecturnMemoConfirm.run(cmsg.memoId, intent);
    if (done) window.location.reload();
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    show(status, "");
    var act = event.submitter ? event.submitter.value : "decide";
    var comment = form.querySelector("textarea").value.trim();
    if (act === "decide") {
      var picked = form.querySelector("[name=decision]:checked");
      if (!picked) { show(status, form.dataset.msgPick); return; }
      if (picked.value === form.dataset.other && !comment) {
        show(status, cmsg.msgCommentRequired);
        return;
      }
      var intent = { kind: "decide", decision: picked.value };
      if (comment) intent.comment = comment;
      await confirmed(intent);
      return;
    }
    if (!comment) { show(status, cmsg.msgCommentRequired); return; }
    if (act !== "question") { await confirmed({ kind: act, comment: comment }); return; }
    try {
      var response = await post(cmsg.api + "/" + cmsg.memoId + "/question", { text: comment });
      if (response.ok) { window.location.reload(); return; }
      var data = null;
      try { data = await response.json(); } catch (error) { /* не конверт */ }
      var code = data && data.error ? data.error.code : "";
      show(status, code === "ERR-MEMO-002" ? cmsg.msgChanged : cmsg.msgFailed);
    } catch (error) {
      show(status, cmsg.msgFailed);
    }
  });
})();
