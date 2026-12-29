/* «Разделы отеля» (spec 0087 §6): один POST по CSRF-контракту (Content-Type:
 * application/json + Origin от fetch). «Показывать все разделы» прячет список и шлёт
 * null — набора нет; иначе уходит набор целиком: отмеченные галочки, несъёмные (disabled)
 * тоже. Успех — перезагрузка с ?saved=1 (канон floors.js): меню слева сразу новое. Отказ —
 * текст по коду конверта (образец — MESSAGES в floors.js): по-русски сервер пишет только
 * ERR-PLATFORM-013 («Нельзя скрыть …»), остальные коды — свой текст или общий; только textContent.
 * Блок «ИИ-помощники» (spec 0094 §2) — свой POST: все галочки целиком, итог — тот же.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-hotel-sections]");
  if (!form) return;
  var helpers = document.querySelector("[data-ai-helpers]");
  var showAll = form.querySelector("[data-show-all]");
  var list = form.querySelector("[data-section-list]");
  var failed = form.querySelector("[data-sections-error]");
  var done = document.querySelector("[data-sections-done]");
  var saveButton = form.querySelector("button[type=submit]");
  var FAILED = form.dataset.failed;
  /* Сессия суперадмина живёт час: «Сохранить» после неё — ERR-AUTH-002 с английским текстом. */
  var MESSAGES = {
    "ERR-AUTH-002": "Сессия истекла — войдите заново.",
    "ERR-AUTH-003": "Это может только суперадмин — войдите его учётной записью.",
    "ERR-PLATFORM-005": "У отеля ещё нет настроек — сначала закончите его подключение."
  };

  function refusal(data) {
    var error = (data && data.error) || {};
    if (error.code === "ERR-PLATFORM-013" && error.message) return error.message;
    return MESSAGES[error.code] || FAILED;
  }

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

  /* Один POST; успех — перезагрузка с ?saved=1, отказ — текст в `report`. */
  async function post(endpoint, body, button, report) {
    button.disabled = true;
    report("");
    if (done) done.hidden = true;
    try {
      var response = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (response.ok) {
        window.location.href = window.location.pathname + "?saved=1";
        return;
      }
      var data = null;
      try { data = await response.json(); } catch (error) { /* не JSON */ }
      report(refusal(data));
    } catch (error) {
      report(FAILED);
    }
    button.disabled = false;
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    post(form.dataset.endpoint, { sections: chosen() }, saveButton, show);
  });

  if (!helpers) return;
  var helpersError = helpers.querySelector("[data-ai-helpers-error]");
  helpers.addEventListener("submit", function (event) {
    event.preventDefault();
    post(helpers.dataset.endpoint, {
      staff_help: helpers.querySelector("input[name=staff_help]").checked,
      memo_format: helpers.querySelector("input[name=memo_format]").checked,
      reviews: helpers.querySelector("input[name=reviews]").checked,
    }, helpers.querySelector("button[type=submit]"), function (text) {
      helpersError.textContent = text;
      helpersError.hidden = !text;
    });
  });
})();
