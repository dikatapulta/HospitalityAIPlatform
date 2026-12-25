/* Лист печати передачи смены (spec 0103 §8, #1563; templates/handover_print.html).
 *
 * ?auto=1 — открыть окно печати, когда страница загрузилась (кнопки «Печать» и «Зафиксировать
 * и напечатать» ведут сюда с ним). Из адреса метка уходит: обновление страницы окна не открывает,
 * а новое нажатие «Печать» — снова переход, и лист собирается с нынешним временем.
 * Бланк [data-fit] обязан поместиться на одну страницу: раскладка рассчитана на три банка
 * и нынешние купюры, а отель вправе задать больше — тогда лист целиком ужимается (zoom).
 */
(function () {
  "use strict";

  var PAGE_MM = 287; // A4 без запаса 10 мм: принтер короче листа выносил лишнее на вторую (#469)

  document.querySelectorAll("[data-fit]").forEach(function (sheet) {
    var mm = sheet.offsetWidth / 210; // ширина листа — ровно 210 мм
    var height = sheet.offsetHeight / mm;
    if (height > PAGE_MM) sheet.style.zoom = (PAGE_MM / height).toFixed(3);
  });

  var url = new URL(window.location.href);
  if (url.searchParams.get("auto") !== "1") return;
  url.searchParams.delete("auto");
  window.history.replaceState(null, "", url.toString());
  window.addEventListener("load", function () { window.print(); });
})();
