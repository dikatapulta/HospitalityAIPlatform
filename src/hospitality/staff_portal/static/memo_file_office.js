/* Word и Excel в окне просмотра карточки записки (spec 0077 §5.2, #1911): упрощённый вид из ответа
 * сервера (memos_office_view.py) — абзацы, таблицы и листы. Файл принёс человек, поэтому разметки
 * в ответе нет: каждый кусок ложится в страницу через textContent, ссылок и адресов из файла нет.
 *   window.NecturnMemoOffice.fill(node, sheet) — заполнить лист (_memo_file_sheet.html);
 *   window.NecturnMemoOffice.paper(node) — копия для бумаги. Word печатается тем же видом, но
 *     только там, где пометку на каждой странице ставит сам браузер (класс memo-paged, Chromium
 *     131+); иначе и у Excel — таблица шире листа — на бумаге слова, как напечатать файл.
 * Грузится после memo_file_sheets.js; вид — static/memo_file_office.css.
 */
(function () {
  "use strict";

  var WRAPS = [["bold", "b"], ["italic", "i"], ["strike", "s"], ["sup", "sup"], ["sub", "sub"]];
  var root = document.documentElement;

  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  /* --- Word --- */

  function runNode(run, pictures) {
    if (run.image !== undefined) {
      var image = make("img", "office-picture");
      image.alt = "Картинка из файла";
      if (run.width) image.width = run.width;
      image.src = pictures[run.image];
      return image;
    }
    if (run.note) return make("span", "office-note", run.text);
    var node = document.createTextNode(run.text);
    WRAPS.forEach(function (pair) { if (run[pair[0]]) node = wrap(pair[1], node); });
    return run.change ? wrap(run.change, node) : node;
  }

  function wrap(tag, inner) {
    var node = make(tag);
    node.append(inner);
    return node;
  }

  function paragraph(item, pictures) {
    var node = make("p", item.level ? "office-heading office-heading-" + item.level : "");
    if (item.level) {
      node.setAttribute("role", "heading");
      node.setAttribute("aria-level", item.level + 2);
    }
    if (item.align) node.classList.add("office-" + item.align);
    if (item.marker) {
      if (item.indent) {
        node.classList.add("office-item");
        node.style.setProperty("--office-indent", item.indent);
      }
      node.append(make("span", "office-marker", item.marker), " ");
    }
    item.runs.forEach(function (run) { node.append(runNode(run, pictures)); });
    if (!item.runs.length && !item.marker) node.append(make("br"));
    return node;
  }

  function table(item, pictures) {
    var body = make("tbody");
    item.rows.forEach(function (cells) {
      var row = body.appendChild(make("tr"));
      cells.forEach(function (cell) {
        var node = row.appendChild(make("td"));
        node.colSpan = cell.cols || 1;
        node.rowSpan = cell.rows || 1;
        addBlocks(node, cell.blocks, pictures);
      });
    });
    var box = make("div", "office-scroll");
    box.append(wrap("table", body));
    return box;
  }

  function frame(item, pictures) {
    var node = make("section", "office-frame");
    node.append(make("p", "office-frame-title", item.title));
    addBlocks(node, item.blocks, pictures);
    return node;
  }

  function addBlocks(parent, blocks, pictures) {
    var build = { p: paragraph, table: table, frame: frame };
    blocks.forEach(function (item) { parent.append(build[item.type](item, pictures)); });
  }

  /* --- Excel --- */

  function gridCell(cell) {
    if (typeof cell === "string") return make("td", "", cell);
    var node = make("td", cell.number ? "office-number" : "");
    node.colSpan = cell.cols || 1;
    node.rowSpan = cell.rows || 1;
    /* Куски разного вида: зачёркнутая часть суммы остаётся зачёркнутой. */
    (cell.runs || [cell]).forEach(function (piece) {
      var inner = cell.note ? make("span", "office-note", piece.text) : document.createTextNode(piece.text);
      if (piece.strike) inner = wrap("s", inner);
      if (piece.bold) inner = wrap("b", inner);
      node.append(inner);
    });
    return node;
  }

  function sheetPictures(sheet, office, pictures) {
    var box = make("div", "office-sheet-pictures");
    sheet.pictures.forEach(function (item) {
      var figure = box.appendChild(make("figure", "office-sheet-picture"));
      var image = figure.appendChild(make("img", "office-picture"));
      image.alt = "Картинка из файла";
      if (item.width) image.width = item.width;
      image.src = pictures[item.image];
      if (item.place) {
        figure.append(make("figcaption", "", office.picture_place.replace("{place}", item.place)));
      }
    });
    return box;
  }

  function grid(sheet) {
    var node = make("table", "office-grid");
    var head = node.appendChild(make("thead")).appendChild(make("tr"));
    head.append(make("th"));
    sheet.columns.forEach(function (letters) { head.append(make("th", "", letters)); });
    var body = node.appendChild(make("tbody"));
    sheet.rows.forEach(function (row) {
      var line = body.appendChild(make("tr"));
      line.append(make("th", "", row.number));
      row.cells.forEach(function (cell) { line.append(gridCell(cell)); });
    });
    return node;
  }

  function book(sheets, office, pictures) {
    var parts = sheets.map(function (sheet) {
      var part = make("section", "office-sheet");
      part.append(make("p", "office-sheet-name", sheet.name));
      part.append(sheet.rows.length ? grid(sheet) : make("p", "office-empty", office.empty));
      if (sheet.pictures) part.append(sheetPictures(sheet, office, pictures));
      return part;
    });
    if (parts.length < 2) return parts;
    var tabs = make("div", "office-tabs");
    tabs.setAttribute("role", "group");
    tabs.setAttribute("aria-label", office.sheets_label);
    parts.forEach(function (part, place) {
      var tab = make("button", "office-tab", sheets[place].name);
      tab.type = "button";
      tab.addEventListener("click", function () { part.scrollIntoView({ block: "start" }); });
      tabs.append(tab);
    });
    return [tabs].concat(parts);
  }

  /* --- Лист --- */

  function fill(node, sheet) {
    var office = sheet.office;
    var word = office.document.kind === "word";
    node.querySelector("[data-sheet-image]").remove();
    node.querySelector("[data-sheet-note]").remove();
    node.classList.add(word ? "memo-file-word" : "memo-file-table");
    var notice = make("div", "office-notice");
    notice.append(make("p", "office-hint", office.hint));
    office.gaps.forEach(function (line) { notice.append(make("p", "", line)); });
    node.append(notice);
    var pictures = office.images.map(function (image) {
      return window.NecturnMemoSheets.pictureUrl(image, "image/webp");
    });
    if (word) {
      addBlocks(node, office.document.blocks || [], pictures);
      if (!office.document.blocks) node.append(make("p", "office-empty", office.empty));
    } else {
      node.append.apply(node, book(office.document.sheets || [], office, pictures));
    }
    if (word && root.classList.contains("memo-paged")) node.dataset.printable = "";
    node.dataset.paperMark = office.paper_mark;
    node.dataset.paperNote = sheet.note;
    return node;
  }

  function paper(node) {
    var asIs = node.dataset.paperNote === undefined || node.dataset.printable !== undefined;
    var copy = node.cloneNode(asIs);
    /* Здесь, а не в fill: собранный лист страница помнит, а файлов в записке несколько. */
    if (node.dataset.paperMark) {
      root.style.setProperty("--memo-office-mark", JSON.stringify(node.dataset.paperMark));
    }
    if (asIs) return copy;
    copy.className = "memo-file-sheet";
    [".memo-file-mark", ".memo-file-name"].forEach(function (part) {
      copy.append(node.querySelector(part).cloneNode(true));
    });
    copy.append(make("p", "memo-file-note", node.dataset.paperNote));
    return copy;
  }

  window.NecturnMemoOffice = { fill: fill, paper: paper };
})();
