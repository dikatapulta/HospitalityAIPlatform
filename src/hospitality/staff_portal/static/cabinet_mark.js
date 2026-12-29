/* «Знак отеля в кабинете» (spec 0115 §5): загрузить, заменить, убрать, фон и подпись — канон
 * memo_logo.js; под ней «Фон кабинета на телефоне» (§8). Файл уходит multipart/form-data, Origin
 * браузер добавляет сам; остальное — JSON по CSRF-контракту. Удалось — страница перезагружается
 * и показывает новый вид. Отказ — `message` узла файлов или общий текст шаблона; только textContent.
 */
(function () {
  "use strict";

  /* Отправка карточки `root`: адрес — data-api, ошибка — её [data-mark-error]. */
  function sender(root) {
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

    return { send: send, sendJson: sendJson };
  }

  var mark = document.querySelector("[data-cabinet-mark]");
  if (mark) {
    var card = sender(mark);
    var input = mark.querySelector("[data-mark-input]");
    var settings = mark.querySelector("[data-mark-settings]");
    var remove = mark.querySelector("[data-mark-remove]");

    mark.querySelector("[data-mark-pick]").addEventListener("click", function () { input.click(); });

    input.addEventListener("change", function () {
      var file = input.files && input.files[0];
      if (!file) return;
      var body = new FormData();
      body.append("sign", file, file.name);
      input.value = "";
      card.send("/sign", { method: "POST", body: body });
    });

    if (remove) remove.addEventListener("click", function () { card.sendJson("/remove", {}); });

    settings.addEventListener("submit", function (event) {
      event.preventDefault();
      card.sendJson("", {
        background: settings.elements.background.value,
        app_name: settings.elements.app_name.value,
      });
    });
  }

  var phone = document.querySelector("[data-phone-background-form]");
  if (phone) {
    var form = sender(phone);
    phone.addEventListener("submit", function (event) {
      event.preventDefault();
      form.sendJson("", { background: phone.elements.background.value });
    });
  }
})();
