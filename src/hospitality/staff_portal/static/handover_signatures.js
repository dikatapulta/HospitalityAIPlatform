/* Вкладка «Подписи» передачи смены (spec 0103 §6, #1564; templates/_handover_signatures.html).
 *
 * «Подписать» и «Принять с замечанием» — окно подтверждения действия под именем
 * (memo_confirm.js, window.NecturnMemoConfirm.run) с намерением
 * {kind: "sign", revision, remark}: сервер сверяет, что под подпись всё ещё та редакция,
 * которую человек видел. Подписано — перезагрузка вкладки. Тексты — data-msg-*, всё —
 * textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-handover-signatures]");
  if (!root || !window.NecturnMemoConfirm) return;

  root.querySelectorAll("[data-sign]").forEach(function (button) {
    button.addEventListener("click", async function () {
      var item = button.closest(".hs-awaiting-item");
      var error = item.querySelector("[data-sign-error]");
      var remark = "";
      if (button.hasAttribute("data-with-remark")) {
        var box = item.querySelector("[data-remark]");
        remark = box.value.trim();
        if (!remark) {
          error.textContent = root.dataset.msgRemark;
          error.hidden = false;
          box.focus();
          return;
        }
      }
      error.hidden = true;
      button.disabled = true;
      try {
        var done = await window.NecturnMemoConfirm.run(button.dataset.id, {
          kind: "sign",
          revision: Number(button.dataset.revision),
          remark: remark
        });
        if (done) window.location.reload();
      } finally {
        button.disabled = false;
      }
    });
  });
})();
