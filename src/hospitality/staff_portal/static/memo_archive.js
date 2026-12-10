/* «Архив» хранителя (spec 0088 §3; templates/memo_archive.html, memos_archive_api.py):
 * «Скачать архив» → окно подтверждения (static/memo_confirm.js, путь archive/<месяц>) →
 * ответ файлом: сохранить и показать сумму SHA-256. Страница не перезагружается — сумма
 * осталась бы непрочитанной; строка выгрузки появится при следующем открытии.
 * «Выгрузка за период» (§3.1, #1396) — та же цепочка по пути archive/selection, даты и отбор —
 * в намерении; пустое поле отбора — null, «все».
 */
(function () {
  "use strict";

  async function download(box, button, path, intent, name) {
    button.disabled = true;
    try {
      var file = await window.NecturnMemoConfirm.run(path, intent);
      if (!file) return;
      var link = document.createElement("a");
      link.href = URL.createObjectURL(file.blob);
      link.download = name;
      document.body.appendChild(link);
      link.click();
      link.remove();
      // Не сразу: часть браузеров читает файл уже после нажатия.
      window.setTimeout(function () { URL.revokeObjectURL(link.href); }, 60000);
      box.querySelector("[data-archive-sum]").textContent = file.sha256;
      box.querySelector("[data-archive-done]").hidden = false;
      var notYet = box.querySelector("[data-archive-not-yet]");
      if (notYet) notYet.hidden = true;
    } finally {
      button.disabled = false;
    }
  }

  document.querySelectorAll("[data-archive-month]").forEach(function (row) {
    var button = row.querySelector("[data-archive-download]");
    var month = row.dataset.month;
    button.addEventListener("click", function () {
      download(row, button, "archive/" + month, { kind: "archive" }, "архив-записок-" + month + ".zip");
    });
  });

  var form = document.querySelector("[data-archive-selection]");
  if (!form) return;
  var error = form.querySelector("[data-selection-error]");
  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var field = function (name) { return form.elements[name].value || null; };
    var start = field("start");
    var end = field("end");
    error.hidden = !(start && end && start > end);
    error.textContent = error.hidden ? "" : error.dataset.badPeriod;
    if (!start || !end || !error.hidden) return;
    var intent = {
      kind: "archive",
      start: start,
      end: end,
      service_key: field("service_key"),
      template_key: field("template_key"),
      status: field("status")
    };
    var button = form.querySelector("[data-archive-download]");
    download(form, button, "archive/selection", intent, "выгрузка-записок-" + start + "-" + end + ".zip");
  });
})();
