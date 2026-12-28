/* Печать записки вместе с приложениями (spec 0077 §5.2, #1879; templates/memo_print.html,
 * memos_print_files.py).
 *   «Печать с приложениями» — листы каждого файла по очереди с […/attachments/{id}/sheets], затем
 *     класс memo-with-files на <html> (листы видны на экране и идут на бумагу) и окно печати.
 *     Печать начинается, только когда загрузилось всё: не пришёл один файл — печати нет, а
 *     пришедшие остаются, и повтор догружает остальное.
 *   «Только записка» — класс снят, загрузка прервана, окно печати.
 * На бумаге всегда то же, что на экране, — и у печати клавишами. Тексты — data-msg-* и ответ
 * сервера, всё через textContent.
 */
(function () {
  "use strict";

  var box = document.querySelector("[data-memo-files]");
  if (!box) return;
  var msg = box.dataset;
  var parts = Array.from(box.querySelectorAll("[data-sheets-href]"));
  var template = document.querySelector("[data-sheet-template]");
  var status = document.querySelector("[data-print-status]");
  var withFiles = document.querySelector("[data-print-files]");
  var running = document.querySelector(".memo-paper-running").textContent;
  /* Номер записки внизу страницы — строкой CSS (memo_print_files.css). */
  document.documentElement.style.setProperty("--memo-running", JSON.stringify(running));
  var loading = null; // AbortController листов, которые сейчас загружаются

  function show(text) {
    status.textContent = text;
    status.hidden = !text;
  }

  function print(files) {
    document.documentElement.classList.toggle("memo-with-files", files);
    window.print();
  }

  async function sheetNode(sheet) {
    /* importNode, а не cloneNode: в документе самого <template> картинки не загружаются. */
    var node = document.importNode(template.content, true).firstElementChild;
    var image = node.querySelector("[data-sheet-image]");
    node.querySelector("[data-sheet-mark]").textContent = sheet.mark;
    node.querySelector("[data-sheet-name]").textContent = sheet.name;
    if (!sheet.image) {
      image.remove();
      node.querySelector("[data-sheet-note]").textContent = sheet.note;
      return node;
    }
    node.querySelector("[data-sheet-note]").remove();
    var bytes = Uint8Array.from(atob(sheet.image), function (c) { return c.charCodeAt(0); });
    image.alt = sheet.mark;
    image.src = URL.createObjectURL(new Blob([bytes], { type: sheet.image_type }));
    await image.decode();
    if (image.naturalWidth > image.naturalHeight) node.classList.add("memo-file-wide");
    return node;
  }

  async function load(signal) {
    for (var i = 0; i < parts.length; i += 1) {
      if (parts[i].childElementCount) continue;
      show(msg.msgPreparing.replace("{done}", i + 1).replace("{total}", parts.length));
      var response = await fetch(parts[i].dataset.sheetsHref, { cache: "no-store", signal: signal });
      if (!response.ok) throw new Error("no sheets");
      var answer = await response.json(); // сессия кончилась — придёт страница входа, не JSON
      var nodes = await Promise.all(answer.sheets.map(sheetNode));
      signal.throwIfAborted();
      parts[i].append.apply(parts[i], nodes);
    }
  }

  withFiles.addEventListener("click", async function () {
    var mine = (loading = new AbortController());
    withFiles.disabled = true;
    try {
      await load(mine.signal);
      show(msg.msgReady);
      print(true);
    } catch (error) {
      if (!mine.signal.aborted) show(msg.msgFailed);
    }
    withFiles.disabled = false;
  });

  document.querySelector("[data-print-memo-only]").addEventListener("click", function () {
    if (loading) loading.abort();
    show("");
    print(false);
  });
})();
