/* Несохранённое в карточке «Сотрудников» не пропадает молча (#1813).
 *
 * В карточке четыре формы, у каждой своя кнопка: имя, должность, этап, уровень и службы.
 * После действия страница перезагружается (`TeamList.reload`) — введённое в соседней
 * форме при этом терялось. Здесь:
 * - `stop(form)` — в отправляемой форме менять нечего, а в соседней есть правка: нажата
 *   не та кнопка. Запроса и перезагрузки нет, под соседней формой — её строка
 *   `data-unsaved` (текст из шаблона);
 * - `keep(cardId, saved)` / `restore()` — перезагрузка нужна: правки соседних форм
 *   переживают её в sessionStorage и возвращаются в поля с той же строкой.
 *
 * Пароль не хранится никогда: его вводят заново. Правка — отличие от значения, с которым
 * поле пришло с сервера. Грузится раньше team_list.js и team.js.
 */
(function () {
  "use strict";

  var KEY = "team-unsaved";
  var FORMS = ["[data-name-form]", "[data-job-title-form]", "[data-memo-stage-form]", "[data-access-form]"];

  /* Поля формы, кроме пароля и кнопок. */
  function fields(form) {
    return Array.prototype.filter.call(form.elements, function (field) {
      return field.matches("input, select") && field.type !== "password";
    });
  }

  function changed(field) {
    if (field.type === "checkbox") return field.checked !== field.defaultChecked;
    if (field.tagName === "SELECT") {
      var initial = Array.prototype.find.call(field.options, function (option) {
        return option.defaultSelected;
      }) || field.options[0];
      return Boolean(initial) && field.value !== initial.value;
    }
    return field.value !== field.defaultValue;
  }

  function dirty(form) {
    return fields(form).some(changed);
  }

  /* Формы карточки с правкой, кроме `except`. */
  function unsaved(card, except) {
    return Array.prototype.filter.call(card.querySelectorAll(FORMS.join(", ")), function (form) {
      return form !== except && dirty(form);
    });
  }

  function show(forms) {
    forms.forEach(function (form) { form.querySelector("[data-unsaved]").hidden = false; });
    if (forms.length) forms[0].querySelector("[data-unsaved]").scrollIntoView({ block: "center" });
  }

  /* true — отправлять нечего, показано, что не сохранено. */
  function stop(form) {
    if (dirty(form)) return false;
    var others = unsaved(form.closest("[data-card]"), form);
    show(others);
    return others.length > 0;
  }

  /* `saved` — форма, которую только что сохранили: её значения уже на сервере. Хранится
   * только изменённое: остальное после перезагрузки — свежее с сервера. */
  function keep(cardId, saved) {
    var forms = unsaved(document.getElementById(cardId), saved).map(function (form) {
      return {
        form: FORMS.find(function (selector) { return form.matches(selector); }),
        fields: fields(form).filter(changed).map(function (field) {
          return { name: field.name, type: field.type, value: field.value, checked: field.checked };
        })
      };
    });
    if (forms.length) sessionStorage.setItem(KEY, JSON.stringify({ card: cardId, forms: forms }));
  }

  /* Галочки служб носят одно имя — их различает значение. */
  function put(form, item) {
    var field = fields(form).find(function (candidate) {
      return candidate.name === item.name && candidate.type === item.type &&
        (item.type !== "checkbox" || candidate.value === item.value);
    });
    if (!field) return;
    if (item.type === "checkbox") field.checked = item.checked;
    else field.value = item.value;
    /* Как правка руками: откроется поле пароля, блок служб встанет под уровень. */
    if (changed(field)) field.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function restore() {
    var kept = null;
    try {
      kept = JSON.parse(sessionStorage.getItem(KEY) || "null");
      sessionStorage.removeItem(KEY);
    } catch (error) {
      /* хранилище закрыто — возвращать нечего */
    }
    var card = kept && document.getElementById(kept.card);
    if (!card) return;
    kept.forms.forEach(function (item) {
      var form = card.querySelector(item.form);
      if (form) item.fields.forEach(function (field) { put(form, field); });
    });
    show(unsaved(card, null));
  }

  /* Вернули прежнее значение — сохранять нечего, строка уходит. */
  document.querySelectorAll(FORMS.join(", ")).forEach(function (form) {
    function settle() {
      if (!dirty(form)) form.querySelector("[data-unsaved]").hidden = true;
    }
    form.addEventListener("input", settle);
    form.addEventListener("change", settle);
  });

  window.TeamUnsaved = { stop: stop, keep: keep, restore: restore };
})();
