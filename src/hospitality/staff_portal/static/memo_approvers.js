/* «Шаблоны записок» — карточка «Кто утверждает записки» (spec 0095 §5.2, #1957;
 * templates/_memo_approvers.html, memos_approvers.py). Галочки с поиском — static/
 * memo_people_search.js, не больше data-max; «Сохранить» — POST списка целиком с паролем того, кто
 * сохраняет (sec#44): пустое поле — до запроса, отказ (ERR-AUTH-017, бюджет — ERR-AUTH-006) — по коду
 * ответа. Тексты — data-msg-*; всё — textContent.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-approvers]");
  if (!form) return;
  var msg = form.dataset;
  var status = form.querySelector("[data-approvers-status]");
  var none = form.querySelector("[data-approvers-none]");
  var password = form.querySelector("[name=password]");
  var save = form.querySelector("button[type=submit]");
  var PASSWORD_REFUSALS = { "ERR-AUTH-017": msg.msgRefused, "ERR-AUTH-006": msg.msgBudget };

  function show(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  function chosen() {
    return Array.prototype.map.call(
      form.querySelectorAll("[data-approver]:checked"), function (box) { return box.value; }
    );
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    var ids = chosen();
    if (ids.length > Number(msg.max)) { show(msg.msgMany); return; }
    if (!password.value) { show(msg.msgPassword); password.focus(); return; }
    save.disabled = true;
    show("");
    try {
      var response = await fetch(msg.api, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user_ids: ids, password: password.value })
      });
      var answer = null;
      try { answer = await response.json(); } catch (error) { /* не конверт */ }
      var envelope = (answer && answer.error) || {};
      var detail = (envelope.details && envelope.details[0]) || {};
      if (response.ok) {
        password.value = "";
        none.hidden = ids.length > 0;
        show(msg.msgSaved);
      } else if (PASSWORD_REFUSALS[envelope.code]) {
        password.value = "";
        password.focus();
        show(PASSWORD_REFUSALS[envelope.code]);
      } else {
        show(detail.reason === "people" ? msg.msgPeople : msg.msgFailed);
      }
    } catch (error) {
      show(msg.msgFailed);
    }
    save.disabled = false;
  });
})();
