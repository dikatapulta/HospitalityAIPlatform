/* «Знак отеля в кабинете» (spec 0115 §5): загрузить, заменить, убрать, фон и подпись — канон
 * memo_logo.js. Файл уходит multipart/form-data, Origin браузер добавляет сам; остальное —
 * JSON по CSRF-контракту. Удалось — страница перезагружается и показывает новый знак. Отказ —
 * `message` узла файлов или общий текст шаблона; только textContent.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-cabinet-mark]");
  if (!root) return;
  var input = root.querySelector("[data-mark-input]");
  var settings = root.querySelector("[data-mark-settings]");
  var remove = root.querySelector("[data-mark-remove]");
  var failed = root.querySelector("[data-mark-error]");
  var buttons = root.querySelectorAll("button");

  function lock(locked) {
    buttons.forEach(function (button) { button.disabled = locked; });
  }

  async function send(path, options) {
    lock(true);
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
    lock(false);
  }

  function sendJson(path, body) {
    send(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  root.querySelector("[data-mark-pick]").addEventListener("click", function () { input.click(); });

  input.addEventListener("change", function () {
    var file = input.files && input.files[0];
    if (!file) return;
    var body = new FormData();
    body.append("sign", file, file.name);
    input.value = "";
    send("/sign", { method: "POST", body: body });
  });

  if (remove) remove.addEventListener("click", function () { sendJson("/remove", {}); });

  settings.addEventListener("submit", function (event) {
    event.preventDefault();
    sendJson("", {
      background: settings.elements.background.value,
      app_name: settings.elements.app_name.value,
    });
  });
})();
