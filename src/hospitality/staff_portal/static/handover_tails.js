/* Вкладка «Хвосты» передачи смены (spec 0103 §5, #1562; templates/_handover_tails.html).
 *
 * Правил здесь нет — их держит модуль shift_handover: скрипт шлёт вписанное и перезагружает
 * вкладку. Новый хвост — POST {api} {rooms, kind, amount, currency, text}; поле хвоста — POST
 * {api}/{id}/fields {name, value}, когда из поля ушли; примечание — {api}/{id}/notes {text};
 * исход — {api}/{id}/close {outcome}, а у кнопки с data-confirm — окно подтверждения
 * (memo_confirm.js, window.NecturnMemoConfirm.run с intent {kind: "close", outcome}), у кнопки
 * с data-colleague — окно коллеги (colleague_confirm.js) с intent {kind: "return_here", signer};
 * «Открыть заново» — {api}/{id}/reopen, «Стереть текст» — {api}/{id}/erase-text. Валюта
 * выбирается только у «Ценностей на хранении», у остальных видов — валюта отеля. После
 * перезагрузки раскрыт тот хвост, с которым работали (#tail-{id}). Тексты — data-msg-*.
 *
 * Вписанное, чего сервер ещё не принял (unsaved), держит любое действие, как на «Кассе»
 * (handover.js): иначе хвост закрылся бы с прежней суммой, а ошибка пропала бы с
 * перезагрузкой. После принятой правки страница перечитывается — у хвоста могли смениться
 * кнопки и итоги, — но не под рукой: пока вписывают рядом, нажимают или на экране ошибка, ждёт.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-handover-tails]");
  if (!root) return;
  var api = root.dataset.api;
  var errorBox = root.querySelector("[data-error]");
  var VALUABLES = "valuables";
  var unsaved = new Set(); // поля, вписанное в которые сервер ещё не принял
  var queue = Promise.resolve(); // поля уходят по одному: ответы не обгоняют друг друга
  var accepted = null; // поле, чья правка принята, а страница ещё прежняя
  var acting = false; // идёт действие: страницу перечитает оно само
  var pressed = false; // кнопка нажата, но не отпущена: change из поля уходит раньше click
  var leaving = false; // страница уже перечитывается: новое действие оборвалось бы на полпути

  function show(text) {
    errorBox.textContent = text || "";
    errorBox.hidden = !text;
  }

  async function post(url, body) {
    var response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
    var data = await response.json().catch(function () { return null; });
    if (!response.ok) {
      var envelope = (data && data.error) || {};
      var failure = new Error(envelope.code || String(response.status));
      failure.code = envelope.code;
      failure.problem = ((envelope.details || [])[0] || {}).problem;
      throw failure;
    }
    return data;
  }

  function reload(tailId) {
    leaving = true;
    var hash = tailId ? "#tail-" + tailId : "";
    window.history.replaceState(null, "", window.location.pathname + window.location.search + hash);
    window.location.reload();
  }

  // Хвост изменил коллега (или своя правка), и кнопка страницы ему уже не подходит: закрыт,
  // исходу теперь нужно подтверждение или старший — перечитать.
  function outdated(error) {
    return error.code === "ERR-HANDOVER-002" || error.code === "ERR-HANDOVER-005" ||
      error.problem === "confirmation";
  }

  function refused(error) {
    if (outdated(error)) {
      show(root.dataset.msgStale);
      window.setTimeout(function () { reload(); }, 1500);
    } else if (error.problem === "text_required" || error.problem === "rooms") {
      show(root.dataset.msgRequired);
    } else {
      show(root.dataset.msgFailed);
    }
  }

  function tailId(field) { return field.closest("[data-tail]").dataset.id; }

  function refresh() {
    if (!accepted || acting || pressed || leaving || unsaved.size || !errorBox.hidden) return;
    var active = document.activeElement;
    var typing = active !== accepted && root.contains(active) && active.matches("input, select");
    root.querySelectorAll("[data-tail-note], [data-tail-new] input").forEach(function (el) {
      if (el.value) typing = true;
    });
    if (!typing) reload(tailId(accepted));
  }

  async function send(field) {
    var typed = field.value;
    try {
      await post(api + "/" + tailId(field) + "/fields", { name: field.name, value: typed });
      // Пока ответ шёл, поле могли поправить снова — тогда оно ждёт своей отправки.
      if (field.value === typed) {
        unsaved.delete(field);
        field.classList.remove("is-invalid");
        accepted = field;
      }
      if (!root.querySelector(".is-invalid")) show("");
    } catch (error) {
      field.classList.add("is-invalid");
      refused(error);
    }
  }

  function save(field) {
    unsaved.add(field);
    queue = queue.then(function () { return send(field); });
    return queue;
  }

  // Всё вписанное принято сервером? Непринятое отправляется ещё раз (связь могла вернуться);
  // отказ — ошибка на экране и курсор в поле, а действие не идёт.
  async function settled() {
    var active = document.activeElement;
    if (active && active.dataset.tailField !== undefined) active.blur(); // change ещё не ушёл
    await queue;
    unsaved.forEach(save);
    await queue;
    if (!unsaved.size) return true;
    var field = unsaved.values().next().value;
    field.closest("details").open = true;
    field.focus();
    return false;
  }

  // Одно действие за раз и только после принятых полей.
  async function perform(button, action) {
    if (acting || leaving) return;
    acting = true;
    button.disabled = true;
    try {
      if (await settled()) await action();
    } catch (error) {
      refused(error);
    } finally {
      acting = false;
      button.disabled = false;
      refresh();
    }
  }

  document.addEventListener("pointerdown", function (event) {
    pressed = Boolean(event.target.closest("button"));
  });
  ["pointerup", "pointercancel"].forEach(function (type) {
    document.addEventListener(type, function () {
      window.setTimeout(function () { pressed = false; refresh(); }, 0); // click — раньше
    });
  });
  root.addEventListener("focusout", function () { window.setTimeout(refresh, 0); });

  // Валюта — только у «Ценностей на хранении»; у остальных видов — валюта отеля (первая в списке).
  function syncCurrency(kindSelect, currencySelect) {
    if (!kindSelect || !currencySelect) return;
    var free = kindSelect.value === VALUABLES;
    if (!free) currencySelect.selectedIndex = 0;
    currencySelect.disabled = !free;
  }

  var form = root.querySelector("[data-tail-new]");
  if (form) {
    var kind = form.querySelector("[data-tail-kind]");
    var currency = form.querySelector("[data-tail-currency]");
    syncCurrency(kind, currency);
    kind.addEventListener("change", function () { syncCurrency(kind, currency); });
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      perform(form.querySelector("[type=submit]"), async function () {
        var data = new FormData(form);
        await post(api, {
          rooms: data.get("rooms") || "",
          kind: data.get("kind"),
          amount: data.get("amount") || "",
          currency: currency.disabled ? "" : currency.value,
          text: data.get("text") || ""
        });
        reload();
      });
    });
  }

  root.querySelectorAll("[data-tail]").forEach(function (card) {
    var id = card.dataset.id;
    var base = api + "/" + id;
    card.id = "tail-" + id;
    var kindField = card.querySelector('[data-tail-field][name="kind"]');
    var currencyField = card.querySelector('[data-tail-field][name="currency"]');
    syncCurrency(kindField, currencyField);

    card.querySelectorAll("[data-tail-field]").forEach(function (field) {
      field.addEventListener("change", function () { save(field).then(refresh); });
    });

    async function act(button) {
      var action = button.dataset.tailAction;
      if (button.hasAttribute("data-tail-close")) {
        var outcome = button.dataset.outcome;
        if (button.hasAttribute("data-colleague")) {
          var returned = await window.NecturnColleagueConfirm.run(base, function (answer) {
            return { kind: "return_here", signer: answer.signer };
          });
          if (returned) reload();
          return;
        }
        if (button.hasAttribute("data-confirm")) {
          var done = await window.NecturnMemoConfirm.run(id, { kind: "close", outcome: outcome });
          if (done) reload();
          return;
        }
        await post(base + "/close", { outcome: outcome });
        reload();
      } else if (action === "note") {
        var note = card.querySelector("[data-tail-note]");
        if (!note.value.trim()) { note.focus(); return; }
        await post(base + "/notes", { text: note.value });
        reload(id);
      } else if (action === "reopen") {
        await post(base + "/reopen");
        reload(id);
      } else if (action === "erase-text") {
        if (!window.confirm(root.dataset.msgErase)) return;
        await post(base + "/erase-text");
        reload(id);
      }
    }

    card.querySelectorAll("[data-tail-close], [data-tail-action]").forEach(function (button) {
      button.addEventListener("click", function () {
        return perform(button, function () { return act(button); });
      });
    });
  });

  var opened = window.location.hash.indexOf("#tail-") === 0
    ? document.getElementById(window.location.hash.slice(1))
    : null;
  if (opened) {
    var more = opened.querySelector("details");
    if (more) more.open = true;
    opened.scrollIntoView({ block: "center" });
  }
})();
