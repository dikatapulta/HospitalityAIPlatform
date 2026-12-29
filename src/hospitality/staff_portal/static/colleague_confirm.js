/* Окно «подтверждает коллега» на общем экране стойки (spec 0103 §6, #1565;
 * templates/_colleague_confirm.html): window.NecturnColleagueConfirm.run(url, intentOf) →
 * Promise<статус записи | null>; null — окно закрыли, ничего не сделано.
 *
 *   intentOf({signer, remark}) — намерение действия для сервера;
 *   POST {url}/begin {intent} → {challenge_id}; POST {url}/complete {intent, challenge_id,
 *   password}. Оба шага — одним нажатием: вызов свежий, и устаревшего окна не бывает.
 *
 * Пароль чужой, поэтому: поле не type="password" — браузер не предложит его сохранить, — а
 * знаки скрывает стиль; не скрывает — поле становится обычным type="password" (см. шаблон).
 * Поле очищается до отправки и при закрытии, копировать из него нельзя. Тексты —
 * data-msg-*, всё — textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  var dialog = document.querySelector("[data-colleague-confirm]");
  if (!dialog) return;
  var msg = dialog.dataset;
  var form = dialog.querySelector("[data-colleague-form]");
  var signer = dialog.querySelector("[data-colleague-signer]");
  var remarkBox = dialog.querySelector("[data-colleague-remark-box]"); // у возврата гостю нет
  var remark = dialog.querySelector("[data-colleague-remark]");
  var password = dialog.querySelector("[data-colleague-password]");
  var status = dialog.querySelector("[data-colleague-status]");
  var cancelButton = dialog.querySelector("[data-colleague-cancel]");
  var current = null; // {url, intentOf, resolve}
  var sending = false; // действие уже идёт на сервере: «Отмена» и Esc ждут ответа

  async function post(url, body) {
    var response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    var data = await response.json().catch(function () { return null; });
    if (!response.ok) {
      var envelope = (data && data.error) || {};
      var failure = new Error(envelope.code || String(response.status));
      failure.code = envelope.code;
      failure.reason = ((envelope.details || [])[0] || {}).reason;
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
    if (error.code === "ERR-AUTH-017" && error.reason === "signer") return msg.msgSigner;
    if (error.code === "ERR-AUTH-006") return msg.msgAttempts;
    if (error.code === "ERR-HANDOVER-001" || error.code === "ERR-HANDOVER-002") return msg.msgChanged;
    return msg.msgFailed;
  }

  function busy(on) {
    sending = on;
    cancelButton.disabled = on;
    form.querySelectorAll("button[type=submit]").forEach(function (b) { b.disabled = on; });
  }

  function syncRemark() {
    if (!remarkBox) return;
    var option = signer.selectedOptions[0];
    var accepts = Boolean(option && option.hasAttribute("data-accept"));
    remarkBox.hidden = !accepts;
    if (!accepts) remark.value = "";
  }

  // Знаки скрыты стилем? Нет — обычное поле пароля: показать пароль хуже, чем предложить сохранить.
  function mask() {
    var style = window.getComputedStyle(password);
    if (style.getPropertyValue("-webkit-text-security") !== "disc") password.type = "password";
  }

  function finish(result) {
    var done = current;
    current = null;
    password.value = "";
    if (dialog.open) dialog.close();
    if (done) done.resolve(result);
  }

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    if (sending || !current) return;
    if (!signer.value) { show(msg.msgPick); signer.focus(); return; }
    var typed = password.value;
    if (!typed) { password.focus(); return; }
    password.value = "";
    show("");
    busy(true);
    try {
      var intent = current.intentOf({
        signer: signer.value,
        remark: remark ? remark.value.trim() : ""
      });
      var started = await post(current.url + "/begin", { intent: intent });
      var done = await post(current.url + "/complete", {
        intent: intent, challenge_id: started.challenge_id, password: typed
      });
      finish(done.status);
    } catch (error) {
      show(refusal(error));
      password.focus();
    } finally {
      busy(false);
    }
  });
  signer.addEventListener("change", function () {
    // Другой человек — другой пароль: вписанное предыдущим не уходит от чужого имени.
    password.value = "";
    show("");
    syncRemark();
  });
  ["copy", "cut", "dragstart"].forEach(function (type) {
    password.addEventListener(type, function (event) { event.preventDefault(); });
  });
  cancelButton.addEventListener("click", function () { if (!sending) finish(null); });
  dialog.addEventListener("cancel", function (event) {
    if (sending) { event.preventDefault(); return; }
    finish(null);
  });

  function run(url, intentOf) {
    if (current) finish(null);
    return new Promise(function (resolve) {
      current = { url: url, intentOf: intentOf, resolve: resolve };
      form.reset();
      show("");
      syncRemark();
      dialog.showModal();
      mask();
      (signer.value ? password : signer).focus();
    });
  }

  window.NecturnColleagueConfirm = { run: run };
})();
