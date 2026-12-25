/* Форма закупки (spec 0093 §4, §8; templates/budget_purchase.html, budgets_purchases_api.py).
 *
 * «Сохранить черновик» и «Отправить на подпись» пишут черновик записки и закупку одним
 * запросом: новый — POST {purchase-api}, дальше — POST {purchase-api}/{id записки}. Отправка —
 * действие записки: окно подтверждения window.NecturnMemoConfirm.run (memo_confirm.js); сумма
 * занимает лимит в той же транзакции, отказ бюджета окно показывает словами сервера.
 *
 * Под суммой — строка сервера: POST {purchase-api}/preview через 300 мс после правки суммы,
 * подразделения или получателей. Превышение, которое разрешает контролёр бюджета: его галочку
 * строка отмечает и держит, как у обязательного; сохранение на сервере добавит его и само.
 * Устаревший ответ (сумму уже поправили) отбрасывается.
 *
 * Файлы — static/memo_attachments.js: window.NecturnMemoDraft.save отсюда. Тексты — data-msg-*;
 * всё — textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-purchase-form]");
  if (!form) return;
  var msg = form.dataset;
  var status = form.querySelector("[data-draft-status]");
  var line = form.querySelector("[data-purchase-line]");
  var saveButton = form.querySelector("[data-draft-save]");
  var sendButton = form.querySelector("[data-draft-send]");
  var recipients = Array.prototype.slice.call(document.querySelectorAll("[data-recipient]"));
  var required = recipients.filter(function (box) { return box.disabled; });
  var maxRecipients = Number(msg.maxRecipients);
  var held = null; // галочка контролёра, которую держит превышение
  var heldBefore = false; // была ли она отмечена автором
  var CYRILLIC = /[а-яё]/i;

  function field(name) { return form.querySelector("[name=" + name + "]"); }

  function show(node, text) {
    node.textContent = text || "";
    node.hidden = !text;
  }

  /* «150 000,5» → «150000.5»; не сумма или ноль — null. */
  function money(text) {
    var value = text.replace(/[\s\u00a0\u202f]/g, "").replace(",", ".");
    return /^\d{1,12}(\.\d{1,2})?$/.test(value) && Number(value) > 0 ? value : null;
  }

  async function post(path, body) {
    var response = await fetch(msg.purchaseApi + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    if (response.ok) return data || {};
    var envelope = (data && data.error) || {};
    var detail = envelope.details && envelope.details[0];
    var failure = new Error(envelope.code || String(response.status));
    failure.code = envelope.code;
    failure.reason = detail ? detail.reason : null;
    failure.text = envelope.message || "";
    throw failure;
  }

  function refusal(error) {
    if (error.code === "ERR-MEMO-002") return msg.msgChanged;
    if (error.reason === "not_a_member" || error.reason === "no_stage") return msg.msgMembersChanged;
    /* Отказ бюджета — словами сервера; разбор тела запроса и сеть — общим текстом. */
    if (error.text && CYRILLIC.test(error.text)) return error.text;
    return msg.msgFailed;
  }

  function picked() {
    return recipients.filter(function (box) { return box.checked; });
  }

  /* ---------- Получатели: предел и галочка контролёра ---------- */

  function syncRecipients() {
    var full = picked().length >= maxRecipients;
    recipients.forEach(function (box) {
      if (required.indexOf(box) < 0 && box !== held) box.disabled = !box.checked && full;
    });
  }

  function hold(id) {
    var next = recipients.filter(function (box) { return box.value === id; })[0] || null;
    if (next && required.indexOf(next) >= 0) next = null; // обязательный и так в маршруте
    if (next === held) return;
    var changed = [];
    if (held) {
      held.disabled = false;
      if (!heldBefore) { held.checked = false; changed.push(held); }
    }
    held = next;
    if (held) {
      heldBefore = held.checked;
      held.checked = true;
      held.disabled = true;
      changed.push(held);
    }
    syncRecipients();
    // Плашки и счёт окна «Кто подписывает» (memo_picker.js, memo_people_search.js) идут за change.
    changed.forEach(function (box) { box.dispatchEvent(new Event("change", { bubbles: true })); });
  }

  /* ---------- Строка под суммой ---------- */

  var timer = null;
  var asked = 0;

  async function preview() {
    var turn = ++asked;
    var amount = money(field("amount").value);
    if (!amount) { show(line, ""); hold(null); return; }
    try {
      var answer = await post("/preview", {
        department_id: field("department_id").value,
        amount: amount,
        recipient_ids: picked().filter(function (box) { return box !== held || heldBefore; })
          .map(function (box) { return box.value; })
      });
      if (turn !== asked) return;
      show(line, answer.line);
      line.classList.toggle("purchase-line-over", Boolean(answer.over));
      hold(answer.controller_id);
    } catch (error) {
      if (turn === asked) show(line, "");
    }
  }

  function later() {
    window.clearTimeout(timer);
    timer = window.setTimeout(preview, 300);
  }

  field("amount").addEventListener("input", later);
  if (field("department_id").type !== "hidden") field("department_id").addEventListener("change", later);
  recipients.forEach(function (box) {
    box.addEventListener("change", function () {
      if (box === held) {
        // «×» на плашке контролёра: пока превышение есть, он в маршруте — галочка возвращается.
        if (!box.checked) {
          box.checked = true;
          box.dispatchEvent(new Event("change", { bubbles: true }));
        }
        return;
      }
      syncRecipients();
      later();
    });
  });
  syncRecipients();
  preview();

  /* ---------- Сохранить и отправить ---------- */

  function collect() {
    return {
      department_id: field("department_id").value,
      article_id: field("article_id").value || null,
      description: field("description").value.trim(),
      details: field("details").value.trim(),
      amount: money(field("amount").value),
      recipient_ids: picked().map(function (box) { return box.value; })
    };
  }

  async function write(data) {
    var id = form.dataset.draftId;
    try {
      var saved = await post(id ? "/" + id : "", data);
      if (!id) {
        form.dataset.draftId = saved.id;
        // Перезагрузка страницы не создаст вторую закупку: адрес — уже правка этой.
        var readdress = function () { window.history.replaceState(null, "", saved.edit_href); };
        // Открыто окно выбора — верхний шаг истории его: адрес черновика — под ним (memos.js).
        var step = window.history.state;
        if (step && step.memoPicker) window.addEventListener("popstate", readdress, { once: true });
        else readdress();
      }
      if (window.NecturnMemoFiles) window.NecturnMemoFiles.saved();
      return saved;
    } catch (error) {
      show(status, refusal(error));
      return null;
    }
  }

  /* Новый черновик создаётся одним запросом: второе сохранение ждёт первое (memos.js, #1749). */
  var creating = null;

  async function save() {
    while (creating) await creating;
    var data = collect();
    if (!data.description || !data.details || !field("amount").value.trim()) {
      show(status, msg.msgFill);
      return null;
    }
    if (!data.amount) { show(status, msg.msgBadAmount); return null; }
    if (form.dataset.draftId) return write(data);
    creating = write(data);
    try { return await creating; } finally { creating = null; }
  }

  window.NecturnMemoDraft = { save: save };

  saveButton.addEventListener("click", async function () {
    saveButton.disabled = true;
    show(status, "");
    if (await save()) show(status, msg.msgDraftSaved);
    saveButton.disabled = false;
  });

  sendButton.addEventListener("click", async function () {
    if (!picked().length) { show(status, msg.msgNoSigner); return; }
    sendButton.disabled = true;
    var wait = window.NecturnMemoFiles ? await window.NecturnMemoFiles.hold() : "";
    if (wait !== "") {
      if (wait) show(status, wait);
      sendButton.disabled = false;
      return;
    }
    show(status, "");
    var saved = await save();
    if (saved) {
      var sent = await window.NecturnMemoConfirm.run(saved.id, { kind: "send" });
      if (sent) { window.location.assign(saved.href); return; }
    }
    sendButton.disabled = false;
  });

  form.addEventListener("submit", function (event) { event.preventDefault(); });
})();
