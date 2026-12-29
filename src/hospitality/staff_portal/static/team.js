/* Страница «Сотрудники» кабинета (spec 0033 §7, PR F серии #48; spec 0037 §4/§5).
 *
 * Ванильный JS (канон queue.js/checkin.js): JSON-действия по CSRF-контракту
 * (Content-Type: application/json + Origin от fetch), дружелюбные тексты по
 * кодам каталога ошибок. Правило логина, запрос и уровень со службами — общие
 * с «Пригласить списком» (team_batch.js): они в team_common.js (window.Team). Разметку JS не сочиняет — она вся в team.html;
 * динамически появляются только тексты свежей ссылки приглашения и логина
 * (textContent, не innerHTML): сервер отдаёт ссылку ровно один раз.
 *
 * Логин подставляется подсказкой из имени, пока менеджер не тронул поле
 * (spec 0037 §4): серверу подсказка не нужна, он проверяет только присланное.
 *
 * Уровень и службы (spec 0045 §6): у менеджера блока служб нет — он видит всё;
 * сотруднику и старшему нужна хотя бы одна служба — это проверяется здесь до
 * запроса, а сервер остаётся последним словом (ERR-AUTH-015).
 *
 * Новый менеджер — с паролем того, кто действует (#970): поле в форме появляется
 * при уровне «Менеджер» (и в карточке менеджера — снять его тоже с паролем, sec#30),
 * у «Новой ссылки» приглашения менеджера, сброса пароля и отключения — по кнопке,
 * формой под ней. Рычаги маршрута записок (sec#44): в приглашении — при должности или
 * этапе, в формах имени, должности и этапа — с первой правки, у «Новой ссылки» такого
 * приглашения и «Сбросить подпись» — формой под кнопкой. Отказ пароля показывается под
 * полем (team_common.js).
 *
 * Состав и роли меняются редко — поллинга здесь нет: после успешного действия
 * страница перезагружается (`TeamList.reload` — карточка откроется снова), свежий
 * список приходит с сервера. Исключение — свежие ссылки: «Новая ссылка»
 * у приглашения (spec 0037 §4) и ссылка нового пароля (spec 0044 §4, #944) — их,
 * как ссылку приглашения, страница показывает без перезагрузки, в карточке под
 * кнопкой. Действия строки живут в карточке поверх списка (team_list.js, #1395):
 * отказ показывается в ней, а не вверху страницы под окном. Правка соседней формы
 * карточки перезагрузку переживает (team_unsaved.js, #1813).
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-endpoint]");
  if (!root) return;
  var endpoint = root.dataset.endpoint;
  var managerRole = root.dataset.managerRole;
  var status = root.querySelector("[data-team-status]");
  var inviteForm = root.querySelector("[data-invite-form]");
  var inviteResult = root.querySelector("[data-invite-result]");
  var inviteUrlEl = root.querySelector("[data-invite-url]");
  var inviteLoginEl = root.querySelector("[data-invite-login]");
  var nameInput = inviteForm.querySelector("input[name=invited_name]");
  var loginInput = inviteForm.querySelector("input[name=login]");
  var loginError = inviteForm.querySelector("[data-login-error]");
  var loginTouched = false;
  var Team = window.Team;
  var TeamList = window.TeamList;
  var TeamUnsaved = window.TeamUnsaved;

  function showLoginError(text) {
    loginError.textContent = text;
    loginError.hidden = !text;
  }

  function showStatus(text) {
    var box = TeamList.statusBox() || status;
    box.textContent = text;
    box.hidden = !text;
  }

  /* Свежая ссылка — в карточке, под кнопкой, которая её выпустила. */
  function showBelow(block, button) {
    button.closest(".request-actions").after(block);
    block.hidden = false;
    block.scrollIntoView({ block: "nearest" });
  }

  function post(path, payload) {
    return Team.post(endpoint + path, payload);
  }

  var setBusy = Team.setBusy;

  /* `form` — форма с паролем (#970): его отказ — под полем, а не вверху. */
  async function act(path, payload, confirmText, form) {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusy(true);
    showStatus("");
    try {
      await post(path, payload);
      TeamList.reload(form);
    } catch (error) {
      if (!Team.showPasswordRefusal(form, error)) showStatus(error.message);
      setBusy(false);
    }
  }

  /* ---------- Уровень и службы (spec 0045 §6) ---------- */

  var accessForms = Array.prototype.slice.call(document.querySelectorAll("[data-access-form]"));
  [inviteForm].concat(accessForms).forEach(function (form) {
    Team.bindRoleForm(form, managerRole);
  });

  /* Форма приглашения — по кнопке «Пригласить» в шапке (#758): список
   * сотрудников открывают чаще, и он стоит первым. */
  var inviteOpen = root.querySelector("[data-invite-open]");
  var invitePanel = root.querySelector("[data-invite-panel]");
  inviteOpen.addEventListener("click", function () {
    var open = invitePanel.hidden;
    invitePanel.hidden = !open;
    inviteOpen.setAttribute("aria-expanded", String(open));
    if (open) nameInput.focus();
  });

  nameInput.addEventListener("input", function () {
    if (loginTouched) return;
    loginInput.value = Team.suggestLogin(nameInput.value);
    /* Подстановка не шлёт событие input полю логина — ошибку гасим сами. */
    showLoginError("");
  });
  loginInput.addEventListener("input", function () {
    loginTouched = true;
    showLoginError("");
  });

  inviteForm.addEventListener("submit", async function (event) {
    event.preventDefault();
    var name = nameInput.value.trim();
    var rawLogin = loginInput.value.trim();
    var login = rawLogin.toUpperCase();
    var role = inviteForm.querySelector("input[name=role_key]:checked");
    showStatus("");
    showLoginError("");
    if (!name) {
      showStatus("Укажите имя сотрудника.");
      return;
    }
    if (!Team.LOGIN_FORMAT.test(rawLogin)) {
      showLoginError(Team.LOGIN_FORMAT_TEXT);
      return;
    }
    var serviceKeys = Team.chosenServices(inviteForm, managerRole);
    if (serviceKeys === null) return;
    var password = Team.grantPassword(inviteForm, managerRole);
    if (password === null) return;
    setBusy(true);
    try {
      var invite = await post("/invites", Team.withPassword(Team.withMemoSeat(inviteForm, {
        invited_name: name, login: login, role_key: role.value, service_keys: serviceKeys
      }), password));
      inviteLoginEl.textContent = invite.login;
      inviteUrlEl.textContent = invite.invite_url;
      inviteResult.hidden = false;
      inviteForm.reset();
      Team.syncServices(inviteForm, managerRole);
      loginTouched = false;
    } catch (error) {
      /* ERR-AUTH-012: 409 — логин занят в отеле, 422 — не тот формат. */
      if (Team.showPasswordRefusal(inviteForm, error)) {
        /* показан под полем пароля */
      } else if (error.code === "ERR-AUTH-012") {
        showLoginError(error.httpStatus === 409
          ? Team.loginTakenText(login)
          : Team.LOGIN_FORMAT_TEXT);
      } else {
        showStatus(error.message);
      }
    } finally {
      setBusy(false);
    }
  });

  /* «Поделиться» — системный лист телефона (WhatsApp/Telegram одним нажатием);
   * нет Web Share API (десктоп) — фолбэк на копирование. Один обработчик на
   * ссылку приглашения и ссылку нового пароля (spec 0044 §4). */
  async function shareOrCopy(url, title, share) {
    if (share && navigator.share) {
      try {
        await navigator.share({ title: title, text: url });
      } catch (error) {
        /* Пользователь закрыл системный лист — это не ошибка. */
      }
      return;
    }
    try {
      await navigator.clipboard.writeText(url);
      showStatus("Ссылка скопирована.");
    } catch (error) {
      showStatus("Скопируйте ссылку вручную — доступ к буферу обмена закрыт.");
    }
  }

  inviteResult.addEventListener("click", function (event) {
    var url = inviteUrlEl.textContent;
    var share = event.target.closest("[data-invite-share]");
    if (!url || !(share || event.target.closest("[data-invite-copy]"))) return;
    shareOrCopy(url, "Приглашение в кабинет", Boolean(share));
  });

  /* «Новая ссылка» у приглашения (spec 0037 §4): прежняя гаснет, новая
   * показывается один раз, без перезагрузки — иначе пропала бы. */
  var reissueResult = document.querySelector("[data-reissue-result]");
  var reissueUrlEl = reissueResult && reissueResult.querySelector("[data-reissue-url]");
  var reissueLoginEl = reissueResult && reissueResult.querySelector("[data-reissue-login]");
  if (reissueResult) {
    reissueResult.addEventListener("click", function (event) {
      var url = reissueUrlEl.textContent;
      var share = event.target.closest("[data-reissue-share]");
      if (!url || !(share || event.target.closest("[data-reissue-copy]"))) return;
      shareOrCopy(url, "Приглашение в кабинет", Boolean(share));
    });
  }

  /* Форма пароля под кнопкой (#970, sec#30): кнопка раскрывает её, действие делает
   * отправка формы. */
  function togglePasswordForm(button, form) {
    form.hidden = !form.hidden;
    button.setAttribute("aria-expanded", String(!form.hidden));
    if (!form.hidden) form.querySelector("input[name=password]").focus();
  }

  function closePasswordForm(button, form) {
    form.reset();
    form.querySelector("[data-password-error]").hidden = true;
    form.hidden = true;
    button.setAttribute("aria-expanded", "false");
  }

  /* Приглашение менеджера (#970) и с местом в записках (sec#44): «Новая ссылка»
   * раскрывает под строкой форму с паролем, ссылку выдаёт её кнопка. */
  function toggleReissuePassword(button) {
    togglePasswordForm(button,
      button.closest("[data-card]").querySelector("[data-reissue-password]"));
  }

  /* Сброс пароля, отключение (sec#30) и сброс подписи (sec#44): кнопка карточки — форма
   * с паролем под ней. */
  function cardPasswordForm(button) {
    return button.closest("[data-card]")
      .querySelector('[data-confirm-password="' + button.dataset.action + '"]');
  }

  document.querySelectorAll("[data-confirm-password]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var password = Team.grantPassword(form, null);
      if (password === null) return;
      var button = form.closest("[data-card]")
        .querySelector('[data-action="' + form.dataset.confirmPassword + '"]');
      if (form.dataset.confirmPassword === "reset-password") {
        resetPassword(button, form, password);
      } else if (form.dataset.confirmPassword === "reset-signature") {
        /* «Сбросить подпись» (spec 0077 §4, sec#44): телефон потерян — ключи и образец. */
        act("/members/" + button.dataset.userId + "/signature-reset", { password: password },
          "Сбросить подпись " + button.dataset.name + "? Привязанные устройства и образец " +
          "подписи удалятся — сотрудник настроит подпись заново.", form);
      } else {
        act("/members/" + button.dataset.userId + "/deactivate", { password: password },
          "Отключить сотрудника? Он выйдет из кабинета сразу, вернуть можно только новым " +
          "приглашением.", form);
      }
    });
  });

  document.querySelectorAll("[data-reissue-password]").forEach(function (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var password = Team.grantPassword(form, null);
      if (password === null) return;
      reissueInvite(form.closest("[data-card]").querySelector("[data-action=reissue-invite]"),
        form, password);
    });
  });

  async function reissueInvite(button, form, password) {
    var login = button.dataset.login;
    var expired = button.dataset.expired === "1";
    /* Живую ссылку новая гасит — спросить; истёкшей терять нечего. */
    if (!expired && !window.confirm("Выдать новую ссылку для " + login +
        "? Прежняя ссылка перестанет работать.")) return;
    setBusy(true);
    showStatus("");
    try {
      var invite = await post("/invites/" + button.dataset.inviteId + "/reissue",
        Team.withPassword({}, password));
      reissueLoginEl.textContent = invite.login;
      reissueUrlEl.textContent = invite.invite_url;
      /* Приглашение теперь живое: пометка в строке и карточке, «Отозвать» вместо «Убрать». */
      var card = button.closest("[data-card]");
      var reissued = document.querySelector("[data-reissued-text]").dataset.reissuedText;
      document.querySelectorAll('[data-invite-state="' + button.dataset.inviteId + '"]')
        .forEach(function (state) {
          state.textContent = reissued;
          state.classList.remove("hint-alert");
        });
      card.querySelectorAll("[data-expired]").forEach(function (item) { item.dataset.expired = "0"; });
      card.querySelector("[data-action=revoke-invite]").textContent = "Отозвать";
      if (form) closePasswordForm(button, form);
      showBelow(reissueResult, button);
    } catch (error) {
      if (Team.showPasswordRefusal(form, error)) return;
      /* ERR-AUTH-012 (409): логин истёкшего приглашения успели занять. */
      showStatus(error.code === "ERR-AUTH-012"
        ? "Логин " + login + " уже занят в отеле — уберите приглашение и пригласите заново " +
          "с другим логином."
        : error.message);
    } finally {
      setBusy(false);
    }
  }

  /* Ссылка нового пароля (spec 0044 §4; менеджеру — у сотрудника и старшего,
   * #944): показывается один раз, без перезагрузки — иначе пропала бы. */
  var resetResult = document.querySelector("[data-reset-result]");
  var resetUrlEl = resetResult.querySelector("[data-reset-url]");
  var resetLoginEl = resetResult.querySelector("[data-reset-login]");
  resetResult.addEventListener("click", function (event) {
    var url = resetUrlEl.textContent;
    var share = event.target.closest("[data-reset-share]");
    if (!url || !(share || event.target.closest("[data-reset-copy]"))) return;
    shareOrCopy(url, "Новый пароль для кабинета", Boolean(share));
  });

  async function resetPassword(button, form, password) {
    var login = button.dataset.login;
    /* Менеджеру — ещё строка об уведомлении суперадмину (её даёт шаблон). */
    var notice = root.dataset.resetNotice;
    if (!window.confirm("Сбросить пароль " + login + "? Появится одноразовая ссылка — по ней " +
        "сотрудник задаст новый пароль. Логин и история останутся прежними, а старый пароль " +
        "работает, пока ссылкой не воспользовались." + (notice ? " " + notice : ""))) return;
    setBusy(true);
    showStatus("");
    try {
      var reset = await post("/members/" + button.dataset.userId + "/password-reset",
        { password: password });
      resetLoginEl.textContent = reset.login;
      resetUrlEl.textContent = reset.reset_url;
      closePasswordForm(button, form);
      showBelow(resetResult, button);
    } catch (error) {
      if (!Team.showPasswordRefusal(form, error)) showStatus(error.message);
    } finally {
      setBusy(false);
    }
  }

  function eraseConfirmText(button) {
    var login = button.dataset.login;
    var who = login || "«" + button.dataset.name + "»";
    /* Имя и логин уходят проходом ретеншна через срок отеля (spec 0105). */
    return "Стереть учётку " + who + "? Сотрудник пропадёт из списка и больше не сможет войти. " +
      "Его действия останутся в истории, но по истечении срока хранения имя из неё уберётся" +
      (login ? ", а логин " + login + " освободится" : "") + ". Отменить нельзя.";
  }

  /* «Как войти» (spec 0037 §5): прямая ссылка на кабинет отеля — без
   * сессии она ведёт на вход отеля, код вводить не нужно. */
  var hotelLink = document.querySelector("[data-hotel-link]");
  var hotelLinkStatus = document.querySelector("[data-hotel-link-status]");
  hotelLink.addEventListener("click", async function () {
    var text;
    try {
      await navigator.clipboard.writeText(hotelLink.dataset.hotelLink);
      text = "Ссылка скопирована.";
    } catch (error) {
      text = "Скопируйте ссылку вручную: " + hotelLink.dataset.hotelLink;
    }
    hotelLinkStatus.textContent = text;
    hotelLinkStatus.hidden = false;
  });

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-action]");
    if (!button) return;
    if (button.dataset.action === "revoke-invite") {
      /* «Убрать» истёкшее — ссылка уже мёртвая, спрашивать не о чем. */
      act("/invites/" + button.dataset.inviteId + "/revoke", null,
        button.dataset.expired === "1" ? null : "Отозвать приглашение? Ссылка перестанет работать.");
    } else if (button.dataset.action === "reissue-invite") {
      if (button.dataset.managerInvite === "1") toggleReissuePassword(button);
      else reissueInvite(button, null, "");
    } else if (button.dataset.action === "deactivate" ||
        button.dataset.action === "reset-password" ||
        button.dataset.action === "reset-signature") {
      togglePasswordForm(button, cardPasswordForm(button));
    } else if (button.dataset.action === "erase") {
      act("/members/" + button.dataset.userId + "/erase", null, eraseConfirmText(button));
    } else if (button.dataset.action === "keeper-set" || button.dataset.action === "keeper-remove") {
      /* Хранитель архива записок (spec 0088 §3) — только суперадмин; вопрос — из шаблона. */
      act("/members/" + button.dataset.userId + "/archive-keeper",
        { keeper: button.dataset.action === "keeper-set" }, button.dataset.confirm);
    } else if (button.dataset.action === "timesheet-access") {
      /* Доступ к табелю (spec 0096 §8) — только суперадмин; пустое значение — снять. */
      act("/members/" + button.dataset.userId + "/timesheet-access",
        { access: button.dataset.access || null }, button.dataset.confirm);
    } else if (button.dataset.action === "budget-access") {
      /* Доступ к бюджетам (spec 0093 §6) — только суперадмин; пустое значение — снять. */
      act("/members/" + button.dataset.userId + "/budget-access",
        { access: button.dataset.access || null }, button.dataset.confirm);
    } else if (button.dataset.action === "sales-access") {
      /* Доступ к «Продажам» (spec 0098 §9) — менеджер отеля; пустое значение — снять. */
      act("/members/" + button.dataset.userId + "/sales-access",
        { access: button.dataset.access }, button.dataset.confirm);
    } else if (button.dataset.action === "reviews-access") {
      /* Доступ к «Ответам на отзывы» (spec 0111 §4) — менеджер отеля; пустое значение — снять. */
      act("/members/" + button.dataset.userId + "/reviews-access",
        { access: button.dataset.access === "on" }, button.dataset.confirm);
    }
  });

  /* ---------- Согласие на ИИ-разделы (spec 0082 §2.2) ----------
   * Галочка сохраняется сразу и без перезагрузки: менеджер отмечает строку за строкой
   * по стопке подписанных бумаг. Не вышло — галочка возвращается. */
  root.querySelectorAll("[data-ai-consent]").forEach(function (box) {
    var note = box.querySelector("[data-ai-consent-status]");
    var inputs = Array.prototype.slice.call(box.querySelectorAll("input[name=recipient]"));
    box.addEventListener("change", async function (event) {
      var changed = event.target;
      var recipients = inputs.filter(function (item) { return item.checked; })
        .map(function (item) { return item.value; });
      inputs.forEach(function (item) { item.disabled = true; });
      note.hidden = true;
      try {
        await post("/members/" + box.dataset.userId + "/ai-consent", { recipients: recipients });
        note.textContent = box.dataset.saved;
      } catch (error) {
        changed.checked = !changed.checked;
        note.textContent = box.dataset.failed;
      }
      note.hidden = false;
      inputs.forEach(function (item) { item.disabled = false; });
    });
  });

  /* ---- Имя (#1335), для записок — должность (spec 0077 §5.1) и этап подписи (#1278) ----
   * Все три — с паролем того, кто меняет (sec#44): поле появляется с первой правки. */
  function rowField(form) {
    if (form.matches("[data-name-form]")) {
      return ["/display-name", { display_name: form.querySelector("input[name=display_name]").value }];
    }
    if (form.matches("[data-job-title-form]")) {
      return ["/job-title", { job_title: form.querySelector("input[name=job_title]").value }];
    }
    var stage = form.querySelector("select[name=stage]").value;
    var body = {
      stage: stage ? Number(stage) : null,
      required: form.querySelector("input[name=required]").checked,
    };
    // «Руководство» (#1394) — галочка только у старшего; без неё отметка не меняется.
    var leadership = form.querySelector("input[name=leadership]");
    if (leadership) body.leadership = leadership.checked;
    return ["/memo-stage", body];
  }
  var rowForms = "[data-name-form], [data-job-title-form], [data-memo-stage-form]";
  root.querySelectorAll(rowForms).forEach(function (form) {
    var failed = form.querySelector("[data-job-title-error]");
    var button = form.querySelector("button[type=submit]");
    var passwordBlock = form.querySelector("[data-manager-password]");
    function revealPassword(event) {
      if (event.target.name !== "password") passwordBlock.hidden = false;
    }
    form.addEventListener("input", revealPassword);
    form.addEventListener("change", revealPassword);
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      if (TeamUnsaved.stop(form)) return;
      passwordBlock.hidden = false;
      var password = Team.grantPassword(form, null);
      if (password === null) return;
      button.disabled = true;
      failed.hidden = true;
      var call = rowField(form);
      call[1].password = password;
      try {
        await post("/members/" + form.dataset.userId + call[0], call[1]);
        TeamList.reload(form);
      } catch (error) {
        if (!Team.showPasswordRefusal(form, error)) {
          failed.textContent = form.dataset.failed;
          failed.hidden = false;
        }
        button.disabled = false;
      }
    });
  });

  accessForms.forEach(function (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (TeamUnsaved.stop(form)) return;
      var serviceKeys = Team.chosenServices(form, managerRole);
      if (serviceKeys === null) return;
      var password = Team.grantPassword(form, managerRole);
      if (password === null) return;
      act("/members/" + form.dataset.userId + "/access", Team.withPassword(
        { role_key: Team.selectedRole(form), service_keys: serviceKeys }, password), null, form);
    });
  });

  /* Последним: вернувшиеся правки открывают поля пароля обработчиками выше. */
  TeamUnsaved.restore();
})();
