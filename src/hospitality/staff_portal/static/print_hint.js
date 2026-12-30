/* Печать в приложении iPhone со значка «Домой» (#1927; templates/_print_hint.html).
 *
 * window.print там молча ничего не делает, поэтому кнопки печати [data-prints] прячутся, а на месте
 * первой из каждой группы (общий родитель) встаёт подсказка из <template data-print-hint>: откройте
 * страницу в Safari. В строке кнопок она занимает всю ширину (.print-hint, styles.css). «Скопировать ссылку» кладёт адрес страницы в буфер; не вышло — показывает его
 * текстом, чтобы выделить пальцем. Приложение iPhone узнаётся, как в file_viewer.js:
 * navigator.standalone и касания (приложение из Dock на Mac — тоже standalone, а печатать умеет).
 * Остальным устройствам скрипт ничего не делает.
 */
(function () {
  "use strict";

  if (!(navigator.standalone === true && navigator.maxTouchPoints > 0)) return;
  var blank = document.querySelector("template[data-print-hint]");
  if (!blank) return;

  function hint() {
    var box = blank.content.firstElementChild.cloneNode(true);
    var status = box.querySelector("[data-print-hint-status]");
    box.querySelector("[data-print-hint-copy]").addEventListener("click", async function () {
      var address = window.location.href;
      try {
        await navigator.clipboard.writeText(address);
        status.textContent = status.dataset.copied;
      } catch (error) {
        status.textContent = status.dataset.failed + " " + address;
      }
      status.hidden = false;
    });
    return box;
  }

  var groups = [];
  document.querySelectorAll("[data-prints]").forEach(function (button) {
    button.hidden = true;
    if (groups.indexOf(button.parentNode) >= 0) return;
    groups.push(button.parentNode);
    button.parentNode.insertBefore(hint(), button);
  });
})();
