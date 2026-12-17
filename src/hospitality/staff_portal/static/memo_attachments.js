/* Вложения черновика записки (spec 0077 §5.2, #1369; templates/memo_draft.html,
 * _memo_files.html, memos_attachments_api.py). «Прикрепить файл» — выбор файла и POST
 * multipart {api}/{id}/attachments, поле file: один файл — один запрос; новый черновик сначала
 * сохраняется (window.NecturnMemoDraft.save из memos.js). Строка — клон <template data-file-row>.
 * «Убрать» — POST {api}/{id}/attachments/{файл}/remove по CSRF-контракту JSON. Пять файлов —
 * вместо кнопки «Прикреплено 5 файлов — больше нельзя.». Отказ узла файлов и шестой файл —
 * `message` конверта сервера (по-русски), прочее — общие тексты формы (data-msg-*).
 * Основание (#1593): отметка «Денежная записка» [data-files-money] прячется при шаблоне
 * «Возврат депозита», вместо неё — [data-files-deposit-hint]. window.NecturnMemoFiles.basisMissing()
 * — memos.js перед «Отправить…»: приём включён, нужно основание, а файлов нет.
 * Только textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-memo-files]");
  var draft = document.querySelector("[data-memo-draft]");
  if (!root || !draft) return;
  var msg = draft.dataset;
  var list = root.querySelector("[data-files-list]");
  var rowTemplate = root.querySelector("template[data-file-row]");
  var input = root.querySelector("[data-files-input]");
  var pick = root.querySelector("[data-files-pick]");
  var full = root.querySelector("[data-files-full]");
  var status = root.querySelector("[data-files-status]");
  var max = Number(root.dataset.max);
  var money = root.querySelector("[data-files-money]");
  var moneyBox = root.querySelector("[data-memo-monetary]");
  var depositHint = root.querySelector("[data-files-deposit-hint]");
  var template = draft.querySelector("[data-template]");

  function show(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  function sync() {
    if (!pick) return;
    var count = list.querySelectorAll("[data-file]").length;
    pick.hidden = count >= max;
    full.hidden = count < max;
  }

  /* Отказ узла файлов и шестой файл — по-русски в `message`; прочий конверт — английский,
   * его заменяет общий текст формы. */
  function refusal(data) {
    var envelope = (data && data.error) || {};
    var detail = envelope.details && envelope.details[0];
    if (envelope.code && envelope.code.indexOf("ERR-FILES-") === 0) return envelope.message;
    if (detail && detail.reason === "too_many_attachments") return envelope.message;
    if (envelope.code === "ERR-MEMO-002") return msg.msgChanged;
    return msg.msgFailed;
  }

  async function send(path, options) {
    var data = null;
    try {
      var response = await fetch(root.dataset.api + path, options);
      try { data = await response.json(); } catch (error) { /* не конверт */ }
      if (response.ok) return data || {};
    } catch (error) { /* сеть — общий текст */ }
    show(refusal(data));
    return null;
  }

  function addRow(file) {
    var row = rowTemplate.content.firstElementChild.cloneNode(true);
    row.dataset.id = file.id;
    var link = row.querySelector("[data-file-link]");
    link.href = file.href;
    link.textContent = file.name;
    row.querySelector("[data-file-meta]").textContent = file.meta;
    list.appendChild(row);
  }

  async function draftId() {
    if (draft.dataset.draftId) return draft.dataset.draftId;
    var title = draft.querySelector("#memo-title").value.trim();
    var body = draft.querySelector("#memo-body").value.trim();
    if (!title || !body) { show(msg.msgFillTitleBody); return null; }
    var saved = await window.NecturnMemoDraft.save();
    return saved ? saved.id : null;
  }

  if (pick) {
    var label = pick.textContent;
    pick.addEventListener("click", function () { input.click(); });
    input.addEventListener("change", async function () {
      var file = input.files && input.files[0];
      input.value = "";
      if (!file) return;
      show("");
      pick.disabled = true;
      var id = await draftId();
      if (id) {
        pick.textContent = root.dataset.labelBusy;
        var body = new FormData();
        body.append("file", file, file.name);
        // Без Content-Type: границу multipart ставит сам браузер.
        var added = await send("/" + id + "/attachments", { method: "POST", body: body });
        if (added) addRow(added);
      }
      pick.textContent = label;
      pick.disabled = false;
      sync();
    });
  }

  list.addEventListener("click", async function (event) {
    var button = event.target.closest("[data-file-remove]");
    if (!button) return;
    var row = button.closest("[data-file]");
    button.disabled = true;
    show("");
    var path = "/" + draft.dataset.draftId + "/attachments/" + row.dataset.id + "/remove";
    var done = await send(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    });
    if (done) row.remove();
    else button.disabled = false;
    sync();
  });

  function byDeposit() {
    return Boolean(window.NecturnMemoDeposit && window.NecturnMemoDeposit.active());
  }

  function syncBasis() {
    if (!money) return;
    var deposit = byDeposit();
    money.hidden = deposit;
    if (depositHint) depositHint.hidden = !deposit;
  }

  /* Без кнопки «Прикрепить файл» приём у отеля выключен — основание не требуется. */
  function basisMissing() {
    if (!pick) return false;
    var needs = byDeposit() || Boolean(moneyBox && moneyBox.checked);
    return needs && !list.querySelectorAll("[data-file]").length;
  }

  template.addEventListener("change", syncBasis);
  window.NecturnMemoFiles = { basisMissing: basisMissing };
  syncBasis();
  sync();
})();
