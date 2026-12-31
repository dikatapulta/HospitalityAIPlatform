/* Файлы новой редакции (spec 0095 §5.2, #1957; templates/_memo_revision.html, memos_revision_api.py).
 * Грузится до static/memo_revision.js. Правят «Приложения» отправленной записки:
 *   «Прикрепить файл» — POST multipart {data-api}, поле file: сервер принимает файл сразу, но частью
 *     записки он станет сдачей редакции; пока грузится — строка <template data-file-pending> с
 *     процентами, не загрузился — причина, «Повторить» и «Убрать» (слова и вид — как у черновика,
 *     static/memo_attachments.js);
 *   «Убрать» у приложенного к этой правке (data-staged) — POST {data-api}/{файл}/remove, строки нет;
 *   «Убрать» у прежнего файла — строка зачёркнута (.is-removed), кнопка — «Вернуть»: на сервере
 *     ничего не меняется, пока редакцию не сдали.
 * window.NecturnMemoRevisionFiles: ids() — id файлов новой редакции по порядку, hold() — почему
 * сдавать рано ("" — можно). Тексты — data-label-* и data-msg-*; всё — textContent.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-revision-files]");
  var card = document.querySelector("[data-memo-card]");
  if (!root || !card) return;
  var label = root.dataset;
  var list = root.querySelector("[data-files-list]");
  var input = root.querySelector("[data-files-input]");
  var pick = root.querySelector("[data-files-pick]");
  var full = root.querySelector("[data-files-full]");
  var status = root.querySelector("[data-files-status]");
  var max = Number(label.max);
  /* Проценты — у файла от полумегабайта: маленький грузится быстрее, чем их можно прочесть. */
  var PERCENT_FROM = 512 * 1024;

  function show(message) {
    status.textContent = message || "";
    status.hidden = !message;
  }

  function kept() {
    return Array.prototype.slice.call(list.querySelectorAll("[data-file]:not(.is-removed)"));
  }

  function pending() { return list.querySelectorAll("[data-file-pending]"); }

  function sync() {
    if (!pick) return;
    var count = kept().length + pending().length;
    pick.hidden = count >= max;
    full.hidden = count < max;
  }

  /* Отказ узла файлов и потолки модуля — по-русски в `message`; прочее — общий текст карточки. */
  function refusal(data) {
    var envelope = (data && data.error) || {};
    var reason = envelope.details && envelope.details[0] ? envelope.details[0].reason : null;
    if (envelope.code && envelope.code.indexOf("ERR-FILES-") === 0) return envelope.message;
    if (reason === "too_many_attachments" || reason === "unsent_attachments_full") return envelope.message;
    if (reason === "too_many_revision_files") return label.msgLimit;
    return envelope.code === "ERR-MEMO-002" ? card.dataset.msgChanged : card.dataset.msgFailed;
  }

  function addRow(file, before) {
    var row = root.querySelector("template[data-file-row]").content.firstElementChild.cloneNode(true);
    row.dataset.id = file.id;
    var link = row.querySelector("[data-file-link]");
    link.href = file.href;
    link.dataset.fileView = file.view;
    link.textContent = file.name;
    row.querySelector("[data-file-meta]").textContent = file.meta;
    list.insertBefore(row, before);
  }

  function upload(file) {
    var row = root.querySelector("template[data-file-pending]").content.firstElementChild.cloneNode(true);
    var spinner = row.querySelector("[data-pending-spinner]");
    var text = row.querySelector("[data-pending-state]");
    var retry = row.querySelector("[data-pending-retry]");
    var remove = row.querySelector("[data-pending-remove]");
    row.querySelector("[data-pending-name]").textContent = file.name;

    function state(name, message) {
      row.dataset.state = name;
      spinner.hidden = name !== "uploading";
      retry.hidden = remove.hidden = name !== "failed";
      text.textContent = message;
      text.classList.toggle("hint-alert", name === "failed");
    }

    function send() {
      state("uploading", label.labelUploading);
      var xhr = new XMLHttpRequest();
      var failed = function (reason) { state("failed", label.labelFailed + " " + reason); };
      xhr.open("POST", label.api);
      xhr.responseType = "json";
      xhr.upload.addEventListener("progress", function (event) {
        if (!event.lengthComputable || event.total < PERCENT_FROM) return;
        var percent = Math.floor((event.loaded / event.total) * 100);
        state("uploading", percent < 100 ? label.labelPercent.replace("{percent}", percent) : label.labelUploading);
      });
      xhr.addEventListener("load", function () {
        var data = xhr.response;
        if (xhr.status < 200 || xhr.status >= 300 || !data || !data.id) { failed(refusal(data)); return; }
        addRow(data, row);
        row.remove();
        sync();
      });
      xhr.addEventListener("error", function () { failed(card.dataset.msgFailed); });
      xhr.addEventListener("abort", function () { failed(card.dataset.msgFailed); });
      var body = new FormData();
      body.append("file", file, file.name); // без Content-Type: границу multipart ставит браузер
      xhr.send(body);
    }

    retry.addEventListener("click", send);
    remove.addEventListener("click", function () { row.remove(); sync(); });
    list.appendChild(row);
    sync();
    send();
  }

  if (pick) {
    pick.addEventListener("click", function () { input.click(); });
    input.addEventListener("change", function () {
      var file = input.files && input.files[0];
      input.value = "";
      if (!file) return;
      show("");
      upload(file);
    });
  }

  async function dropStaged(row, button) {
    button.disabled = true;
    var data = null;
    try {
      var response = await fetch(label.api + "/" + row.dataset.id + "/remove", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}"
      });
      if (response.ok) { row.remove(); sync(); return; }
      data = await response.json();
    } catch (error) { /* сеть или не конверт — общий текст */ }
    show(refusal(data));
    button.disabled = false;
  }

  list.addEventListener("click", function (event) {
    var button = event.target.closest("[data-file-remove]");
    if (!button) return;
    var row = button.closest("[data-file]");
    show("");
    if (row.hasAttribute("data-staged")) { dropStaged(row, button); return; }
    var back = row.classList.contains("is-removed");
    if (back && kept().length + pending().length >= max) { show(full ? full.textContent : ""); return; }
    row.classList.toggle("is-removed", !back);
    button.textContent = back ? label.labelRemove : label.labelRestore;
    sync();
  });

  window.NecturnMemoRevisionFiles = {
    ids: function () { return kept().map(function (row) { return row.dataset.id; }); },
    hold: function () {
      var rows = Array.prototype.slice.call(pending());
      if (rows.some(function (row) { return row.dataset.state === "failed"; })) return label.msgFailedFile;
      return rows.length ? label.msgWait : "";
    }
  };
  sync();
})();
