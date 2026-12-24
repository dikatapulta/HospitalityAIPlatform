// Экран меню (spec 0038 §4): карточки товаров, полоса «Корзина» и подсветка раздела.
// Вклеивается на место своей метки в menu.js (menu/page.py) и пользуется его `state`,
// `cat`, `cart`, `itemsOf`, `setBar`, `topbar` и надписями.
  // Плашка с буквой — у товара без фото. С фото (`has-photo`) буквы нет: пока оно грузится, виден
  // спокойный фон, не загрузилось — фото уходит, и буква возвращается (#1747).
  function plate(item) {
    let h = 0;
    for (const ch of String(item.id)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
    const [a, b] = PLATES[h % PLATES.length];
    const img = item.photo_file_id ? '<img src="' + esc(base + "/menu/photos/" + item.photo_file_id) + '" alt="" loading="lazy" decoding="async">' : "";
    return '<span class="photo' + (img ? " has-photo" : "") + '" style="--a:' + a + ";--b:" + b + '" aria-hidden="true">' + esc(L(item.names).charAt(0).toUpperCase()) + img + "</span>";
  }
  function control(item) {
    const q = cart()[item.id] || 0;
    if (!item.is_available) return '<span class="sold-out">' + esc(t("sold_out")) + "</span>";
    if (!cat().accepting_orders) return "";
    if (!q) return '<button class="add-btn" data-add="' + esc(item.id) + '" aria-label="' + esc(t("add") + ": " + L(item.names)) + '">' + I.plus + "</button>";
    return '<div class="stepper pop"><button data-dec="' + esc(item.id) + '" aria-label="' + esc(t("less")) + '">' + I.minus + '</button><b class="num">' + q +
      '</b><button data-add="' + esc(item.id) + '" aria-label="' + esc(t("more")) + '">' + I.plus + "</button></div>";
  }
  function card(item) {
    const desc = L(item.descriptions);
    return '<article class="dish' + (item.is_available ? "" : " stopped") + '" data-item="' + esc(item.id) + '"><div class="dish-photo-wrap"><button class="dish-open" data-open="' +
      esc(item.id) + '" aria-label="' + esc(L(item.names)) + '">' + plate(item) + "</button>" + control(item) + "</div>" +
      '<div class="dish-body"><span class="dish-price num">' + money(item.price_minor) + '</span><h3 class="dish-name">' + esc(L(item.names)) +
      "</h3>" + (desc ? '<p class="dish-desc">' + esc(desc) + "</p>" : "") + "</div></article>";
  }

  // top — куда встать после отрисовки («Назад» к меню); без него прокрутка остаётся как есть.
  function renderMenu(top) {
    const c = cat();
    state.drawn = state.data;
    let h = topbar("chat", t("back_chat"), t("title"), t("room", {room: state.data.room_number}), langSwitch());
    if (!c) { app.innerHTML = h + '<p class="empty">' + esc(t("empty_catalog")) + "</p>"; setBar(""); return; }
    if (state.data.catalogs.length > 1) {
      h += '<div class="tabs" role="tablist">' + state.data.catalogs.map((x) => '<button role="tab" data-tab="' + esc(x.catalog) +
        '" aria-selected="' + (x.catalog === state.catalog) + '">' + (x.catalog === "shop" ? I.bag : I.chef) + esc(t("tab_" + x.catalog)) + "</button>").join("") + "</div>";
    }
    h += '<div class="hero"><h1>' + esc(tc("hero")) + '</h1><div class="facts"><span class="fact">' + I.wallet + esc(t("fact_pay")) +
      '</span><span class="fact">' + (c.delivery_note ? I.clock + esc(L(c.delivery_note)) : I.chef + esc(tc("fact_after"))) + "</span></div></div>";
    if (!c.accepting_orders) h += '<div class="notice" role="status">' + I.info + "<b>" + esc(tc("closed")) + "</b><span>" + esc(t("closed_note")) + "</span></div>";
    for (const o of state.data.orders.filter((x) => x.catalog === state.catalog)) {
      h += '<button class="order-pill" data-order="' + esc(o.id) + '"><span class="dot' + (o.stage === "paid" ? " paid" : "") + '"></span><div><b>' +
        esc(t("order_n", {n: o.number}) + " · " + t("stage_" + o.stage)) + "</b><span>" + esc(stepSub(o, o.stage)) + "</span></div>" + I.chev + "</button>";
    }
    if (!c.sections.length) { app.innerHTML = h + '<p class="empty">' + esc(t("empty_catalog")) + "</p>"; setBar(""); return; }
    h += '<nav class="chips-wrap"><div class="chips" id="chips">' + c.sections.map((s, n) => '<button class="chip" data-chip="' + n + '" aria-current="' + (n === state.section) + '">' + esc(L(s.names)) + "</button>").join("") + "</div></nav>";
    h += c.sections.map((s, n) => '<section class="section" id="sec-' + n + '" data-section="' + n + '"><h2>' + esc(L(s.names)) + '</h2><div class="grid">' + s.items.map(card).join("") + "</div></section>").join("");
    app.innerHTML = h;
    cartBar();
    if (top) window.scrollTo(0, top);
    spy(true);
  }

  // Полоса «Корзина» выезжает, когда появляется; дальше в той же кнопке меняются число и сумма (#1747).
  function cartBar() {
    const lines = cartLines(), shown = $('[data-act="cart"]', barInner);
    if (!cat().accepting_orders) { setBar('<button class="cta center" disabled>' + esc(t("closed_bar")) + "</button>"); return; }
    if (!lines.length) { setBar(""); return; }
    const html = '<span class="left"><span class="count num">' + count(lines) + "</span>" + esc(t("cart")) + '</span><span class="num">' + money(estimate(lines).subtotal_minor) + "</span>";
    if (shown) shown.innerHTML = html;
    else setBar('<button class="cta' + (bar.hidden ? " rise" : "") + '" data-act="cart">' + html + "</button>");
  }
  // Корзина изменилась на экране меню: меняются только кнопки этих блюд и полоса. Меню целиком не
  // пересобирается — фото не мигают, чипсы и прокрутка стоят, фокус остаётся на кнопке блюда (#1747).
  function updateMenu() {
    if (!$(".dish", app)) return; // каталог закрыли, товаров на экране нет
    const items = itemsOf(cat());
    for (const dish of app.querySelectorAll(".dish")) {
      const item = items[dish.dataset.item], old = $(".add-btn, .stepper", dish);
      if (!item || !old) continue;
      const qty = cart()[item.id] || 0, shown = $(".num", old);
      if (qty === (shown ? Number(shown.textContent) : 0)) continue;
      if (qty && shown) { shown.textContent = qty; continue; }
      const focused = old.contains(document.activeElement);
      old.outerHTML = control(item);
      if (focused) $("[data-add]", dish).focus({preventScroll: true});
    }
    cartBar();
  }

  // Подсветка чипса раздела под чипсами (в конце прокрученной страницы — последнего), и ряд чипсов
  // подъезжает к нему (#755). Перерисовка меню (now) ставит ряд сразу, прокрутка — плавно.
  function spy(now) {
    const secs = document.querySelectorAll(".section"), row = $("#chips");
    if (state.screen !== "menu" || !secs.length || !row) return;
    let cur = secs[0];
    for (const sec of secs) if (sec.getBoundingClientRect().top <= 130) cur = sec;
    if (scrollY > 0 && innerHeight + scrollY >= document.documentElement.scrollHeight - 4) cur = secs[secs.length - 1];
    state.section = Number(cur.dataset.section);
    for (const chip of row.querySelectorAll(".chip")) {
      const on = chip.dataset.chip === cur.dataset.section;
      if (on && (now || chip.getAttribute("aria-current") !== "true")) {
        row.scrollBy({left: chip.getBoundingClientRect().left - row.getBoundingClientRect().left - 16, behavior: now || REDUCED ? "auto" : "smooth"});
      }
      chip.setAttribute("aria-current", String(on));
    }
  }

  // Фото не загрузилось (хранилище недоступно) — убрать его, под ним плашка с буквой. error не всплывает.
  document.addEventListener("error", (e) => {
    if (!e.target.matches || !e.target.matches(".photo img")) return;
    e.target.parentNode.classList.remove("has-photo"); e.target.remove();
  }, true);
