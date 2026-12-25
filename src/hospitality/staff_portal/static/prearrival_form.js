/* Карточка «Анкета до заезда» (spec 0104 §5; templates/prearrival_form.html,
 * prearrival_forms_api.py).
 *
 * Ванильный JS без сборки (ADR-014). «Показать данные» — POST {endpoint}/{invite}/document:
 * ответ несёт поля и хэш показанного, значения ставит textContent. Хэш идёт в «Не совпадает —
 * удалить» и в окно подтверждения «Сверено и внесено» (window.NecturnMemoConfirm из
 * memo_confirm.js): гость отправил анкету заново — сервер откажет, и её смотрят ещё раз.
 * Уходя со страницы, данные снимаются с неё: «назад» браузера не покажет их без новой строки
 * журнала. Тексты — data-msg-*; каждый POST — application/json (CSRF-контракт router.py).
 */
(function () {
  "use strict";

  var card = document.querySelector("[data-form-card]");
  if (!card) return;
  var msg = card.dataset;
  var base = msg.endpoint + "/" + msg.inviteId;
  var status = card.querySelector("[data-form-status]");
  var closedBox = card.querySelector("[data-form-closed-document]");
  var openBox = card.querySelector("[data-form-document]");
  var shownSha256 = null;

  var MESSAGES = {
    "ERR-AUTH-002": msg.msgSession,
    "ERR-FILES-005": msg.msgUnreadable,
    "ERR-PREARRIVAL-011": msg.msgFormClosed,
    "ERR-PREARRIVAL-012": msg.msgFormChanged
  };

  function show(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  /* Ответ сервера или null — отказ уже показан. */
  async function post(action, body) {
    show("");
    try {
      var response = await fetch(base + action, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {})
      });
      var data = null;
      try { data = await response.json(); } catch (error) { /* не конверт */ }
      if (response.ok && data) return data;
      show(MESSAGES[data && data.error && data.error.code] || msg.msgFailed);
    } catch (error) {
      show(msg.msgFailed);
    }
    return null;
  }

  function on(selector, run) {
    var button = card.querySelector(selector);
    if (!button) return;
    button.addEventListener("click", async function () {
      button.disabled = true;
      try { await run(); } finally { button.disabled = false; }
    });
  }

  function done() {
    window.location.assign(msg.doneHref);
  }

  /* «KZ» — «Казахстан · KZ»: в Opera вносят код, человек сверяет название. */
  function country(code) {
    try {
      return new Intl.DisplayNames(["ru"], { type: "region" }).of(code) + " · " + code;
    } catch (error) {
      return code;
    }
  }

  function fields() {
    return openBox ? Array.from(openBox.querySelectorAll("[data-field]")) : [];
  }

  function hideDocument() {
    shownSha256 = null;
    if (!openBox) return;
    openBox.hidden = true;
    closedBox.hidden = false;
    fields().forEach(function (row) {
      row.querySelector("[data-value]").textContent = "";
      delete row.querySelector("[data-copy]").dataset.copy;
    });
  }

  on("[data-form-review]", async function () {
    if (await post("/reviewed", { shown_sha256: msg.reviewSha256 })) done();
  });

  on("[data-form-show]", async function () {
    var shown = await post("/document");
    if (!shown) return;
    shownSha256 = shown.shown_sha256;
    fields().forEach(function (row) {
      var value = shown.fields[row.dataset.field];
      row.querySelector("[data-value]").textContent =
        row.dataset.field === "citizenship" ? country(value) : value;
      row.querySelector("[data-copy]").dataset.copy = value;
    });
    closedBox.hidden = true;
    openBox.hidden = false;
  });

  fields().forEach(function (row) {
    var button = row.querySelector("[data-copy]");
    var label = button.textContent;
    button.addEventListener("click", async function () {
      try {
        await navigator.clipboard.writeText(button.dataset.copy);
      } catch (error) {
        show(msg.msgCopyFailed);
        return;
      }
      show("");
      button.textContent = msg.msgCopied;
      window.setTimeout(function () { button.textContent = label; }, 1500);
    });
  });

  on("[data-form-transfer]", async function () {
    if (!window.NecturnMemoConfirm) return show(msg.msgFailed);
    var intent = { kind: "transfer", shown_sha256: shownSha256 };
    if (await window.NecturnMemoConfirm.run(msg.inviteId, intent)) done();
  });

  on("[data-form-discard]", async function () {
    if (!window.confirm(msg.msgDiscardConfirm)) return;
    if (await post("/discard", { shown_sha256: shownSha256 })) done();
  });

  window.addEventListener("pagehide", hideDocument);
})();
