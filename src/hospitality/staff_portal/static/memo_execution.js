/* Денежная записка с порядком (spec 0117 §4–§5, #1883; templates/_memo_draft_files.html,
 * _memo_execution.html, _memo_dock.html, memos_execution_api.py). Грузится до static/memos.js.
 *   Черновик: отметка «Денежная записка» [data-memo-monetary] открывает [data-memo-payment]
 *     (data-msg-pick) — способ (радио payment_method) и порядок выбранного способа
 *     [data-payment-route]. memos.js берёт способ из window.NecturnMemoPayment: method() —
 *     null, пока не выбран; pickText — что сказать перед «Отправить…».
 *   Карточка: [data-execution-form] (data-kind: done|corrected|reopened|cancelled, data-step; поля
 *     number и reason) — окном подтверждения ({id}/execution); [data-execution-open] (data-target)
 *     открывает форму с причиной, [data-execution-close] прячет. Пустое поле — до запроса:
 *     data-msg-number, data-msg-reason карточки ([data-memo-card] — data-msg-*). Отказ сервера
 *     показывает само окно (static/memo_confirm.js).
 * Тексты — data-msg-*; всё — textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  function show(node, text) {
    if (!node) return;
    node.textContent = text || "";
    node.hidden = !text;
  }

  /* ---------- Черновик: «Как платить» ---------- */

  var payment = document.querySelector("[data-memo-payment]");
  if (payment) {
    var monetary = document.querySelector("[data-memo-monetary]");
    var chosen = function () { return payment.querySelector("[name=payment_method]:checked"); };
    var sync = function () {
      payment.hidden = !monetary.checked;
      var method = chosen();
      payment.querySelectorAll("[data-payment-route]").forEach(function (line) {
        line.hidden = !method || line.dataset.paymentRoute !== method.value;
      });
    };
    monetary.addEventListener("change", sync);
    payment.addEventListener("change", sync);
    sync();
    window.NecturnMemoPayment = {
      method: function () {
        var method = chosen();
        return method ? method.value : null;
      },
      pickText: payment.dataset.msgPick
    };
  }

  /* ---------- Карточка: отметки бухгалтерии ---------- */

  var card = document.querySelector("[data-memo-card]");
  if (!card) return;
  var cmsg = card.dataset;

  function field(form, name) { return form.querySelector("[name=" + name + "]"); }

  card.querySelectorAll("[data-execution-form]").forEach(function (form) {
    var status = form.querySelector("[data-execution-status]") || card.querySelector("[data-memo-status]");
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      show(status, "");
      var intent = { kind: form.dataset.kind, step_key: form.dataset.step };
      var number = field(form, "number");
      var reason = field(form, "reason");
      if (number) {
        intent.number = number.value.trim();
        if (!intent.number) { show(status, cmsg.msgNumberRequired); number.focus(); return; }
      }
      if (reason) {
        intent.reason = reason.value.trim();
        if (!intent.reason) { show(status, cmsg.msgReasonRequired); reason.focus(); return; }
      }
      var done = await window.NecturnMemoConfirm.run(cmsg.memoId + "/execution", intent);
      if (done) window.location.reload();
    });
  });

  card.querySelectorAll("[data-execution-open]").forEach(function (button) {
    button.addEventListener("click", function () {
      var form = document.getElementById(button.dataset.target);
      card.querySelectorAll("form[id][data-execution-form]").forEach(function (other) {
        other.hidden = other !== form;
      });
      card.querySelectorAll("[data-execution-open]").forEach(function (other) {
        other.setAttribute("aria-expanded", String(other.dataset.target === form.id));
      });
      form.scrollIntoView({ block: "center" });
      (field(form, "number") || field(form, "reason")).focus({ preventScroll: true });
    });
  });

  card.querySelectorAll("[data-execution-close]").forEach(function (button) {
    button.addEventListener("click", function () {
      var form = button.closest("form");
      form.hidden = true;
      card.querySelectorAll("[data-execution-open]").forEach(function (other) {
        if (other.dataset.target === form.id) other.setAttribute("aria-expanded", "false");
      });
    });
  });
})();
