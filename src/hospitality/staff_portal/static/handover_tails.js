/* Вкладка «Хвосты» передачи смены (spec 0103 §5, #1562; templates/_handover_tails.html).
 *
 * Правил здесь нет — их держит модуль shift_handover: скрипт шлёт вписанное и перезагружает
 * вкладку. Новый хвост — POST {api} {rooms, kind, amount, currency, text}; поле хвоста — POST
 * {api}/{id}/fields {name, value}, когда из поля ушли; примечание — {api}/{id}/notes {text};
 * исход — {api}/{id}/close {outcome}, а у кнопки с data-confirm — окно подтверждения
 * (memo_confirm.js, window.NecturnMemoConfirm.run с intent {kind: "close", outcome});
 * «Открыть заново» — {api}/{id}/reopen, «Стереть текст» — {api}/{id}/erase-text. Валюта
 * выбирается только у «Ценностей на хранении», у остальных видов — валюта отеля. После
 * перезагрузки раскрыт тот хвост, с которым работали (#tail-{id}). Тексты — data-msg-*.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-handover-tails]");
  if (!root) return;
  var api = root.dataset.api;
  var errorBox = root.querySelector("[data-error]");
  var VALUABLES = "valuables";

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
    var hash = tailId ? "#tail-" + tailId : "";
    window.history.replaceState(null, "", window.location.pathname + window.location.search + hash);
    window.location.reload();
  }

  function refused(error) {
    if (error.code === "ERR-HANDOVER-002") {
      show(root.dataset.msgStale);
      window.setTimeout(function () { reload(); }, 1500);
    } else if (error.problem === "text_required" || error.problem === "rooms") {
      show(root.dataset.msgRequired);
    } else {
      show(root.dataset.msgFailed);
    }
  }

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
    form.addEventListener("submit", async function (event) {
      event.preventDefault();
      var data = new FormData(form);
      var button = form.querySelector("[type=submit]");
      button.disabled = true;
      try {
        await post(api, {
          rooms: data.get("rooms") || "",
          kind: data.get("kind"),
          amount: data.get("amount") || "",
          currency: currency.disabled ? "" : currency.value,
          text: data.get("text") || ""
        });
        reload();
      } catch (error) {
        refused(error);
      } finally {
        button.disabled = false;
      }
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
      field.addEventListener("change", async function () {
        try {
          await post(base + "/fields", { name: field.name, value: field.value });
          reload(id);
        } catch (error) {
          refused(error);
        }
      });
    });

    async function act(button) {
      var action = button.dataset.tailAction;
      if (button.hasAttribute("data-tail-close")) {
        var outcome = button.dataset.outcome;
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
      button.addEventListener("click", async function () {
        button.disabled = true;
        try {
          await act(button);
        } catch (error) {
          refused(error);
        } finally {
          button.disabled = false;
        }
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
