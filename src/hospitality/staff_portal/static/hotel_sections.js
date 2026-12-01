/* «Разделы отеля» (spec 0087 §6): один POST по CSRF-контракту (Content-Type:
 * application/json + Origin от fetch). «Показывать все разделы» прячет список и шлёт
 * null — набора нет; иначе уходит набор целиком: отмеченные галочки, несъёмные (disabled)
 * тоже. Успех — перезагрузка с ?saved=1 (канон floors.js): меню слева сразу новое. Отказ —
 * `message` конверта сервера («Нельзя скрыть …»), его нет — общий; только textContent.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-hotel-sections]");
  if (!form) return;
  var showAll = form.querySelector("[data-show-all]");
  var list = form.querySelector("[data-section-list]");
  var failed = form.querySelector("[data-sections-error]");
  var done = document.querySelector("[data-sections-done]");
  var saveButton = form.querySelector("button[type=submit]");
  var FAILED = form.dataset.failed;

  function show(text) {
    failed.textContent = text;
    failed.hidden = !text;
  }

  function chosen() {
    if (showAll.checked) return null;
    return Array.from(form.querySelectorAll("input[name=section]:checked")).map(function (box) {
      return box.value;
    });
  }

  // «Назад» браузера возвращает галочку, а не hidden списка.
  function sync() { list.hidden = showAll.checked; }
  sync();

  form.addEventListener("change", function () {
    sync();
    show("");
    if (done) done.hidden = true;
  });

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    saveButton.disabled = true;
    show("");
    if (done) done.hidden = true;
    try {
      var response = await fetch(form.dataset.endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sections: chosen() }),
      });
      if (response.ok) {
        window.location.href = window.location.pathname + "?saved=1";
        return;
      }
      var data = null;
      try { data = await response.json(); } catch (error) { /* не JSON */ }
      show((data && data.error && data.error.message) || FAILED);
    } catch (error) {
      show(FAILED);
    }
    saveButton.disabled = false;
  });
})();
