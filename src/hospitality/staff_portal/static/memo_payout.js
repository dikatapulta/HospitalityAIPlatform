/* Записка о выплате в черновике (spec 0117 §9, #1894; templates/memo_draft.html,
 * memos_payout_draft.py). Грузится после static/memo_deposit.js и до static/memos.js.
 *   Шаблон с data-payout в [data-template] показывает [data-payout-fields] с порядком подписи этого
 *   шаблона ([data-payout-route] — ключ) и прячет то, чего у выплаты нет: получателей
 *   [data-recipients-block], «На ознакомление» [data-ack-block] и «Оформить» [data-memo-format]; отметку
 *   «Денежная записка» прячет memo_attachments.js. Заголовок — из порядка и не правится; выбрали другой
 *   шаблон — возвращается свой. memos.js узнаёт о выплате из window.NecturnMemoPayout.active().
 * Не пускает лишнее сервер (modules/memos/payout_route.py) — здесь только показ.
 */
(function () {
  "use strict";

  var draft = document.querySelector("[data-memo-draft]");
  var block = draft && draft.querySelector("[data-payout-fields]");
  if (!block) return;
  var template = draft.querySelector("[data-template]");
  var title = draft.querySelector("#memo-title");
  var typed = null; // заголовок автора, пока на его месте — заголовок порядка

  function active() {
    var option = template.selectedOptions[0];
    return Boolean(option && option.hasAttribute("data-payout"));
  }

  function hide(selector, hidden) {
    var node = draft.querySelector(selector);
    if (node) node.hidden = hidden;
  }

  function sync() {
    var on = active();
    var deposit = window.NecturnMemoDeposit;
    block.hidden = !on;
    block.querySelectorAll("[data-payout-route]").forEach(function (line) {
      line.hidden = line.dataset.payoutRoute !== template.value;
    });
    hide("[data-recipients-block]", on || Boolean(deposit && deposit.active()));
    hide("[data-ack-block]", on);
    hide("[data-memo-format]", on);
    if (on) {
      var name = template.selectedOptions[0].textContent.trim();
      if (typed === null) typed = title.value.trim() === name ? "" : title.value;
      title.value = name;
    } else if (typed !== null) {
      title.value = typed;
      typed = null;
    }
    title.readOnly = on;
  }

  template.addEventListener("change", sync);
  window.NecturnMemoPayout = { active: active };
  sync();
})();
