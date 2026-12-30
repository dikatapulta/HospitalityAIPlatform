/* Просмотр файла поверх страницы (#1782; templates/_file_viewer.html).
 *
 * В кабинете со значка на экране «Домой» у iPhone нет ни «Назад», ни «Готово»: файл, открытый
 * своим адресом, занимает всё приложение, и выйти можно, только закрыв его (ошибки WebKit
 * 236943 и 290847 — и у картинки, и у скачивания). Поэтому ссылка [data-file-view]:
 *   photo — фото в этом окне, на любом устройстве;
 *   file — документ. Браузер скачивает его сам, как раньше; в приложении iPhone — окно: файл
 *     читается fetch'ем (выдача прежняя: `attachment`, `no-store`), а «Открыть или сохранить»
 *     отдаёт его системному меню «Поделиться». Меню — отдельным нажатием, когда файл уже здесь:
 *     iPhone открывает его только сразу за касанием, а загрузка бывает дольше.
 * На карточке отправленной записки у ссылки есть data-sheets-href: фото и PDF открываются листами
 * с пометкой (memo_file_sheets.js, #1907), Word и Excel — упрощённым видом с той же пометкой
 * (memo_file_office.js, #1911) на любом устройстве, рядом с крестиком —
 *   «Печать» — окно печати браузера, на бумаге только эти листы: их копия стоит на странице рядом
 *     с окном, а класс memo-file-only на <html> прячет остальное (memo_print_files.css). Само окно
 *     не печатается: <dialog> поверх страницы стоит вне потока, и своей ориентации листа у него
 *     нет. В приложении iPhone кнопки нет: window.print там молча ничего не делает (по отчётам
 *     разработчиков — ошибка WebKit 327504), а во вкладке Safari печатает. Что печатать нельзя
 *     (причина вместо файла, Excel), — без data-printable, и кнопки тоже нет;
 *   «Скачать» — исходный файл; в приложении iPhone — то же меню «Поделиться», что у документа.
 * Листы помнит страница: повторное нажатие их не запрашивает.
 * Ctrl/⌘-клик и браузер без <dialog> — обычная ссылка.
 *
 * Закрывают крестик, нажатие мимо фото, Esc и «Назад»: открытое окно — шаг в истории (канон —
 * team_list.js). Любой путь ведёт к событию close, уборка — только там. Страница под окном не
 * перезагружается: черновик и место прокрутки остаются. Место прокрутки окно помнит само и
 * возвращает при закрытии: Safari после «Печати» сбрасывает его в начало — на бумаге карточки нет,
 * и страница на время печати короче (#1927).
 */
