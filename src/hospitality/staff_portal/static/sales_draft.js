/* «Предложить ответ» в карточке запроса «Продаж» (spec 0098 §7; #1517;
 * templates/_sales_draft.html, sales_draft_api.py).
 *
 * Письмо и язык → POST …/draft → черновик в поле, под ним пометки («Проверьте суммы», «Впишите
 * сами», почему нет цен, письмо клиента прочитано не целиком) и «Что видела модель». «Короче» и «Подробнее» — тот же запрос с другой
 * длиной: правки менеджера в поле не уходят, поэтому перед заменой правленого черновика —
 * вопрос. «Вставить в письмо» кладёт текст в форму «Написать письмо», отправляет её менеджер.
 * Всё — textContent и value, разметки в JS нет.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-endpoint]");
  var box = document.querySelector("[data-sales-draft]");
  if (!root || !box) return;
  var msg = box.dataset;
  var runs = box.querySelectorAll("[data-draft-run]");
  var status = box.querySelector("[data-draft-status]");
  var result = box.querySelector("[data-draft-result]");
  var field = box.querySelector("[data-draft-text]");
  var notes = box.querySelector("[data-draft-notes]");
  var insert = box.querySelector("[data-draft-insert]");
  var proposed = "";

  function show(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  function refusal(code) {
    if (code === "ERR-AUTH-002") return msg.msgSession;
    if (code === "ERR-AUTH-003") return msg.msgConsent;
    if (code === "ERR-ANONYMIZER-001") return msg.msgNotAnonymized;
    if (code === "ERR-SALES-001" || code === "ERR-SALES-002") return msg.msgChanged;
    return msg.msgFailed;
  }

  function fill(data) {
    var lines = [];
    if (data.sums.length) lines.push(msg.msgSums.replace("{sums}", data.sums.join(", ")));
    if (data.unfilled.length) lines.push(msg.msgUnfilled.replace("{places}", data.unfilled.join(", ")));
    if (data.price_note) lines.push(data.price_note);
    if (data.letter_note) lines.push(data.letter_note);
    notes.replaceChildren.apply(notes, lines.map(function (line) {
      var item = document.createElement("li");
      item.className = "sales-mark";
      item.textContent = line;
      return item;
    }));
    proposed = data.text;
    field.value = data.text;
    box.querySelector("[data-draft-seen]").textContent = data.seen;
    result.hidden = false;
  }

  async function run(length) {
    if (field.value !== proposed && field.value.trim() && !window.confirm(msg.msgEdited)) return;
    runs.forEach(function (button) { button.disabled = true; });
    show(msg.busy);
    var code = null;
    try {
      var response = await fetch(root.dataset.endpoint + msg.path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          letter: box.querySelector('[name="letter"]').value,
          language: box.querySelector('[name="language"]').value,
          length: length
        })
      });
      var data = null;
      try { data = await response.json(); } catch (error) { /* не конверт */ }
      if (response.ok && data && data.text) {
        fill(data);
        show("");
      } else {
        code = data && data.error ? data.error.code : null;
        show(refusal(code));
      }
    } catch (error) {
      show(msg.msgFailed);
    }
    runs.forEach(function (button) { button.disabled = false; });
  }

  runs.forEach(function (button) {
    button.addEventListener("click", function () { run(button.dataset.length); });
  });

  if (insert) {
    insert.addEventListener("click", function () {
      var mail = document.getElementById("mail-text");
      if (!mail) return;
      if (mail.value.trim() && mail.value !== field.value && !window.confirm(msg.msgReplace)) return;
      var panel = mail.closest("[data-panel]");
      var toggle = root.querySelector('[data-toggle="' + panel.dataset.panel + '"]');
      panel.hidden = false;
      if (toggle) toggle.setAttribute("aria-expanded", "true");
      mail.value = field.value;
      mail.focus();
      mail.scrollIntoView({ block: "center" });
    });
  }

  box.querySelector("[data-draft-copy]").addEventListener("click", async function () {
    try {
      await navigator.clipboard.writeText(field.value);
      show(msg.msgCopied);
    } catch (error) {
      field.select();
      show(msg.msgNotCopied);
    }
  });
})();
