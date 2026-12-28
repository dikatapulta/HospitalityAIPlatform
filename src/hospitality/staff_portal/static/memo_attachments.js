/* Вложения черновика записки (spec 0077 §5.2, #1369; templates/memo_draft.html,
 * _memo_files.html, memos_attachments_api.py). «Прикрепить файл» — выбор файла и POST
 * multipart {api}/{id}/attachments, поле file: один файл — один запрос, по одному в порядке
 * выбора (XMLHttpRequest — ради процентов загрузки). Готовая строка — клон <template data-file-row>.
 * «Убрать» — POST {api}/{id}/attachments/{файл}/remove по CSRF-контракту JSON. Пять файлов —
 * вместо кнопки «Прикреплено 5 файлов — больше нельзя.». Отказ узла файлов и потолки модуля —
 * `message` конверта сервера (по-русски), прочее — общие тексты формы (data-msg-*).
 *
 * Выбранный файл не теряется (#1743): он сразу встаёт строкой <template data-file-pending> —
 * значок и «Загружается…» (у большого файла — проценты); черновика ещё нет — «Загрузится, когда
 * заполните заголовок и текст»: файл грузится, как только черновик сохранится (window.
 * NecturnMemoDraft.save из memos.js — после выбора файла, ухода из заголовка или текста,
 * «Сохранить» и «Отправить…»; memos.js зовёт NecturnMemoFiles.saved()). Не загрузился —
 * «Не загрузилось.» с причиной у файла, «Повторить» и «Убрать». window.NecturnMemoFiles.hold() —
 * memos.js перед «Отправить…»: пока хоть один файл ждёт, грузится или не загрузился, отправка
 * не уходит (текст под кнопкой; null — сохранение не прошло, его текст уже показан); файлы
 * загрузились или убраны — этот текст под кнопкой меняется или исчезает сам.
 *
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
  var label = root.dataset;
  var list = root.querySelector("[data-files-list]");
  var rowTemplate = root.querySelector("template[data-file-row]");
  var pendingTemplate = root.querySelector("template[data-file-pending]");
  var input = root.querySelector("[data-files-input]");
  var pick = root.querySelector("[data-files-pick]");
  var full = root.querySelector("[data-files-full]");
  var status = root.querySelector("[data-files-status]");
  var max = Number(root.dataset.max);
  var money = root.querySelector("[data-files-money]");
  var moneyBox = root.querySelector("[data-memo-monetary]");
  var depositHint = root.querySelector("[data-files-deposit-hint]");
  var template = draft.querySelector("[data-template]");
  var sendLine = draft.querySelector("[data-draft-status]");
  var title = draft.querySelector("#memo-title");
  var text = draft.querySelector("#memo-body");
  // Проценты — у файла от полумегабайта: маленький грузится быстрее, чем их можно прочесть.
  var PERCENT_FROM = 512 * 1024;
  var pending = [];
  var pumping = false;

  function show(message) {
    status.textContent = message || "";
    status.hidden = !message;
  }

  function sync() {
    if (!pick) return;
    var count = list.querySelectorAll("[data-file], [data-file-pending]").length;
    pick.hidden = count >= max;
    full.hidden = count < max;
  }

  /* Отказ узла файлов и потолки модуля — по-русски в `message`; прочий конверт — английский,
   * его заменяет общий текст формы. */
  function refusal(data) {
    var envelope = (data && data.error) || {};
    var detail = envelope.details && envelope.details[0];
    if (envelope.code && envelope.code.indexOf("ERR-FILES-") === 0) return envelope.message;
    if (detail && /^(too_many_attachments|unsent_attachments_full)$/.test(detail.reason)) {
      return envelope.message;
    }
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

  function addRow(file, before) {
    var row = rowTemplate.content.firstElementChild.cloneNode(true);
    row.dataset.id = file.id;
    var link = row.querySelector("[data-file-link]");
    link.href = file.href;
    link.dataset.fileView = file.view;
    link.textContent = file.name;
    row.querySelector("[data-file-meta]").textContent = file.meta;
    list.insertBefore(row, before || null);
  }

  /* ---------- Файл, ещё не ставший строкой черновика (#1743) ---------- */

  function setState(item, state, message) {
    item.state = state;
    item.spinner.hidden = state !== "uploading";
    item.retry.hidden = state !== "failed";
    item.remove.hidden = state === "uploading";
    item.text.textContent = message;
    item.text.classList.toggle("hint-alert", state === "failed");
    settle();
  }

  /* Что сказала бы hold() сейчас: "" — файлы готовы. */
  function holdText() {
    if (pending.some(function (item) { return item.state === "failed"; })) return label.msgFailedFile;
    return pending.length ? label.msgWait : "";
  }

  /* Строка под «Отправить…» о файлах не устаревает: загрузились или убраны — меняется сама. */
  function settle() {
    if (!sendLine) return;
    var shown = sendLine.textContent;
    if (shown !== label.msgWait && shown !== label.msgFailedFile) return;
    var now = holdText();
    sendLine.textContent = now;
    sendLine.hidden = !now;
  }

  function drop(item) {
    pending.splice(pending.indexOf(item), 1);
    item.row.remove();
    sync();
    settle();
  }

  function queue(file) {
    var row = pendingTemplate.content.firstElementChild.cloneNode(true);
    var item = {
      file: file,
      row: row,
      spinner: row.querySelector("[data-pending-spinner]"),
      text: row.querySelector("[data-pending-state]"),
      retry: row.querySelector("[data-pending-retry]"),
      remove: row.querySelector("[data-pending-remove]")
    };
    row.querySelector("[data-pending-name]").textContent = file.name;
    item.retry.addEventListener("click", function () {
      setState(item, "waiting", label.labelWaiting);
      saved();
    });
    item.remove.addEventListener("click", function () { drop(item); });
    list.appendChild(row);
    pending.push(item);
    setState(item, "waiting", label.labelWaiting);
    sync();
  }

  function upload(item) {
    return new Promise(function (resolve) {
      var xhr = new XMLHttpRequest();
      var failed = function (reason) {
        setState(item, "failed", label.labelFailed + " " + reason);
        resolve();
      };
      xhr.open("POST", root.dataset.api + "/" + draft.dataset.draftId + "/attachments");
      xhr.responseType = "json";
      xhr.upload.addEventListener("progress", function (event) {
        if (!event.lengthComputable || event.total < PERCENT_FROM) return;
        var percent = Math.floor((event.loaded / event.total) * 100);
        // Байты ушли — сервер ещё проверяет файл: проценты больше не растут.
        var message = percent < 100 ? label.labelPercent.replace("{percent}", percent) : label.labelUploading;
        setState(item, "uploading", message);
      });
      xhr.addEventListener("load", function () {
        var data = xhr.response;
        if (xhr.status >= 200 && xhr.status < 300 && data && data.id) {
          addRow(data, item.row);
          drop(item);
          resolve();
        } else {
          failed(refusal(data));
        }
      });
      xhr.addEventListener("error", function () { failed(msg.msgFailed); });
      xhr.addEventListener("abort", function () { failed(msg.msgFailed); });
      var body = new FormData();
      // Без Content-Type: границу multipart ставит сам браузер.
      body.append("file", item.file, item.file.name);
      xhr.send(body);
    });
  }

  /* По одному, в порядке выбора: место в «Приложениях» — порядок прикрепления. */
  async function pump() {
    if (pumping) return;
    pumping = true;
    var next;
    while ((next = pending.filter(function (item) { return item.state === "uploading"; })[0])) {
      await upload(next);
    }
    pumping = false;
  }

  /* Черновик сохранён — ждущие файлы встают в загрузку. */
  function saved() {
    if (!draft.dataset.draftId) return;
    pending.forEach(function (item) {
      if (item.state === "waiting") setState(item, "uploading", label.labelUploading);
    });
    pump();
  }

  function filled() {
    return Boolean(title.value.trim() && text.value.trim());
  }

  function waiting() {
    return pending.some(function (item) { return item.state === "waiting"; });
  }

  /* Черновика нет, а заголовок и текст есть — сохранить: файлы пойдут сами (saved()). */
  async function saveForFiles() {
    if (draft.dataset.draftId || !filled()) return true;
    return Boolean(await window.NecturnMemoDraft.save());
  }

  if (pick) {
    pick.addEventListener("click", function () { input.click(); });
    input.addEventListener("change", function () {
      var file = input.files && input.files[0];
      input.value = "";
      if (!file) return;
      show("");
      queue(file);
      if (draft.dataset.draftId) saved();
      else saveForFiles();
    });
    [title, text].forEach(function (field) {
      field.addEventListener("change", function () { if (waiting()) saveForFiles(); });
    });
  }

  /* Перед «Отправить…»: "" — файлы готовы; текст — почему рано; null — сохранение не прошло. */
  async function hold() {
    if (pending.some(function (item) { return item.state === "failed"; })) {
      return label.msgFailedFile;
    }
    if (waiting()) {
      if (!filled()) return msg.msgFillTitleBody;
      if (!(await saveForFiles())) return null;
      saved();
    }
    return holdText();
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

  /* У записки о выплате (spec 0117 §9) отметки «Денежная записка» нет, основание — по желанию. */
  function byPayout() {
    return Boolean(window.NecturnMemoPayout && window.NecturnMemoPayout.active());
  }

  function syncBasis() {
    if (!money) return;
    var deposit = byDeposit();
    money.hidden = deposit || byPayout();
    if (depositHint) depositHint.hidden = !deposit;
  }

  /* Без кнопки «Прикрепить файл» приём у отеля выключен — основание не требуется. */
  function basisMissing() {
    if (!pick) return false;
    var needs = byDeposit() || Boolean(moneyBox && moneyBox.checked && !byPayout());
    return needs && !list.querySelectorAll("[data-file]").length;
  }

  template.addEventListener("change", syncBasis);
  window.NecturnMemoFiles = { basisMissing: basisMissing, hold: hold, saved: saved };
  syncBasis();
  sync();
})();
