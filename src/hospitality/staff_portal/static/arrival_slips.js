/* Листки по броням (spec 0101 §5): печать открывается сама — человек уже нажал «Листки на
 * сегодня»; кнопка повторяет её, если окно печати закрыли или бумага замялась. */
(function () {
  "use strict";

  var button = document.querySelector("[data-print-slips]");
  if (!button) return;
  button.addEventListener("click", function () { window.print(); });
  window.addEventListener("load", function () { window.print(); });
})();
