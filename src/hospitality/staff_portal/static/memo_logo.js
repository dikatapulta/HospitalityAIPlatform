/* «Логотип для печати» (spec 0077 §5.1): загрузить, заменить, убрать — канон chat_look.js.
 * Файл уходит multipart/form-data, Origin браузер добавляет сам; «Убрать» — JSON по
 * CSRF-контракту. Удалось — страница перезагружается и показывает новый логотип. Отказ —
 * `message` конверта сервера или общий текст шаблона; только textContent.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-memo-logo]");
  if (!root) return;
  var input = root.querySelector("[data-logo-input]");
  var pick = root.querySelector("[data-logo-pick]");
  var remove = root.querySelector("[data-logo-remove]");
  var failed = root.querySelector("[data-logo-error]");

  async function send(path, options) {
    pick.disabled = true;
    if (remove) remove.disabled = true;
    failed.hidden = true;
    var problem = root.dataset.failed;
    try {
      var response = await fetch(root.dataset.api + path, options);
      if (response.ok) { window.location.reload(); return; }
      var data = await response.json();
      /* Отказ узла файлов — по-русски; прочий конверт — английский, его заменяет общий. */
      if (data.error && data.error.code.indexOf("ERR-FILES-") === 0) problem = data.error.message;
    } catch (error) { /* сеть или не JSON — общий текст */ }
    failed.textContent = problem;
    failed.hidden = false;
    pick.disabled = false;
    if (remove) remove.disabled = false;
  }

  pick.addEventListener("click", function () { input.click(); });

  input.addEventListener("change", function () {
    var file = input.files && input.files[0];
    if (!file) return;
    var body = new FormData();
    body.append("logo", file, file.name);
    input.value = "";
    send("", { method: "POST", body: body });
  });

  if (remove) {
    remove.addEventListener("click", function () {
      send("/remove", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
    });
  }
})();
