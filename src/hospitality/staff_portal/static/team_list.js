/* Список «Сотрудников» и карточки поверх него (#1395).
 *
 * Строка списка — имя, должность, логин и вход; «Изменить» открывает карточку человека
 * окном кабинета (app_windows.js — канон окон, #636). Карточка живёт в истории
 * браузера: «Назад» телефона закрывает её, а не уводит со страницы, а список
 * остаётся на том же месте. После действия team.js перезагружает страницу через
 * `TeamList.reload()` — карточка открывается снова, уже со свежими данными:
 * поправить должность, а потом этап, не ища человека заново. Поиск — на лету,
 * по имени, второй строке и логину (`data-search` из шаблона), все слова запроса.
 * Разметки JS не рисует — контракт селекторов в шапке team.html.
 */
(function () {
  "use strict";

  var windows = window.StaffWindows;
  var REOPEN_KEY = "team-card";
  var cards = Array.prototype.slice.call(document.querySelectorAll("[data-card]"));

  function openId() {
    if (!windows) return null;
    for (var i = 0; i < cards.length; i++) {
      if (windows.isOpen(cards[i].id)) return cards[i].id;
    }
    return null;
  }

  function cardState(state) {
    return state && state.teamCard ? state.teamCard : null;
  }

  /* `push` — шаг в истории: «Назад» закроет карточку. */
  function openCard(id, from, push) {
    if (!windows || !windows.open(id, from)) return;
    if (push) history.pushState({ teamCard: id }, "");
  }

  cards.forEach(function (card) {
    card.addEventListener("staff-window-open", function () {
      card.querySelector("[data-card-status]").hidden = true;
    });
    /* «×», Esc, щелчок мимо — убрать шаг карточки из истории. */
    card.addEventListener("staff-window-close", function () {
      if (cardState(history.state)) history.back();
    });
  });

  window.addEventListener("popstate", function () {
    var wanted = cardState(history.state);
    if (openId() && openId() !== wanted) windows.close();
    if (wanted && !openId()) openCard(wanted, null, false);
  });

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-card-open]");
    if (button) openCard(button.dataset.cardOpen, button, true);
  });

  /* Перезагрузка после действия: сначала шаг карточки из истории, иначе после
   * перезагрузки «Назад» вёл бы на ту же страницу. `saved` — сохранённая форма:
   * правки остальных переживают перезагрузку (team_unsaved.js, #1813). */
  function reload(saved) {
    var id = openId();
    try {
      if (id) {
        sessionStorage.setItem(REOPEN_KEY, id);
        window.TeamUnsaved.keep(id, saved);
      }
    } catch (error) {
      /* хранилище закрыто — карточка просто не откроется снова */
    }
    if (cardState(history.state)) {
      window.addEventListener("popstate", function () { window.location.reload(); }, { once: true });
      history.back();
    } else {
      window.location.reload();
    }
  }

  /* Ошибка действия — в открытой карточке, иначе её закрыло бы окно. */
  function statusBox() {
    var id = openId();
    return id ? document.getElementById(id).querySelector("[data-card-status]") : null;
  }

  /* «Скопировать» у логина в карточке (#1816): логин диктуют и пересылают сотруднику.
   * Удалось — надпись кнопки на две секунды «Скопировано»; буфер закрыт — подсказка
   * в карточке, логин виден рядом. */
  document.addEventListener("click", async function (event) {
    var button = event.target.closest("[data-login-copy]");
    if (!button) return;
    try {
      await navigator.clipboard.writeText(button.dataset.loginCopy);
    } catch (error) {
      var box = statusBox();
      if (box) {
        box.textContent = "Скопируйте логин вручную — доступ к буферу обмена закрыт.";
        box.hidden = false;
      }
      return;
    }
    button.textContent = "Скопировано";
    window.setTimeout(function () { button.textContent = "Скопировать"; }, 2000);
  });

  /* Страницу перезагрузили руками при открытой карточке — шаг истории без карточки. */
  if (cardState(history.state)) history.replaceState(null, "");
  var reopen = null;
  try {
    reopen = sessionStorage.getItem(REOPEN_KEY);
    sessionStorage.removeItem(REOPEN_KEY);
  } catch (error) {
    reopen = null;
  }
  if (reopen && document.getElementById(reopen)) {
    openCard(reopen, document.querySelector('[data-card-open="' + reopen + '"]'), true);
  }

  /* ---------- Поиск ---------- */

  var search = document.querySelector("[data-team-search]");
  var empty = document.querySelector("[data-team-empty]");
  var invites = document.querySelector("[data-invites]");
  var rows = Array.prototype.slice.call(document.querySelectorAll("[data-team-row]"));

  function fold(text) {
    return text.toLocaleLowerCase("ru").replace(/ё/g, "е");
  }

  function filter() {
    var words = fold(search.value).split(/\s+/).filter(Boolean);
    var shown = 0;
    var invitesShown = 0;
    rows.forEach(function (row) {
      var text = fold(row.dataset.search);
      var match = words.every(function (word) { return text.indexOf(word) !== -1; });
      row.hidden = !match;
      if (!match) return;
      shown += 1;
      if (invites && invites.contains(row)) invitesShown += 1;
    });
    empty.hidden = shown > 0;
    if (invites) invites.hidden = words.length > 0 && invitesShown === 0;
  }

  if (search) {
    search.addEventListener("input", filter);
    /* Браузер возвращает текст поля после перезагрузки — список под него. */
    if (search.value) filter();
  }

  window.TeamList = { reload: reload, statusBox: statusBox };
})();
