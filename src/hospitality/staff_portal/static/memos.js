/* Служебные записки: черновик и кнопки карточки (spec 0077 §3, §6, §9; templates/memo_draft.html,
 * memo_card.html, memo_explanation.html, memo_demand.html, memo_demand_new.html,
 * memos_actions_api.py, memos_demands_api.py, memos_ack_api.py). Действие под именем —
 * window.NecturnMemoConfirm.run (static/memo_confirm.js): окно подтверждения ключом или паролем.
 *   Черновик: «Сохранить черновик» → POST drafts (новый) или {id}/draft; «Отправить…» —
 *     сохранить, затем подтвердить действие send → карточка. Получатели — по этапам (#1278);
 *     «На ознакомление» (§13, #1371) — службы и люди, без подписантов — «Отправить на
 *     ознакомление»; сколько их, считает static/memo_picker.js — окна выбора (#1786, стоят
 *     вне формы, грузится раньше). «Возврат депозита» (spec 0095) — поля вместо получателей из
 *     window.NecturnMemoDeposit (static/memo_deposit.js, грузится раньше), записка о выплате (spec
 *     0117 §9) — порядок вместо них: window.NecturnMemoPayout (static/memo_payout.js). «Как платить» денежной
 *     записки (spec 0117 §4) — window.NecturnMemoPayment (static/memo_execution.js, тоже раньше).
 *     Карточка ознакомляемого: «Ознакомлен(а)» окном подтверждения ({id}/ack);
 *     «Напомнить» автора — POST {id}/ack/remind без него.
 *   Карточка: «Подписать» / «На переделку» / «Отказ» — через окно подтверждения;
 *     «Вопрос», «Ответить», «Отозвать», «на основе» — POST без него.
 *   Печать (memo_print.html): «Печать / сохранить в PDF» — window.print(); в Chromium 131+ —
 *     класс memo-paged на <html>: «Стр. N из M» в поле страницы (memo_print.css); на время
 *     печати страница прокручена в начало — номер записки внизу листа не съезжает.
 *   Объяснительная (PR 5б): черновик, «Дополнить» и «Подать» — как черновик записки;
 *     требование — «Получил(а)» окном подтверждения, «Отозвать требование» — POST без него,
 *     «Затребовать объяснение» — фото multipart.
 *   [data-memo-register] — список рядом с карточкой: докрутить до открытой записки (#1683).
 * Тексты — data-msg-*; всё — textContent, разметки в JS нет.
 */
