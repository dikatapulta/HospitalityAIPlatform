/* Листы одного приложения записки (spec 0077 §5.2; templates/_memo_file_sheet.html): картинки
 * страниц с пометкой «Приложение 1 к записке … · лист 2 из 3» или лист с причиной. Сборщик один у
 * печати с приложениями (memo_print_files.js, #1879) и окна просмотра карточки (file_viewer.js,
 * #1907) — грузится раньше обоих. Word и Excel окна (sheet.office, #1911) собирает
 * memo_file_office.js; data-printable — лист, который можно напечатать как есть.
 *   window.NecturnMemoSheets.load(адрес, signal) — узлы листов, картинки загружены; файл не пришёл,
 *   сессия кончилась или загрузку прервали — исключение.
 * Тексты — ответ сервера, всё через textContent.
 */
(function () {
  "use strict";

  var template = document.querySelector("[data-sheet-template]");
  var running = document.querySelector(".memo-paper-running");
  if (!template || !running) return;
  /* Номер записки внизу страницы — строкой CSS (memo_print_files.css). */
  document.documentElement.style.setProperty("--memo-running", JSON.stringify(running.textContent));

  function loaded(image) {
    return new Promise(function (done, failed) {
      image.addEventListener("load", done);
      image.addEventListener("error", function () { failed(new Error("broken image")); });
    });
  }

  function pictureUrl(base64, type) {
    var bytes = Uint8Array.from(atob(base64), function (c) { return c.charCodeAt(0); });
    return URL.createObjectURL(new Blob([bytes], { type: type }));
  }

  async function sheetNode(sheet) {
    /* importNode, а не cloneNode: в документе самого <template> картинки не загружаются. */
    var node = document.importNode(template.content, true).firstElementChild;
    var image = node.querySelector("[data-sheet-image]");
    node.querySelector("[data-sheet-mark]").textContent = sheet.mark;
    node.querySelector("[data-sheet-name]").textContent = sheet.name;
    if (sheet.office) return window.NecturnMemoOffice.fill(node, sheet);
    if (!sheet.image) {
      image.remove();
      node.querySelector("[data-sheet-note]").textContent = sheet.note;
      return node;
    }
    node.querySelector("[data-sheet-note]").remove();
    node.dataset.printable = "";
    var ready = loaded(image);
    image.alt = sheet.mark;
    image.src = pictureUrl(sheet.image, sheet.image_type);
    await ready;
    if (image.naturalWidth > image.naturalHeight) node.classList.add("memo-file-wide");
    return node;
  }

  async function load(href, signal) {
    var response = await fetch(href, { cache: "no-store", signal: signal });
    if (!response.ok) throw new Error("no sheets");
    var answer = await response.json(); // сессия кончилась — придёт страница входа, не JSON
    var nodes = await Promise.all(answer.sheets.map(sheetNode));
    signal.throwIfAborted();
    return nodes;
  }

  window.NecturnMemoSheets = { load: load, pictureUrl: pictureUrl };
})();