(function () {
  "use strict";

  var dialog = document.querySelector("[data-file-viewer]");
  if (!dialog || !dialog.showModal) return;
  var bar = dialog.querySelector("[data-viewer-bar]");
  var title = dialog.querySelector("[data-viewer-title]");
  var photo = dialog.querySelector("[data-viewer-photo]");
  var ready = dialog.querySelector("[data-viewer-ready]");
  var status = dialog.querySelector("[data-viewer-status]");
  var msg = dialog.dataset;
  var view = window.visualViewport;
  var iphoneApp = navigator.standalone === true;
  var pages = dialog.querySelector("[data-viewer-pages]"); // листы — только на карточке записки
  var printButton = dialog.querySelector("[data-viewer-print]");
  var download = dialog.querySelector("[data-viewer-download]");
  var paper = document.querySelector("[data-viewer-paper]");
  /* maxTouchPoints: приложение из Dock на Mac — тоже standalone, а печатать умеет. */
  var canPrint = !(iphoneApp && navigator.maxTouchPoints > 0);
  var drawn = new Map(); // адрес листов → листы
  var file = null;
  var loading = null; // AbortController документа, который сейчас читается
  var scrolled = 0; // место прокрутки страницы под окном, когда его открыли

  function show(text) {
    status.textContent = text;
    status.hidden = !text;
  }

  function isStep(state) { return Boolean(state && state.fileViewer); }

  function openPhoto(href, name) {
    photo.alt = name;
    photo.src = href;
  }

  async function openFile(href, name) {
    var mine = (loading = new AbortController());
    try {
      var response = await fetch(href, { cache: "no-store", signal: mine.signal });
      /* Сессия кончилась — вместо файла придёт страница входа, тоже с кодом 200. */
      var sent = response.headers.get("Content-Disposition") || "";
      var blob = await response.blob();
      var isFile = sent.indexOf("attachment") === 0 || blob.type.indexOf("image/") === 0;
      if (!response.ok || !isFile) throw new Error("not a file");
      var loaded = new File([blob], name, { type: blob.type });
      if (!navigator.canShare || !navigator.canShare({ files: [loaded] })) throw new Error("no share");
      if (loading !== mine) return;
      file = loaded;
      show("");
      ready.hidden = false;
    } catch (error) {
      if (loading === mine) show(msg.msgFailed);
    }
  }

  async function openSheets(href) {
    var mine = (loading = new AbortController());
    document.documentElement.classList.add("memo-file-only");
    show(msg.msgPreparing);
    try {
      var nodes = drawn.get(href) || await window.NecturnMemoSheets.load(href, mine.signal);
      drawn.set(href, nodes);
      if (loading !== mine) return;
      pages.replaceChildren.apply(pages, nodes);
      if (canPrint) {
        paper.replaceChildren.apply(paper, nodes.map(window.NecturnMemoOffice.paper));
      }
      await Promise.all(Array.from(paper.querySelectorAll("img"), loadedCopy));
      if (loading !== mine) return;
      show("");
      showPages();
      printButton.hidden = !paper.querySelector("[data-printable]");
    } catch (error) {
      if (loading === mine) show(msg.msgFailed);
    }
  }

  function loadedCopy(image) {
    return image.complete || new Promise(function (done) { image.onload = image.onerror = done; });
  }

  /* Фокус — на листах: стрелки, пробел и PageDown прокручивают их сразу. */
  function showPages() {
    pages.hidden = false;
    pages.scrollTop = 0;
    pages.focus();
  }

  function sheetsOf(link) {
    return pages && window.NecturnMemoSheets ? link.dataset.sheetsHref : null;
  }

  function open(link) {
    var name = link.dataset.fileName || link.textContent.trim();
    var sheets = sheetsOf(link);
    title.textContent = name;
    show(msg.msgLoading);
    if (sheets) {
      download.href = link.href;
      /* Документ и так приходит вложением со своим именем, а фото открылось бы новой вкладкой. */
      if (link.dataset.fileView === "photo") download.download = name;
      else download.removeAttribute("download");
      download.hidden = false;
    }
    scrolled = window.scrollY;
    dialog.showModal();
    history.pushState({ fileViewer: true }, "");
    if (sheets) openSheets(sheets);
    else if (link.dataset.fileView === "photo") openPhoto(link.href, name);
    else openFile(link.href, name);
  }

  photo.addEventListener("load", function () {
    show("");
    photo.hidden = false;
  });
  photo.addEventListener("error", function () {
    if (photo.getAttribute("src")) show(msg.msgFailed);
  });

  dialog.querySelector("[data-viewer-share]").addEventListener("click", async function () {
    show("");
    try {
      await navigator.share({ files: [file] });
    } catch (error) {
      /* AbortError — человек сам закрыл меню. */
      if (error.name !== "AbortError" && dialog.open) show(msg.msgShareFailed);
      if (error.name !== "AbortError") return;
    }
    if (dialog.open && pages && pages.childElementCount) { // из листов — обратно к листам
      ready.hidden = true;
      showPages();
    }
  });

  if (pages) {
    printButton.addEventListener("click", function () { window.print(); });
    download.addEventListener("click", function (event) {
      if (!iphoneApp) return;
      event.preventDefault();
      loading.abort();
      pages.hidden = ready.hidden = true;
      show(msg.msgLoading);
      openFile(download.href, title.textContent);
    });
  }

  document.addEventListener("click", function (event) {
    var link = event.target.closest("[data-file-view]");
    if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey) return;
    if (link.dataset.fileView !== "photo" && !sheetsOf(link) && !iphoneApp) return;
    event.preventDefault();
    open(link);
  });

  dialog.addEventListener("click", function (event) {
    var beside = event.target === dialog || event.target === pages;
    if (beside || event.target.closest("[data-viewer-close]")) dialog.close();
  });

  dialog.addEventListener("close", function () {
    if (loading) loading.abort();
    loading = file = null;
    photo.removeAttribute("src");
    photo.hidden = ready.hidden = true;
    if (pages) {
      pages.hidden = printButton.hidden = download.hidden = true;
      pages.replaceChildren();
      paper.replaceChildren();
      document.documentElement.classList.remove("memo-file-only");
    }
    show("");
    unzoom();
    if (isStep(history.state)) history.back();
    if (window.scrollY !== scrolled) window.scrollTo(0, scrolled);
  });

  window.addEventListener("popstate", function () {
    if (dialog.open && !isStep(history.state)) dialog.close();
  });
  /* Страницу перезагрузили при открытом окне — шаг истории без окна. */
  if (isStep(history.state)) history.replaceState(null, "");

  /* Клавиши — окну: Esc и Tab под ним слушают окна каркаса (app_windows.js). */
  window.addEventListener("keydown", function (event) {
    if (dialog.open) event.stopPropagation();
  }, true);

  /* Фото увеличили пальцами: крестик уехал бы за край — полоса идёт за видимой частью экрана. */
  function pinBar() {
    bar.style.transform = view.scale > 1.01
      ? "translate(" + view.offsetLeft + "px, " + view.offsetTop + "px) scale(" + 1 / view.scale + ")"
      : "";
  }
  if (view) {
    view.addEventListener("resize", pinBar);
    view.addEventListener("scroll", pinBar);
  }

  /* Закрыли увеличенное фото — страница под ним возвращается к обычному размеру. */
  function unzoom() {
    if (!view || view.scale <= 1.01) return;
    var meta = document.querySelector("meta[name=viewport]");
    var usual = meta.content;
    meta.content = usual + ", maximum-scale=1";
    setTimeout(function () { meta.content = usual; }, 100);
  }
})();
