/* Листки по броням (spec 0101 §5) и лист QR на все номера панели оператора (spec 0097 §6):
 * печать открывается сама — человек уже нажал «Листки на сегодня» или «Лист QR»; кнопка
 * повторяет её, если окно печати закрыли или бумага замялась. */
(function () {
  "use strict";

  var button = document.querySelector("[data-print-slips]");
  if (!button) return;
  button.addEventListener("click", function () { window.print(); });
  window.addEventListener("load", function () { window.print(); });
})();
