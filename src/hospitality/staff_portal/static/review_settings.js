/* «Ответы на отзывы» → «Настройки» (spec 0111 §4; #1658; templates/review_settings.html,
 * reviews_api.py). «Сохранить» — POST настроек целиком; пустые строки запретов не уходят.
 * Длину запретов и образцов проверяет скрипт, а не maxlength: тот молча обрезал бы
 * вставленный текст. Тексты — data-msg-*; всё — textContent.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-review-settings]");
  if (!form) return;
  var msg = form.dataset;
  var list = form.querySelector("[data-sample-list]");
  var blank = form.querySelector("[data-sample-blank]");
  var add = form.querySelector("[data-sample-add]");
  var save = form.querySelector("button[type=submit]");
  var status = form.querySelector("[data-settings-status]");
  var LANGUAGES = ["ru", "kk", "en"];

  function show(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  function samples() { return Array.from(list.querySelectorAll("[data-sample]")); }
  function value(root, name) { return root.querySelector('[name="' + name + '"]').value.trim(); }
  function sync() { add.disabled = samples().length >= Number(msg.samplesMax); }

  function bind(item) {
    item.querySelector("[data-sample-delete]").addEventListener("click", function () {
      item.remove();
      show("");
      sync();
    });
  }

  samples().forEach(bind);
  sync();

  add.addEventListener("click", function () {
    var item = blank.content.firstElementChild.cloneNode(true);
    list.appendChild(item);
    bind(item);
    sync();
    item.querySelector("textarea").focus();
  });

  function problem(body) {
    if (LANGUAGES.some(function (key) { return !body.signature[key]; })) return msg.msgSignature;
    if (body.forbidden.length > Number(msg.forbiddenMax)) return msg.msgForbiddenMany;
    if (body.forbidden.some(function (line) { return line.length > Number(msg.forbiddenChars); })) {
      return msg.msgForbiddenLong;
    }
    if (body.samples.some(function (item) { return !item.review || !item.reply; })) return msg.msgSampleEmpty;
    var max = Number(msg.sampleChars);
    if (body.samples.some(function (item) { return item.review.length > max || item.reply.length > max; })) {
      return msg.msgSampleLong;
    }
    return "";
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    var signature = {};
    LANGUAGES.forEach(function (key) { signature[key] = value(form, "signature-" + key); });
    var body = {
      signature: signature,
      forbidden: value(form, "forbidden").split("\n")
        .map(function (line) { return line.trim(); })
        .filter(Boolean),
      contact_line: value(form, "contact") || null,
      samples: samples().map(function (item) {
        return { review: value(item, "sample-review"), reply: value(item, "sample-reply") };
      })
    };
    var refusal = problem(body);
    show(refusal);
    if (refusal) return;
    save.disabled = true;
    try {
      var response = await fetch(msg.endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      });
      var data = null;
      try { data = await response.json(); } catch (error) { /* не конверт */ }
      var expired = data && data.error && data.error.code === "ERR-AUTH-002";
      show(response.ok ? msg.msgSaved : expired ? msg.msgSession : msg.msgFailed);
    } catch (error) {
      show(msg.msgFailed);
    }
    save.disabled = false;
  });
})();
