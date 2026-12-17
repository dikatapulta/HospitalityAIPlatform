/* Плашка «Гостю не ушло сообщение» (spec 0102 §4.2, #1571; layout.html,
 * guest_undelivered_api.py). «Сообщили гостю» — POST resolve и плашка уходит; `ok: false` —
 * её уже сняли из другого входа: тоже уходит. Сбой — текст data-msg-failed, кнопка остаётся.
 * Всё — textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-guest-undelivered]");
  if (!root) return;

  root.querySelectorAll("[data-guest-undelivered-item]").forEach(function (item) {
    var button = item.querySelector("[data-guest-undelivered-resolve]");
    var status = item.querySelector("[data-guest-undelivered-status]");

    button.addEventListener("click", async function () {
      button.disabled = true;
      try {
        var response = await fetch(item.dataset.resolveUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}"
        });
        if (!response.ok) throw new Error(String(response.status));
        item.remove();
      } catch (error) {
        status.textContent = root.dataset.msgFailed;
        status.hidden = false;
        button.disabled = false;
      }
    });
  });
})();
