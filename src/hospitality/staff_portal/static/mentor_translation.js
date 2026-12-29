/* Вид «Перевод» «Наставника» (spec 0116 §4): «Перевод проверен» по подписанному листу и
 * «Снять отметку». Состояние — #translation-state (адрес действия, тексты ответов), его кладёт
 * сервер (staff_portal/mentor_translation.py). Действие несёт отпечаток пары со страницы
 * (data-digest): кодекс сменился, пока она была открыта, — 409, и отметка не встаёт.
 * Удалось — страница перезагружается: состояние статьи и сводку считает сервер.
 *
 * Тот же лист — у Welcome-тренинга (spec 0118 §8, staff_portal/welcome_manage_course.py): там
 * отмечают шаг, и поле тела с его ключом названо в состоянии (`key`).
 */
(function () {
  "use strict";

  var state = document.getElementById("translation-state");
  if (!state) return;
  var config = JSON.parse(state.textContent);
  var texts = config.texts;
  var key = config.key || "article_number";

  var print = document.getElementById("tr-print");
  if (print) print.addEventListener("click", function () { window.print(); });

  function errorText(status) {
    if (status === 409) return texts.changed;
    if (status === 422) return texts.fill;
    return texts.failed;
  }

  async function send(body) {
    try {
      var response = await fetch(config.endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      });
      return response.status;
    } catch (error) {
      return 0;
    }
  }

  function show(status, text) {
    if (!status) return;
    status.textContent = text;
    status.hidden = false;
  }

  document.querySelectorAll("form.tr-mark").forEach(function (form) {
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      var status = form.querySelector(".tr-status");
      var checkedOn = form.elements.checked_on.value;
      var title = form.elements.checker_title.value.trim();
      if (!checkedOn || !title) { show(status, texts.fill); return; }
      if (form.elements.checked_on.max && checkedOn > form.elements.checked_on.max) {
        show(status, texts.future);
        return;
      }
      var button = form.querySelector("button[type=submit]");
      button.disabled = true;
      var code = await send({
        [key]: form.dataset.article,
        pair_digest: form.dataset.digest,
        checked: true,
        checked_on: checkedOn,
        checker_title: title
      });
      if (code === 200) { window.location.reload(); return; }
      button.disabled = false;
      show(status, errorText(code));
    });
  });

  document.querySelectorAll(".tr-unmark").forEach(function (button) {
    button.addEventListener("click", async function () {
      button.disabled = true;
      var code = await send({
        [key]: button.dataset.article,
        pair_digest: button.dataset.digest,
        checked: false
      });
      if (code === 200) { window.location.reload(); return; }
      button.disabled = false;
      button.title = errorText(code);
    });
  });
})();