(function () {
  "use strict";

  async function post(api, path, body) {
    var response = await fetch(api + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
    var data = null;
    try { data = await response.json(); } catch (error) { /* не конверт */ }
    if (!response.ok) {
      var envelope = (data && data.error) || {};
      var failure = new Error(envelope.code || String(response.status));
      failure.code = envelope.code;
      var detail = envelope.details && envelope.details[0];
      failure.reason = detail ? detail.reason : null;
      failure.field = detail ? detail.field : null;
      failure.text = envelope.message || null;
      throw failure;
    }
    return data || {};
  }

  function show(node, text) {
    node.textContent = text || "";
    node.hidden = !text;
  }

  function checked(box) { return box.checked; }

  function refusal(msg, error) {
    if (error.code === "ERR-MEMO-002") return msg.msgChanged;
    if (error.reason === "too_many" && error.field === "ack_user_ids" && msg.msgTooManyAcks) {
      return msg.msgTooManyAcks;
    }
    if (error.reason === "not_a_member" || error.reason === "not_senior_or_manager" ||
        error.reason === "no_stage") {
      return msg.msgMembersChanged;
    }
    if (error.reason === "empty") return msg.msgPickRecipients;
    if (error.reason === "unknown_template" && msg.msgTemplateGone) return msg.msgTemplateGone;
    if (error.reason === "route_not_configured" && msg.msgRouteChanged) return msg.msgRouteChanged;
    // Закупку общий черновик не пишет (spec 0093 §4) — куда идти, говорит текст сервера.
    if (error.reason === "purchase_form" && error.text) return error.text;
    // «На основе» при полном потолке вложений — текст сервера, как у «Прикрепить файл».
    if (error.reason === "unsent_attachments_full" && error.text) return error.text;
    return msg.msgFailed;
  }

  /* ---------- Черновик ---------- */

  var draft = document.querySelector("[data-memo-draft]");
  if (draft) {
    var dmsg = draft.dataset;
    var dstatus = draft.querySelector("[data-draft-status]");
    var template = draft.querySelector("[data-template]");
    var body = draft.querySelector("#memo-body");
    var sendButton = draft.querySelector("[data-draft-send]");
    var recipients = Array.prototype.slice.call(document.querySelectorAll("[data-recipient]"));
    /* Обязательные приходят отмеченными и выключенными (§3.1): их не снять и не трогать. */
    var required = recipients.filter(function (box) { return box.disabled; });
    var maxRecipients = Number(dmsg.maxRecipients);
    var lastTemplateBody = template.selectedOptions[0] ? template.selectedOptions[0].dataset.body : "";
    /* «Возврат депозита» (static/memo_deposit.js): поля вместо получателей. */
    var deposit = window.NecturnMemoDeposit || null;
    var byDeposit = function () { return Boolean(deposit && deposit.active()); };
    /* Записка о выплате (static/memo_payout.js, spec 0117 §9): ни получателей, ни ознакомления. */
    var payout = window.NecturnMemoPayout || null;
    var byPayout = function () { return Boolean(payout && payout.active()); };
    /* Кто подписывает, задано шаблоном, а не выбором автора. */
    var byTemplate = function () { return byDeposit() || byPayout(); };
    /* «Денежная записка» (#1593) — в блоке вложений; основание проверяет memo_attachments.js. */
    var monetary = draft.querySelector("[data-memo-monetary]");
    /* «Как платить» (spec 0117 §4) — только у денежной записки; порядка у отеля нет — null. */
    var payment = window.NecturnMemoPayment || null;
    var isMonetary = function () { return Boolean(monetary && monetary.checked && !byTemplate()); };

    var syncRecipients = function () {
      var picked = recipients.filter(function (box) { return box.checked; }).length;
      recipients.forEach(function (box) {
        if (required.indexOf(box) < 0) box.disabled = !box.checked && picked >= maxRecipients;
      });
    };
    recipients.forEach(function (box) { box.addEventListener("change", syncRecipients); });
    syncRecipients();

    /* «На ознакомление» (§13.1, #1371): службы целиком и люди. Сколько получат — без автора
     * (его нет в списках) и без отмеченных подписантов: они выпадут при отправке. */
    var ackPeople = Array.prototype.slice.call(document.querySelectorAll("[data-ack-person]"));
    var ackServices = Array.prototype.slice.call(document.querySelectorAll("[data-ack-service]"));
    var ackTotal = function () {
      return window.NecturnMemoPicker ? window.NecturnMemoPicker.count("memo-acks") : 0;
    };
    /* «Возврат депозита» идёт на подпись по шагам шаблона при любых ознакомляемых. */
    var syncSend = function () {
      if (!dmsg.labelAck) return;
      var ackOnly = !byTemplate() && !recipients.some(checked) && ackTotal();
      sendButton.textContent = ackOnly ? dmsg.labelAck : dmsg.labelSign;
    };
    /* Галочки — в окнах вне формы, шаблон — в форме. */
    recipients.concat(ackPeople, ackServices, [template]).forEach(function (field) {
      field.addEventListener("change", syncSend);
    });
    syncSend();

    /* «О закупке» у отеля с бюджетами (spec 0093 §4): распорядителя ведёт на форму закупки,
     * остальным говорит, кто её оформляет, и возвращает прежний шаблон — с change, по нему
     * блоки «Возврата депозита» и вложений показывают прежнее. */
    var lastTemplate = template.selectedIndex;
    var restoring = false;
    var restoreTemplate = function () {
      template.selectedIndex = lastTemplate;
      restoring = true;
      template.dispatchEvent(new Event("change"));
      restoring = false;
    };

    template.addEventListener("change", function () {
      if (restoring) return;
      var option = template.selectedOptions[0];
      var next = option.dataset.body || "";
      var untouched = !body.value.trim() || body.value === lastTemplateBody;
      if (option.dataset.refuse) {
        show(dstatus, option.dataset.refuse);
        restoreTemplate();
        return;
      }
      if (option.dataset.href) {
        if (untouched || window.confirm(dmsg.templateConfirm)) window.location.assign(option.dataset.href);
        else restoreTemplate();
        return;
      }
      lastTemplate = template.selectedIndex;
      if (untouched || window.confirm(dmsg.templateConfirm)) {
        body.value = next;
        lastTemplateBody = next;
      }
    });

    var values = function (boxes) {
      return boxes.filter(checked).map(function (box) { return box.value; });
    };
    var collect = function () {
      return {
        template_key: template.value || null,
        title: draft.querySelector("#memo-title").value.trim(),
        body: body.value.trim(),
        recipient_ids: byTemplate() ? [] : values(recipients),
        ack_service_keys: byPayout() ? [] : values(ackServices),
        ack_user_ids: byPayout() ? [] : values(ackPeople),
        monetary: isMonetary(),
        payment_method: payment && isMonetary() ? payment.method() : null
      };
    };

    /* Запрос сохранения; вернуть черновик или null (текст отказа уже показан). */
    var write = async function (data) {
      var id = draft.dataset.draftId;
      try {
        var saved = await post(dmsg.api, id ? "/" + id + "/draft" : "/drafts", data);
        if (!id) {
          draft.dataset.draftId = saved.id;
          // Перезагрузка страницы не создаст второй черновик: адрес — уже правка этого.
          var readdress = function () { window.history.replaceState(null, "", saved.href + "/edit"); };
          // Открыто окно выбора — верхний шаг истории его (#1786): адрес черновика — под ним.
          var step = window.history.state;
          if (step && step.memoPicker) window.addEventListener("popstate", readdress, { once: true });
          else readdress();
        }
        // Файлы, выбранные до сохранения, идут в загрузку (#1743).
        if (window.NecturnMemoFiles) window.NecturnMemoFiles.saved();
        return saved;
      } catch (error) {
        show(dstatus, refusal(dmsg, error));
        return null;
      }
    };

    /* Новый черновик создаётся одним запросом: уход из поля (`change`, memo_attachments.js)
     * приходит раньше нажатия (`click`) — второе сохранение ждёт первое и пишет уже в созданный
     * черновик, а не создаёт второй, куда файл не попадёт (#1749). */
    var creating = null;

    /* Сохранить; вернуть id черновика или null (текст отказа уже показан). */
    var save = async function () {
      while (creating) await creating;
      var data = collect();
      if (!data.title || !data.body) { show(dstatus, dmsg.msgFillTitleBody); return null; }
      if (byDeposit()) {
        data.deposit = deposit.fields();
        if (!data.deposit) { show(dstatus, deposit.fillText); return null; }
      }
      if (draft.dataset.draftId) return write(data);
      creating = write(data);
      try { return await creating; } finally { creating = null; }
    };

    // Вложения (static/memo_attachments.js): новый черновик сохраняется до первого файла.
    window.NecturnMemoDraft = { save: save };

    var saveButton = draft.querySelector("[data-draft-save]");
    saveButton.addEventListener("click", async function () {
      saveButton.disabled = true;
      show(dstatus, "");
      var saved = await save();
      if (saved) show(dstatus, dmsg.msgDraftSaved);
      saveButton.disabled = false;
    });
    sendButton.addEventListener("click", async function () {
      if (!byTemplate() && !recipients.some(checked) && !ackTotal()) {
        show(dstatus, dmsg.msgPickRecipients);
        return;
      }
      if (payment && isMonetary() && !payment.method()) {
        show(dstatus, payment.pickText);
        return;
      }
      sendButton.disabled = true;
      // Файл ждёт, грузится или не загрузился — отправка не уходит (#1743).
      var wait = window.NecturnMemoFiles ? await window.NecturnMemoFiles.hold() : "";
      if (wait !== "") {
        if (wait) show(dstatus, wait);
        sendButton.disabled = false;
        return;
      }
      if (window.NecturnMemoFiles && window.NecturnMemoFiles.basisMissing()) {
        show(dstatus, dmsg.msgBasisRequired);
        sendButton.disabled = false;
        return;
      }
      show(dstatus, "");
      var saved = await save();
      if (saved) {
        var status = await window.NecturnMemoConfirm.run(saved.id, { kind: "send" });
        // Записка банкета (spec 0117 §6) ведёт к следующей неотправленной, остальные — на карточку.
        if (status) { window.location.assign(dmsg.nextHref || saved.href); return; }
      }
      sendButton.disabled = false;
    });
  }

  /* ---------- Черновик объяснительной (memo_explanation.html, PR 5б) ----------
   * Первое сохранение: «Дополнить» → POST {id}/supplement, по требованию или адресату →
   * POST explanations; дальше — POST {id}/explanation. «Подать» — сохранить, затем send. */

  /* Адресата выбрать некого — кнопок нет, форма только говорит об этом (memos_explanations). */
  var explanation = document.querySelector("[data-explanation-draft]");
  if (explanation && explanation.querySelector("[data-draft-send]")) {
    var emsg = explanation.dataset;
    var estatus = explanation.querySelector("[data-draft-status]");
    var field = function (name) { return explanation.querySelector("[name=" + name + "]"); };

    var collectExplanation = function () {
      var data = { title: field("title").value.trim(), body: field("body").value.trim() };
      var addresseeField = field("addressee_id");
      if (addresseeField) data.addressee_id = addresseeField.value;
      return data;
    };

    var saveExplanation = async function () {
      var data = collectExplanation();
      if (!data.title || !data.body) { show(estatus, emsg.msgFillTitleBody); return null; }
      if (data.addressee_id === "") { show(estatus, emsg.msgPickAddressee); return null; }
      var id = emsg.draftId;
      var path = "/" + id + "/explanation";
      if (!id && emsg.supplementOf) path = "/" + emsg.supplementOf + "/supplement";
      else if (!id) {
        path = "/explanations";
        if (emsg.demandId) data.demand_id = emsg.demandId;
      }
      try {
        var saved = await post(emsg.api, path, data);
        if (!id) {
          explanation.dataset.draftId = saved.id;
          // Перезагрузка не создаст вторую запись: адрес — уже правка этой.
          window.history.replaceState(null, "", saved.href + "/edit");
        }
        return saved;
      } catch (error) {
        show(estatus, refusal(emsg, error));
        return null;
      }
    };

    var esave = explanation.querySelector("[data-draft-save]");
    var esend = explanation.querySelector("[data-draft-send]");
    esave.addEventListener("click", async function () {
      esave.disabled = true;
      show(estatus, "");
      if (await saveExplanation()) show(estatus, emsg.msgDraftSaved);
      esave.disabled = false;
    });
    esend.addEventListener("click", async function () {
      esend.disabled = true;
      show(estatus, "");
      var saved = await saveExplanation();
      if (saved) {
        var status = await window.NecturnMemoConfirm.run(saved.id, { kind: "send" });
        if (status) { window.location.assign(saved.href); return; }
      }
      esend.disabled = false;
    });
  }

  /* ---------- Требование объяснения (memo_demand.html): «Получил(а)» ---------- */

  var demand = document.querySelector("[data-memo-demand]");
  var receive = demand && demand.querySelector("[data-demand-receive]");
  if (receive) {
    receive.addEventListener("click", async function () {
      receive.disabled = true;
      var path = "demands/" + demand.dataset.demandId;
      var status = await window.NecturnMemoConfirm.run(path, { kind: "receive" });
      if (status) { window.location.reload(); return; }
      receive.disabled = false;
    });
  }

  /* «Отозвать требование» (затребовавшему до «Получил(а)», #1201): POST без окна подтверждения. */
  var cancelDemand = demand && demand.querySelector("[data-demand-cancel]");
  if (cancelDemand) {
    var dstat = demand.querySelector("[data-demand-status]");
    cancelDemand.addEventListener("click", async function () {
      if (!window.confirm(cancelDemand.dataset.confirm)) return;
      cancelDemand.disabled = true;
      show(dstat, "");
      try {
        var done = await post(demand.dataset.api, "/" + demand.dataset.demandId + "/cancel");
        window.location.assign(done.href);
      } catch (error) {
        show(dstat, error.code === "ERR-MEMO-002" ? demand.dataset.msgChanged : demand.dataset.msgFailed);
        cancelDemand.disabled = false;
      }
    });
  }

  /* ---------- «Затребовать объяснение» (memo_demand_new.html): фото — multipart ---------- */

  var demandForm = document.querySelector("[data-demand-new]");
  if (demandForm) {
    var nmsg = demandForm.dataset;
    var nstatus = demandForm.querySelector("[data-demand-status]");
    var demandRefusal = function (code, reason) {
      if (code === "ERR-FILES-001") return nmsg.msgTooLarge;
      if (code === "ERR-FILES-002" || code === "ERR-FILES-003") return nmsg.msgWrongFile;
      if (code === "ERR-FILES-005" || code === "ERR-FILES-006") return nmsg.msgStorage;
      if (reason === "not_your_service") return nmsg.msgNotYourService;
      if (reason === "leadership") return nmsg.msgLeadership;
      if (reason === "not_a_member") return nmsg.msgMembersChanged;
      return nmsg.msgFailed;
    };
    demandForm.addEventListener("submit", async function (event) {
      event.preventDefault();
      var employee = demandForm.querySelector("[name=employee_id]").value;
      var photo = demandForm.querySelector("[name=photo]").files[0];
      if (!employee) { show(nstatus, nmsg.msgPickEmployee); return; }
      if (!photo) { show(nstatus, nmsg.msgPickPhoto); return; }
      var button = demandForm.querySelector("button[type=submit]");
      button.disabled = true;
      show(nstatus, "");
      var body = new FormData();
      body.append("employee_id", employee);
      body.append("photo", photo, photo.name);
      try {
        // Без Content-Type: границу multipart ставит сам браузер.
        var response = await fetch(nmsg.api, { method: "POST", body: body });
        var data = null;
        try { data = await response.json(); } catch (error) { /* не конверт */ }
        if (response.ok && data && data.href) { window.location.assign(data.href); return; }
        var envelope = (data && data.error) || {};
        var reason = envelope.details && envelope.details[0] ? envelope.details[0].reason : null;
        show(nstatus, demandRefusal(envelope.code, reason));
      } catch (error) {
        show(nstatus, nmsg.msgFailed);
      }
      button.disabled = false;
    });
  }

  /* ---------- Печать (memo_print.html): лист делает @media print в memos.css ---------- */

  document.querySelectorAll("[data-memo-print]").forEach(function (button) {
    button.addEventListener("click", function () { window.print(); });
  });
  /* Номер записки внизу листа — строка position: fixed; там, где поля страницы нет (Chromium до
   * 131, Safari, Firefox), она печаталась бы со сдвигом на прокрутку. На время печати страница —
   * в начале, после неё — где была (#1927). */
  if (document.querySelector("[data-memo-print], [data-print-files]")) {
    var printedFrom = 0;
    window.addEventListener("beforeprint", function () {
      printedFrom = window.scrollY;
      window.scrollTo(0, 0);
    });
    window.addEventListener("afterprint", function () { window.scrollTo(0, printedFrom); });
  }
  /* «Стр. N из M» — поле страницы, его знает только Chromium 131+ (memo_print.css, `memo-paged`):
   * остальным нижнее поле вернуло бы строку браузера с адресом кабинета (слово основателя 01.12). */
  var brands = navigator.userAgentData ? navigator.userAgentData.brands : [];
  var paged = brands.some(function (b) { return b.brand === "Chromium" && Number(b.version) >= 131; });
  if (paged && document.querySelector(".memo-paper-running")) document.documentElement.classList.add("memo-paged");

  /* ---------- Карточка ---------- */

  /* Список рядом с запиской: открытая — в видимой части списка, страница не прыгает. */
  var register = document.querySelector("[data-memo-register]");
  var opened = register && register.querySelector("[aria-current]");
  if (opened && opened.getBoundingClientRect().bottom > window.innerHeight) {
    register.scrollTop = opened.offsetTop - register.clientHeight / 3;
  }

  var card = document.querySelector("[data-memo-card]");
  if (!card) return;
  var cmsg = card.dataset;
  var memoId = cmsg.memoId;
  var cstatus = card.querySelector("[data-memo-status]");

  /* «Мои поручения» ведут на редакцию (#revision-k, spec 0095 §5.1): прежняя лежит
   * в свёрнутом «Прежние редакции» — раскрыть и показать. */
  var revisionTarget = location.hash && document.getElementById(location.hash.slice(1));
  var revisionBox = revisionTarget && revisionTarget.closest("details");
  if (revisionBox) {
    revisionBox.open = true;
    revisionTarget.scrollIntoView();
  }

  /* Записка о возврате: ответ получателя несёт номер показанной редакции (spec 0095 §5) —
   * сервер откажет, если с тех пор её изменили. */
  async function confirmed(intent) {
    show(cstatus, "");
    if (intent.kind !== "send" && cmsg.revision) intent.revision = Number(cmsg.revision);
    var status = await window.NecturnMemoConfirm.run(memoId, intent);
    if (status) window.location.reload();
  }

  card.querySelectorAll("[data-memo-intent]").forEach(function (button) {
    button.addEventListener("click", function () { confirmed({ kind: button.dataset.kind }); });
  });

  /* «Ознакомлен(а)» (§13.4): своё окно подтверждения — …/{id}/ack/begin и …/complete. */
  card.querySelectorAll("[data-memo-ack]").forEach(function (button) {
    button.addEventListener("click", async function () {
      show(cstatus, "");
      var status = await window.NecturnMemoConfirm.run(memoId + "/ack", { kind: "acknowledge" });
      if (status) window.location.reload();
    });
  });

  async function plain(path, body) {
    show(cstatus, "");
    try {
      await post(cmsg.api, "/" + memoId + path, body);
      window.location.reload();
    } catch (error) {
      show(cstatus, refusal(cmsg, error));
    }
  }

  /* Получатель своего этапа (#1278): «Подписать», «На переделку», «Отказ» — окном
   * подтверждения; «Вопрос» — POST без него. Комментарий обязателен у трёх последних. */
  var actForm = card.querySelector("[data-memo-act-form]");
  if (actForm) {
    actForm.addEventListener("submit", function (event) {
      event.preventDefault();
      var act = event.submitter ? event.submitter.value : "sign";
      var comment = actForm.querySelector("textarea").value.trim();
      if (act === "sign") { confirmed({ kind: "sign" }); return; }
      if (!comment) { show(cstatus, cmsg.msgCommentRequired); return; }
      if (act === "question") { plain("/question", { text: comment }); return; }
      confirmed({ kind: act, comment: comment });
    });
  }

  var answerForm = card.querySelector("[data-memo-answer-form]");
  if (answerForm) {
    answerForm.addEventListener("submit", function (event) {
      event.preventDefault();
      var text = answerForm.querySelector("textarea").value.trim();
      if (!text) { show(cstatus, cmsg.msgAnswerRequired); return; }
      plain("/answer", { text: text });
    });
  }

  /* «Напомнить» (§14.4): без перезагрузки — под кнопкой «Напомнили.», кнопка неактивна. */
  var remind = card.querySelector("[data-memo-remind]");
  if (remind) {
    remind.addEventListener("click", async function () {
      var note = card.querySelector("[data-memo-remind-note]");
      remind.disabled = true;
      show(cstatus, "");
      try {
        await post(cmsg.api, "/" + memoId + "/remind");
        show(note, remind.dataset.done);
      } catch (error) {
        show(cstatus, refusal(cmsg, error));
        remind.disabled = false;
      }
    });
  }

  card.querySelectorAll("[data-memo-post]").forEach(function (button) {
    button.addEventListener("click", async function () {
      if (button.dataset.confirm && !window.confirm(button.dataset.confirm)) return;
      button.disabled = true;
      show(cstatus, "");
      try {
        var done = await post(cmsg.api, "/" + memoId + button.dataset.path);
        if (done.href) window.location.assign(done.href);
        else window.location.reload();
      } catch (error) {
        show(cstatus, refusal(cmsg, error));
        button.disabled = false;
      }
    });
  });
})();
