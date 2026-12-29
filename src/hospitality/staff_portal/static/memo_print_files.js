/* Печать записки вместе с приложениями (spec 0077 §5.2, #1879; templates/memo_print.html,
 * memos_print_files.py). Листы собирает static/memo_file_sheets.js.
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
  var status = document.querySelector("[data-print-status]");
  var withFiles = document.querySelector("[data-print-files]");
  var loading = null; // AbortController листов, которые сейчас загружаются

  function show(text) {
    status.textContent = text;
    status.hidden = !text;
  }

  function print(files) {
    document.documentElement.classList.toggle("memo-with-files", files);
    window.print();
  }

  /* До окна печати картинка не только загружена, но и раскрыта. */
  function decoded(node) {
    var image = node.querySelector("img");
    return image && image.decode();
  }

  async function load(signal) {
    for (var i = 0; i < parts.length; i += 1) {
      if (parts[i].childElementCount) continue;
      show(msg.msgPreparing.replace("{done}", i + 1).replace("{total}", parts.length));
      var nodes = await window.NecturnMemoSheets.load(parts[i].dataset.sheetsHref, signal);
      await Promise.all(nodes.map(decoded));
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
