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
 * Ctrl/⌘-клик и браузер без <dialog> — обычная ссылка.
 *
 * Закрывают крестик, нажатие мимо фото, Esc и «Назад»: открытое окно — шаг в истории (канон —
 * team_list.js). Любой путь ведёт к событию close, уборка — только там. Страница под окном не
 * перезагружается: черновик и место прокрутки остаются.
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
  var file = null;
  var loading = null; // AbortController документа, который сейчас читается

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
      if (!response.ok || sent.indexOf("attachment") !== 0) throw new Error("not a file");
      var blob = await response.blob();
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

  function open(link) {
    var name = link.dataset.fileName || link.textContent.trim();
    title.textContent = name;
    show(msg.msgLoading);
    dialog.showModal();
    history.pushState({ fileViewer: true }, "");
    if (link.dataset.fileView === "photo") openPhoto(link.href, name);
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
    }
  });

  document.addEventListener("click", function (event) {
    var link = event.target.closest("[data-file-view]");
    if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey) return;
    if (link.dataset.fileView !== "photo" && !iphoneApp) return;
    event.preventDefault();
    open(link);
  });

  dialog.addEventListener("click", function (event) {
    if (event.target === dialog || event.target.closest("[data-viewer-close]")) dialog.close();
  });

  dialog.addEventListener("close", function () {
    if (loading) loading.abort();
    loading = file = null;
    photo.removeAttribute("src");
    photo.hidden = ready.hidden = true;
    show("");
    unzoom();
    if (isStep(history.state)) history.back();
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
