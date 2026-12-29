/* Панель оператора, шаг «Менеджер» (spec 0097 §4 п. 5): «Поделиться» и «Скопировать»
 * у свежей ссылки-приглашения. Контракт — шапка operator_manager.html: блок
 * [data-operator-invite], поле [data-invite-link], кнопки [data-invite-share] и
 * [data-invite-copy] в [data-invite-actions], строка [data-invite-status]. Без скрипта
 * кнопки скрыты, а ссылку выделяют и копируют из поля. «Поделиться» без системного листа
 * (браузер компьютера) копирует, как «Скопировать» — как у «Сотрудников» (team.js). */
(function () {
  "use strict";

  document.querySelectorAll("[data-operator-invite]").forEach(function (block) {
    var link = block.querySelector("[data-invite-link]");
    var status = block.querySelector("[data-invite-status]");
    var actions = block.querySelector("[data-invite-actions]");

    async function copy() {
      try {
        await navigator.clipboard.writeText(link.value);
        status.textContent = "Ссылка скопирована.";
      } catch (error) {
        link.select();
        status.textContent = "Скопируйте ссылку вручную — доступ к буферу обмена закрыт.";
      }
    }

    actions.hidden = false;
    actions.addEventListener("click", async function (event) {
      if (event.target.closest("[data-invite-share]") && navigator.share) {
        try {
          await navigator.share({ title: "Приглашение в кабинет", text: link.value });
        } catch (error) {
          /* Оператор закрыл системный лист — это не ошибка. */
        }
      } else if (event.target.closest("[data-invite-share], [data-invite-copy]")) {
        await copy();
      }
    });
  });
})();
