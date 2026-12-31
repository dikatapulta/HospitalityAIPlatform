/* Окно подтверждения действия под именем (spec 0077 §4, §9; templates/_memo_confirm.html,
 * memos_actions_api.py): window.NecturnMemoConfirm.run(memoId, intent) → Promise<статус
 * записи | null>. null — человек закрыл окно, ничего не сделано. Архив месяца (spec 0088,
 * memo_archive.js) отвечает файлом: вместо статуса — {blob, sha256}; изменённое мероприятие
 * (memo_banquet.js) — ещё и адресом, куда идти: {status, href}.
 *
 *   POST {api}/{memoId}/begin {intent} → {challenge_id, options}; options — параметры
 *     navigator.credentials.get или null (ключей нет — только пароль);
 *   «Подтвердить на устройстве» → NecturnPasskey.get (static/passkey.js) → POST complete
 *     {intent, challenge_id, credential};
 *   «Ввести пароль кабинета» → POST complete {intent, challenge_id, password}.
 * Вызов одноразовый: после отказа ключа или устаревшего окна страница берёт новый
 * (begin ещё раз), а неверный пароль вызов не тратит. Тексты — data-msg-*; всё —
 * textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  var dialog = document.querySelector("[data-memo-confirm]");
  if (!dialog) return;
  var msg = dialog.dataset;
  var api = msg.api;
  var deviceButton = dialog.querySelector("[data-confirm-device]");
  var passwordToggle = dialog.querySelector("[data-confirm-show-password]");
  var passwordBox = dialog.querySelector("[data-confirm-password-box]");
  var passwordInput = dialog.querySelector("[data-confirm-password]");
  var status = dialog.querySelector("[data-confirm-status]");
  var sampleLink = dialog.querySelector("[data-confirm-sample-link]");
  var form = dialog.querySelector("[data-confirm-form]");
  var cancelButton = dialog.querySelector("[data-confirm-cancel]");
  var ROUTE_REASONS = {
    method_required: msg.msgMethodRequired,
    not_a_member: msg.msgRouteMember,
    author_only: msg.msgAuthorOnly,
    standard_required: msg.msgStandardRequired,
    base_changed: msg.msgBaseChanged,
    route_not_configured: msg.msgRouteChanged,
    payout_done: msg.msgPayoutDone,
    unsent_attachments_full: msg.msgUnsentFull,
    number_required: msg.msgNumberRequired,
    same_number: msg.msgSameNumber
  };
  var current = null; // {memoId, intent, challenge, options, resolve}
  /* Идёт complete: действие уже совершается на сервере (архив — пишет «скачал(а)» в журнал),
   * поэтому «Отмена» и Esc ждут ответа — иначе файл и итог потеряются (#1418). */
  var completing = false;

  async function post(path, body) {
    var response = await fetch(api + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
    if (response.ok && (response.headers.get("Content-Type") || "").startsWith("application/zip")) {
      return { status: { blob: await response.blob(), sha256: response.headers.get("X-Archive-Sha256") } };
    }
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    if (!response.ok) {
      var envelope = (data && data.error) || {};
      var failure = new Error(envelope.code || String(response.status));
      failure.code = envelope.code;
      failure.text = envelope.message || "";
      var detail = (envelope.details && envelope.details[0]) || {};
      failure.reason = detail.reason || null;
      failure.detail = detail;
      failure.field = detail.field || null;
      throw failure;
    }
    return data || {};
  }

  function show(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  function refusal(error) {
    if (error.code === "ERR-AUTH-017" && error.reason === "password") return msg.msgPassword;
    if (error.code === "ERR-AUTH-017" && error.reason === "expired") return msg.msgExpired;
    if (error.code === "ERR-AUTH-017") return msg.msgConfirmFailed;
    if (error.code === "ERR-AUTH-006") return msg.msgTooManyAttempts;
    if (error.code === "ERR-MEMO-003") return msg.msgNoSample;
    if (error.code === "ERR-MEMO-002" && error.reason === "outdated") return msg.msgRevisionChanged;
    // Шаг исполнения уже отметил коллега (spec 0117 §5): кто и когда. Функции — `$` в должности.
    if (error.code === "ERR-MEMO-002" && error.reason === "already_marked" && msg.msgAlreadyMarked) {
      return msg.msgAlreadyMarked
        .replace("{who}", function () { return error.detail.who; })
        .replace("{when}", function () { return error.detail.when; });
    }
    if (error.code === "ERR-MEMO-002") return msg.msgChanged;
    if (error.code === "ERR-FILES-005") return msg.msgUnreadable;
    // Анкета до заезда (spec 0104 §5): тексты — только на её карточке.
    if (error.code === "ERR-PREARRIVAL-011") return msg.msgFormClosed;
    if (error.code === "ERR-PREARRIVAL-012") return msg.msgFormChanged;
    // Закупка (spec 0093 §4): отказ бюджета — словами сервера, он откатил и отправку.
    if (/^ERR-BUDGET-/.test(error.code || "") && error.text) return error.text;
    if ((error.reason === "no_signer" || error.reason === "purchase_form") && error.text) return error.text;
    if (error.code === "ERR-PLATFORM-002" && error.reason === "comment_required") {
      return msg.msgCommentRequired;
    }
    if (error.code === "ERR-PLATFORM-002" && error.reason === "unchanged") return msg.msgUnchanged;
    // Файлы новой редакции (spec 0095 §5.2): приложенный убрали в другой вкладке; предел записки.
    if (error.reason === "unknown_attachment") return msg.msgChanged;
    if (error.reason === "too_many_revision_files") return msg.msgRevisionFilesFull;
    if (error.code === "ERR-PLATFORM-002" && error.reason === "basis_required") {
      return msg.msgBasisRequired;
    }
    // Денежная записка с порядком (spec 0117 §4–§5): способ, люди порядка, номер документа.
    if (error.code === "ERR-PLATFORM-002" && ROUTE_REASONS[error.reason]) {
      var perStep = error.reason === "not_a_member" && error.field !== "route";
      return perStep ? msg.msgMembersChanged : ROUTE_REASONS[error.reason];
    }
    // Выгрузка за период (spec 0088 §3.1): тексты — только на вкладке «Архив».
    var archive = current && current.intent.kind === "archive";
    if (archive && error.code === "ERR-PLATFORM-002" && error.reason === "empty") return msg.msgArchiveEmpty;
    if (archive && error.code === "ERR-PLATFORM-002" && error.reason === "too_large") return msg.msgArchiveTooLarge;
    if (archive && error.code === "ERR-PLATFORM-002" && error.reason === "in_future") return msg.msgArchiveInFuture;
    return msg.msgFailed;
  }

  function busy(on) {
    completing = on;
    cancelButton.disabled = on;
    deviceButton.disabled = on;
    passwordToggle.disabled = on;
    form.querySelectorAll("button[type=submit]").forEach(function (b) { b.disabled = on; });
  }

  /* Новый вызов: первый раз и после отказа, который вызов израсходовал. */
  async function begin() {
    var started = await post("/" + current.memoId + "/begin", { intent: current.intent });
    current.challenge = started.challenge_id;
    current.options = started.options;
    deviceButton.hidden = true;
    if (started.options && (await window.NecturnPasskey.available())) deviceButton.hidden = false;
    else showPassword();
  }

  function showPassword() {
    passwordBox.hidden = false;
    passwordToggle.hidden = true;
    passwordInput.focus();
  }

  function finish(result) {
    var done = current;
    current = null;
    passwordInput.value = "";
    if (dialog.open) dialog.close();
    if (done) done.resolve(result);
  }

  async function complete(answer) {
    busy(true);
    show(current.intent.kind === "archive" ? msg.msgArchiveBusy : "");
    try {
      var body = Object.assign({ intent: current.intent, challenge_id: current.challenge }, answer);
      var done = await post("/" + current.memoId + "/complete", body);
      finish(done.href ? done : done.status);
    } catch (error) {
      show(refusal(error));
      sampleLink.hidden = error.code !== "ERR-MEMO-003";
      var spent = error.code === "ERR-AUTH-017" && error.reason !== "password";
      if (spent && current) {
        try { await begin(); } catch (again) { show(refusal(again)); }
      }
    } finally {
      passwordInput.value = "";
      busy(false);
    }
  }

  deviceButton.addEventListener("click", async function () {
    var credential;
    try {
      credential = await window.NecturnPasskey.get(current.options);
    } catch (error) {
      // Отказ на устройстве или браузера: вызов цел, можно снова или паролем.
      show(msg.msgConfirmFailed);
      return;
    }
    await complete({ credential: credential });
  });
  passwordToggle.addEventListener("click", showPassword);
  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    if (!passwordInput.value) return;
    await complete({ password: passwordInput.value });
  });
  cancelButton.addEventListener("click", function () {
    if (!completing) finish(null);
  });
  dialog.addEventListener("cancel", function (event) {
    if (completing) { event.preventDefault(); return; }
    finish(null);
  });

  async function run(memoId, intent) {
    if (current) finish(null);
    return new Promise(function (resolve) {
      current = { memoId: memoId, intent: intent, resolve: resolve };
      show("");
      sampleLink.hidden = true;
      passwordBox.hidden = true;
      passwordToggle.hidden = false;
      deviceButton.hidden = true;
      dialog.showModal();
      begin().catch(function (error) {
        show(refusal(error));
        sampleLink.hidden = error.code !== "ERR-MEMO-003";
        deviceButton.hidden = true;
        passwordToggle.hidden = true;
      });
    });
  }

  window.NecturnMemoConfirm = { run: run };
})();
