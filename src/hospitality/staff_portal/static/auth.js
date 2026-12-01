/* Страницы до входа (кабинет v3, #637): кнопка-глаз «Показать пароль» и одна
 * отправка формы на двойное нажатие (#1222).
 *
 * Разметки JS не рисует: кнопка — в _auth_fields.html со спрятанным `hidden`,
 * здесь её показывают и ведут (канон shell.js). Без JS кнопки нет, поле — как
 * обычное. Перед отправкой формы пароль снова скрывается: менеджер паролей
 * браузера узнаёт поле пароля по type="password" и иначе не предложит его
 * сохранить.
 *
 * Ссылки приглашения и нового пароля одноразовые: вторая отправка той же формы
 * показала бы «Ссылка больше не действует» тому, кто только что вошёл.
 */
(function () {
  "use strict";

  var SHOW = "Показать пароль";
  var HIDE = "Скрыть пароль";

  function setShown(button, input, shown) {
    input.type = shown ? "text" : "password";
    button.toggleAttribute("data-shown", shown);
    button.setAttribute("aria-label", shown ? HIDE : SHOW);
    button.title = shown ? HIDE : SHOW;
  }

  document.querySelectorAll("[data-password-toggle]").forEach(function (button) {
    var input = document.getElementById(button.getAttribute("aria-controls"));
    if (!input) return;
    button.hidden = false;
    button.addEventListener("click", function () {
      setShown(button, input, input.type === "password");
      input.focus();
    });
    if (input.form) {
      input.form.addEventListener("submit", function () {
        setShown(button, input, false);
      });
    }
  });

  /* Страница после отправки не ушла (сеть пропала, загрузку остановили) —
   * кнопка снова живая. Много больше ответа сервера: раньше него вторая
   * отправка вернула бы «Ссылка больше не действует». */
  var STUCK_MS = 20000;

  document.querySelectorAll(".auth-card form").forEach(function (form) {
    var sending = false;
    var timer = null;

    function setSending(value) {
      sending = value;
      window.clearTimeout(timer);
      timer = value ? window.setTimeout(function () { setSending(false); }, STUCK_MS) : null;
      form.querySelectorAll('button[type="submit"]').forEach(function (button) {
        button.disabled = value;
      });
    }

    setSending(false); /* Firefox помнит выключенную кнопку через перезагрузку. */
    form.addEventListener("submit", function (event) {
      if (sending) event.preventDefault();
      else setSending(true);
    });
    /* Только возврат из памяти браузера («Назад»): обычный pageshow приходит и
     * после отправки, если страница ещё догружалась. */
    window.addEventListener("pageshow", function (event) {
      if (event.persisted) setSending(false);
    });
  });
})();
