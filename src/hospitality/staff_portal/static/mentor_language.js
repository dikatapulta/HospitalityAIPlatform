/* «Русский · Қазақша» — язык занятия «Наставника» (spec 0116 §5; #1619).
 *
 * Разметка — #mentor-language (templates/_mentor_tabs.html), действие — POST …/mentor/language
 * (staff_portal/mentor_language_api.py). Выбор запоминает сервер, страница перечитывается целиком:
 * слова, правило и статьи «Кодекса» на другом языке собирает он. Пока наставник пишет, язык не
 * меняется — перезагрузка оборвала бы ответ.
 */
(function () {
  "use strict";

  var box = document.getElementById("mentor-language");
  if (!box) return;
  var hint = document.getElementById("mentor-language-hint");
  var buttons = Array.prototype.slice.call(box.querySelectorAll("[data-language]"));

  function lock(value) {
    buttons.forEach(function (button) { button.disabled = value; });
  }

  async function choose(button) {
    if (button.getAttribute("aria-pressed") === "true") return;
    if (window.MentorChat && window.MentorChat.isBusy()) return;
    lock(true);
    try {
      var response = await fetch(box.dataset.endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ language: button.dataset.language })
      });
      /* 401 — сессия истекла: страница уведёт на вход. */
      if (response.ok || response.status === 401) { window.location.reload(); return; }
    } catch (error) { /* нет связи — та же строка */ }
    lock(false);
    hint.textContent = box.dataset.failed;
  }

  buttons.forEach(function (button) {
    button.addEventListener("click", function () { choose(button); });
  });
})();
