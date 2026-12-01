/* «Архив» хранителя (spec 0088 §3; templates/memo_archive.html, memos_archive_api.py):
 * «Скачать архив» → окно подтверждения (static/memo_confirm.js, путь archive/<месяц>) →
 * ответ файлом: сохранить и показать сумму SHA-256. Страница не перезагружается — сумма
 * осталась бы непрочитанной; строка выгрузки появится при следующем открытии.
 */
(function () {
  "use strict";

  document.querySelectorAll("[data-archive-month]").forEach(function (row) {
    var button = row.querySelector("[data-archive-download]");
    var done = row.querySelector("[data-archive-done]");
    var month = row.dataset.month;
    button.addEventListener("click", async function () {
      button.disabled = true;
      try {
        var file = await window.NecturnMemoConfirm.run("archive/" + month, { kind: "archive" });
        if (!file) return;
        var link = document.createElement("a");
        link.href = URL.createObjectURL(file.blob);
        link.download = "архив-записок-" + month + ".zip";
        document.body.appendChild(link);
        link.click();
        link.remove();
        // Не сразу: часть браузеров читает файл уже после нажатия.
        window.setTimeout(function () { URL.revokeObjectURL(link.href); }, 60000);
        row.querySelector("[data-archive-sum]").textContent = file.sha256;
        done.hidden = false;
        var notYet = row.querySelector("[data-archive-not-yet]");
        if (notYet) notYet.hidden = true;
      } finally {
        button.disabled = false;
      }
    });
  });
})();
