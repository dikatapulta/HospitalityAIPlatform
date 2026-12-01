/* Сигнал кабинета (spec 0039 §3, issue #381): звук, счётчик в заголовке вкладки
 * и уведомление на компьютере о невзятых заявках — на каждой странице отеля.
 *
 * У отеля «только кабинет» (staff-бота нет) сигнал — единственный путь, которым
 * заявка зовёт персонал. Поэтому:
 * - опрос идёт и на фоновой вкладке (в отличие от queue.js) — ради фона сигнал
 *   и существует;
 * - собственный отказ сигнал не глотает: 401/403 и четыре неудачных опроса
 *   подряд дают плашку, заголовок вкладки и один нисходящий звук (§3.3).
 *
 * Ванильный JS без сборки (ADR-014), отдельный файл — CSP default-src 'self'.
 * Разметки JS не рисует: плашки и кнопки живут в layout.html, здесь только
 * `hidden` и `document.title`; строки замечаний клонируются из <template> и
 * текст в них — только textContent. Звук — Web Audio (генерируется в браузере,
 * без файла и без правки CSP). Данные — `GET …/api/requests/signal`: заявки
 * (только `new`, без текста гостя), номера доски выездов (spec 0046 §7) и
 * взятые «долго в работе» (spec 0028 §8). Заявка, которую подняли напоминания
 * гостя (spec 0070 §5), звучит в обоих списках с числом напоминаний в ключе.
 */
(function () {
  "use strict";

  var POLL_INTERVAL_MS = 15000;
  /* Зависший запрос — тоже отказ: без таймаута он держал бы флаг «в полёте»,
   * и сигнал замолчал бы без плашки. */
  var POLL_TIMEOUT_MS = 10000;
  var URGENT_REPEAT_MS = 20000;
  var FAILURES_BEFORE_OFFLINE = 4;

  var root = document.getElementById("signal");
  if (!root) return;
  var signalUrl = root.dataset.url;
  var queueUrl = root.dataset.queueUrl;
  var turnoversUrl = root.dataset.turnoversUrl;
  var baseTitle = document.title;
  /* Звать не о чем: ни очереди, ни доски в наборе разделов отеля (spec 0087) —
   * плашек о звуке и уведомлениях нет, опрос держит плашки сессии и связи. */
  var silent = "silent" in root.dataset;

  var banners = {};
  root.querySelectorAll("[data-signal-banner]").forEach(function (element) {
    banners[element.dataset.signalBanner] = element;
  });
  var notifyBlock = root.querySelector("[data-signal-notify]");
  var notifyButton = root.querySelector("[data-signal-notify-on]");
  var notifyDenied = root.querySelector("[data-signal-notify-denied]");
  var soundButton = root.querySelector("[data-signal-sound-on]");
  var remarksBlock = root.querySelector("[data-signal-remarks]");
  var remarksList = root.querySelector("[data-signal-remarks-list]");
  var remarkRow = root.querySelector("[data-signal-remark-row]");
  var remarksOk = root.querySelector("[data-signal-remarks-ok]");
  /* Короткая сессия (spec 0073 §2): без «Запомнить меня» кабинет после простоя
   * запирается, а опрос сигнала сервер пропускает и дальше — заявки звенят. */
  var keepaliveUrl = root.dataset.keepaliveUrl;
  var keepaliveButton = root.querySelector("[data-signal-keepalive]");
  var sessionBanners = {};
  root.querySelectorAll("[data-signal-session]").forEach(function (element) {
    sessionBanners[element.dataset.signalSession] = element;
  });
  var LOCK_WARNING_SECONDS = 120;

  var FAILURE_TITLES = {
    "logged-out": "⚠ Войдите заново — кабинет не зовёт",
    offline: "⚠ Нет связи — кабинет не зовёт"
  };

  /* ---------- Звук ---------- */

  var AudioContextClass = window.AudioContext || window.webkitAudioContext;
  var audio = null;
  try {
    audio = AudioContextClass ? new AudioContextClass() : null;
  } catch (error) {
    audio = null;
  }

  /* [частота Гц, сдвиг с, длительность с]: новая заявка и просрочка — короткое
   * «динь-дон» вверх; срочная — три частых высоких; отказ сигнала — нисходящий,
   * чтобы его не спутали с заявкой. */
  var SOUNDS = {
    chime: [[880, 0, 0.18], [1318.5, 0.16, 0.3]],
    urgent: [[1046.5, 0, 0.14], [1046.5, 0.2, 0.14], [1046.5, 0.4, 0.14]],
    failure: [[659.3, 0, 0.25], [440, 0.25, 0.5]]
  };

  function soundOn() {
    return audio !== null && audio.state === "running";
  }

  function tone(frequency, offset, duration) {
    var start = audio.currentTime + offset;
    var oscillator = audio.createOscillator();
    var gain = audio.createGain();
    oscillator.type = "triangle";
    oscillator.frequency.setValueAtTime(frequency, start);
    gain.gain.setValueAtTime(0.0001, start);
    gain.gain.exponentialRampToValueAtTime(0.4, start + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, start + duration);
    oscillator.connect(gain);
    gain.connect(audio.destination);
    oscillator.start(start);
    oscillator.stop(start + duration + 0.05);
  }

  function play(name) {
    if (!soundOn()) return;
    try {
      SOUNDS[name].forEach(function (note) { tone(note[0], note[1], note[2]); });
    } catch (error) {
      /* Звук не сыграл — счётчик, плашки и уведомления работают без него. */
    }
  }

  /* Плашка — по состоянию звука в браузере, а не по «было ли нажатие на этой
   * странице»: Chromium переносит разрешение на следующие страницы сайта, и
   * там плашки быть не должно (§3.4). Без Web Audio плашка бессмысленна —
   * нажатие ничего не включит. */
  function updateSoundBanner() {
    banners["sound-off"].hidden = silent || audio === null || soundOn();
  }

  function unlockAudio() {
    if (audio === null || soundOn()) return Promise.resolve();
    return audio.resume().then(updateSoundBanner, updateSoundBanner);
  }

  if (audio !== null) {
    audio.addEventListener("statechange", updateSoundBanner);
    /* Звук включает первое нажатие в ЛЮБОМ месте страницы (§3.4). */
    ["click", "keydown", "touchend"].forEach(function (type) {
      document.addEventListener(type, unlockAudio, true);
    });
    unlockAudio();
  }
  updateSoundBanner();
  soundButton.addEventListener("click", function () {
    /* Сотрудник слышит, что звук заработал, — это и проверка колонок. */
    unlockAudio().then(function () { play("chime"); });
  });

  /* ---------- Уведомления на компьютере ---------- */

  /* Android Chrome без service worker и iOS Safari вне установленного
   * веб-приложения уведомлений не показывают (§3.4) — там кнопки нет. */
  function isMobile() {
    var data = navigator.userAgentData;
    if (data && typeof data.mobile === "boolean") return data.mobile;
    return /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent);
  }
  var notificationsSupported = "Notification" in window && !isMobile();

  function updateNotifyControls() {
    var permission = notificationsSupported ? Notification.permission : "unsupported";
    notifyBlock.hidden = silent || permission !== "default";
    notifyDenied.hidden = silent || permission !== "denied";
  }
  updateNotifyControls();
  notifyButton.addEventListener("click", function () {
    try {
      Notification.requestPermission().then(updateNotifyControls, updateNotifyControls);
    } catch (error) {
      updateNotifyControls();
    }
  });

  /* У строк до дневной нумерации номера нет — уведомление без «#». */
  function numberOf(item) {
    return item.daily_number === null ? "" : " #" + item.daily_number;
  }

  function placeLine(item) {
    return item.room_number ? "Комната " + item.room_number + " · " + item.category_name
      : item.category_name;
  }

  function showNotification(title, body, tag, url) {
    if (!notificationsSupported || Notification.permission !== "granted") return;
    /* Кабинет перед глазами — хватает звука, счётчика и плашки. */
    if (!document.hidden && document.hasFocus()) return;
    try {
      /* Notification показывает текст как есть, разметку не разбирает. */
      var notification = new Notification(title, { body: body, tag: tag });
      notification.onclick = function () {
        window.focus();
        window.location.href = url;
        notification.close();
      };
    } catch (error) {
      /* Браузер не умеет уведомления со страницы — остаются звук и счётчик. */
    }
  }

  function notify(title, item, kind, extra) {
    showNotification(
      title, placeLine(item) + (extra || ""), "request-" + item.id + "-" + kind, queueUrl
    );
  }

  /* Гость напоминает (spec 0070 §7): «Гость напоминает второй раз: #12»; поднятая
   * с первого напоминания (уже просрочена) — «Гость напоминает о заявке #12». Сути
   * заявки нет — как и у остальных уведомлений. */
  function guestTitle(item) {
    var count = item.guest_reminders;
    if (count <= 1) return "Гость напоминает о заявке" + numberOf(item);
    var head = count === 2 ? "Гость напоминает второй раз"
      : "Гость напоминает уже " + count + "-й раз";
    return head + (item.daily_number === null ? "" : ": #" + item.daily_number);
  }

  /* Номера доски выездов (spec 0046 §7): «704 — выезд» / «Проверьте номер»,
   * «704 убран» / «Примите номер», «704 — замечание» / текст горничной;
   * «срочно к часу» (spec 0062 §5) — «1504 — срочно к 11:00» / «Возьмите этот
   * номер первым», убранный — «Номер убран — примите его первым»; продление —
   * «1504 — продлили» / «Гость остаётся — выезда сегодня не будет», без даты. */
  var CALL_TITLES = {
    inspect: " — выезд", accept: " убран", remark: " — замечание", extended: " — продлили"
  };
  var CALL_BODIES = {
    inspect: "Проверьте номер", accept: "Примите номер",
    extended: "Гость остаётся — выезда сегодня не будет"
  };

  function notifyCall(item) {
    var title = item.room_number + CALL_TITLES[item.kind];
    var body = item.kind === "remark" ? item.note : CALL_BODIES[item.kind];
    if (item.kind === "urgent") {
      title = item.room_number + " — срочно к " + item.needed_by;
      body = item.cleaned ? "Номер убран — примите его первым" : "Возьмите этот номер первым";
    }
    showNotification(title, body, "turnover-" + item.id + "-" + item.kind, turnoversUrl);
  }

  /* ---------- Что уже прозвучало ---------- */

  /* sessionStorage вкладки, а не память страницы: иначе заявка, пришедшая,
   * пока сотрудник переходил со страницы на страницу, тихо вошла бы в «уже
   * виденное» (§3.3). Хранилище недоступно — работает память страницы.
   * `null` — первое открытие кабинета в этой вкладке. Версия в ключе: записи
   * без службы (до spec 0042) после выкатки прочитались бы как «ничего не
   * звучало», и все невзятые прозвучали бы разом. Список `raised` (третья
   * ступень, spec 0045 §4) добавлен без смены версии: у записи без него уже
   * поднятые заявки молча считаются прозвучавшими. Так же добавлены номера доски
   * (`turnovers`, spec 0046 §7), закрытые «Понятно» замечания (`dismissed`) и
   * «долго в работе» (`stalled`, spec 0028 §8), и поднятые гостем (`guest`,
   * spec 0070 §5). */
  var storageKey = "staff-signal:v2:" + signalUrl;

  function readSeen() {
    try {
      var stored = JSON.parse(window.sessionStorage.getItem(storageKey) || "null");
      if (stored && Array.isArray(stored.announced) && Array.isArray(stored.overdue)) {
        return stored;
      }
    } catch (error) {
      /* Нет хранилища или запись испорчена — как первое открытие. */
    }
    return null;
  }

  function writeSeen(value) {
    try {
      window.sessionStorage.setItem(storageKey, JSON.stringify(value));
    } catch (error) {
      /* Память страницы — `seen` ниже. */
    }
  }

  function asSet(ids) {
    var set = {};
    ids.forEach(function (id) { set[id] = true; });
    return set;
  }

  /* «Прозвучало» — пара «заявка + служба» (spec 0042 §2.4): переданная в другую
   * службу невзятая заявка звучит заново, для новой службы она и есть новая. */
  function announceKey(item) {
    return item.id + "|" + item.category_name;
  }

  /* Число напоминаний в ключе: каждое новое напоминание после подъёма звучит один
   * раз (тот же состав, что ключ `guest:` у рассылки пуша). */
  function guestKey(item) {
    return item.id + "|" + item.guest_reminders;
  }

  /* Номер доски звучит на каждом шаге, который зовёт: выезд и «убран» — разные
   * зовы одного пути. У срочного в ключе срок и «убран» — новое время и убранный
   * номер звучат заново; у продления — новый срок выезда: второе продление звучит
   * заново (тот же состав, что `TurnoverCallView.journal_key`). */
  function callKey(item) {
    var parts = [item.id, item.kind];
    if (item.needed_by_at) parts.push(item.needed_by_at);
    if (item.extended_until) parts.push(item.extended_until);
    if (item.cleaned) parts.push("cleaned");
    return parts.join("|");
  }

  function isRemark(item) {
    return item.kind === "remark";
  }

  /* Сведение, а не шаг: замечание и продление (spec 0062 §3) звучат, но в счётчик
   * вкладки не входят — нажимать по ним на доске нечего. */
  function isNotice(item) {
    return isRemark(item) || item.kind === "extended";
  }

  var seen = readSeen();

  /* ---------- Срочная: повтор каждые 20 с до «Взять» ---------- */

  var hasUrgent = false;
  var failureState = null;
  var urgentTimer = null;

  function urgentTick() {
    urgentTimer = null;
    if (!hasUrgent || failureState !== null) return;
    play("urgent");
    urgentTimer = setTimeout(urgentTick, URGENT_REPEAT_MS);
  }

  function urgentNow() {
    clearTimeout(urgentTimer);
    urgentTick();
  }

  function keepUrgentRepeating() {
    if (hasUrgent && urgentTimer === null) urgentTimer = setTimeout(urgentTick, URGENT_REPEAT_MS);
  }

  /* ---------- Опрос ---------- */

  /* ---------- Замечания ресепшену: плашка до «Понятно» ---------- */

  /* «Один раз» (spec 0046 §7): замечание звучит и всплывает уведомлением один
   * раз на вкладку, а плашка с текстом висит до «Понятно» — или пока сервер его
   * присылает (полчаса с замечания: потом гость уже ушёл, текст есть на доске).
   * В счётчик вкладки замечание не входит — нажимать по нему нечего. */
  var shownRemarks = [];

  function renderRemarks(calls) {
    var dismissed = seen !== null && Array.isArray(seen.dismissed) ? asSet(seen.dismissed) : {};
    var remarks = calls.filter(function (item) { return isRemark(item) && !dismissed[item.id]; });
    shownRemarks = remarks.map(function (item) { return item.id; });
    remarksList.replaceChildren();
    remarks.forEach(function (item) {
      var row = remarkRow.content.firstElementChild.cloneNode(true);
      row.querySelector("[data-remark-room]").textContent = item.room_number;
      row.querySelector("[data-remark-note]").textContent = item.note;
      remarksList.appendChild(row);
    });
    remarksBlock.hidden = remarks.length === 0;
  }

  remarksOk.addEventListener("click", function () {
    if (seen !== null) {
      seen.dismissed = (Array.isArray(seen.dismissed) ? seen.dismissed : []).concat(shownRemarks);
      writeSeen(seen);
    }
    shownRemarks = [];
    remarksBlock.hidden = true;
  });

  function updateTitle(count) {
    if (failureState !== null) {
      document.title = FAILURE_TITLES[failureState];
    } else if (count > 0) {
      document.title = (hasUrgent ? "🚨 " : "") + "(" + count + ") " + baseTitle;
    } else {
      document.title = baseTitle;
    }
  }

  /* Что изменилось с прошлого опроса. Бросает на непонятном ответе — и это
   * отказ опроса, а не тишина (pollOnce). */
  function compare(unclaimed, calls, stalled) {
    var first = seen === null;
    var announced = first ? {} : asSet(seen.announced);
    var overdueSeen = first ? {} : asSet(seen.overdue);
    /* null — запись без `raised` (до spec 0045): поднятые не звучат. */
    var raisedSeen = first || !Array.isArray(seen.raised) ? null : asSet(seen.raised);
    /* null — запись без `turnovers` (до spec 0046 §7): номера доски не звучат. */
    var callsSeen = first || !Array.isArray(seen.turnovers) ? null : asSet(seen.turnovers);
    var dismissed = first || !Array.isArray(seen.dismissed) ? {} : asSet(seen.dismissed);
    /* null — запись без `stalled` (до spec 0028 §8): «долго в работе» не звучат. */
    var stalledSeen = first || !Array.isArray(seen.stalled) ? null : asSet(seen.stalled);
    /* null — запись без `guest` (до spec 0070): поднятые гостем не звучат. */
    var guestSeen = first || !Array.isArray(seen.guest) ? null : asSet(seen.guest);
    var changes = {
      first: first, fresh: [], newlyOverdue: [], newlyRaised: [], freshCalls: [], freshStalled: [],
      newlyGuest: [], freshGuestInWork: []
    };
    /* Новое «уже прозвучало» — только из текущего списка: взятые и закрытые
     * выпадают сами, и хранилище не растёт. */
    var next = {
      announced: [], overdue: [], raised: [], turnovers: [], dismissed: [], stalled: [], guest: []
    };
    /* «Долго в работе» — один звук и одно уведомление на взятие: закрытая или
     * возвращённая в очередь заявка выпадает из списка и после нового срока
     * позовёт снова. Взятая, поднятая гостем, — по напоминанию. В счётчик
     * вкладки не входит — он про невзятые. */
    stalled.forEach(function (item) {
      if (item.is_guest_raised && guestSeen !== null && !guestSeen[guestKey(item)]) {
        changes.freshGuestInWork.push(item);
      } else if (item.is_stalled && stalledSeen !== null && !stalledSeen[item.id]) {
        changes.freshStalled.push(item);
      }
      if (item.is_stalled) next.stalled.push(item.id);
      if (item.is_guest_raised) next.guest.push(guestKey(item));
    });
    calls.forEach(function (item) {
      if (callsSeen !== null && !callsSeen[callKey(item)]) changes.freshCalls.push(item);
      next.turnovers.push(callKey(item));
      if (isRemark(item) && dismissed[item.id]) next.dismissed.push(item.id);
    });
    unclaimed.forEach(function (item) {
      if (!first && !announced[announceKey(item)]) {
        changes.fresh.push(item);
      } else if (
        !first && item.is_guest_raised && guestSeen !== null && !guestSeen[guestKey(item)]
      ) {
        changes.newlyGuest.push(item);
      } else if (!first && item.is_raised && raisedSeen !== null && !raisedSeen[item.id]) {
        changes.newlyRaised.push(item);
      } else if (!first && item.is_overdue && !overdueSeen[item.id]) {
        changes.newlyOverdue.push(item);
      }
      next.announced.push(announceKey(item));
      if (item.is_overdue) next.overdue.push(item.id);
      if (item.is_raised) next.raised.push(item.id);
      if (item.is_guest_raised) next.guest.push(guestKey(item));
    });
    seen = next;
    writeSeen(seen);
    return changes;
  }

  function announce(unclaimed, calls, changes) {
    hasUrgent = unclaimed.some(function (item) { return item.is_urgent; });
    var waiting = calls.filter(function (item) { return !isNotice(item); });
    updateTitle(unclaimed.length + waiting.length);
    renderRemarks(calls);

    /* Первое открытие: звучат только срочные — остальное уже видно счётчиком
     * и в очереди (§3.3). */
    var urgentArrived = changes.fresh.some(function (item) { return item.is_urgent; });
    if (urgentArrived || (changes.first && hasUrgent)) {
      urgentNow();
    } else if (
      changes.fresh.length > 0 || changes.newlyOverdue.length > 0 ||
      changes.newlyRaised.length > 0 || changes.freshCalls.length > 0 ||
      changes.freshStalled.length > 0 || changes.newlyGuest.length > 0 ||
      changes.freshGuestInWork.length > 0
    ) {
      play("chime");
    }
    keepUrgentRepeating();

    /* Третья ступень (spec 0045 §4): ресепшен и менеджер слышат заявку, которую
     * служба не взяла за два срока. Впервые увиденная поднятая заявка для них
     * не «новая» — её ждут давно. */
    function notifyRaised(item) {
      notify("Никто не взял заявку" + numberOf(item), item, "raised", " · ждёт " + item.age_label);
    }
    function notifyGuest(item) {
      notify(guestTitle(item), item, "guest", " · ждёт " + item.age_label);
    }
    changes.fresh.forEach(function (item) {
      if (item.is_guest_raised && !item.is_urgent) {
        notifyGuest(item);
        return;
      }
      if (item.is_raised && !item.is_urgent) {
        notifyRaised(item);
        return;
      }
      var title = item.is_urgent ? "🚨 Срочная заявка"
        : item.is_order ? "Новый заказ"
        : item.is_booking ? "Запрос на столик"
        : item.showroom_kind === "group" ? "Групповой запрос"
        : item.showroom_kind === "booking" ? "Запрос на бронирование" : "Новая заявка";
      notify(title + numberOf(item), item, "new");
    });
    changes.newlyGuest.forEach(notifyGuest);
    changes.newlyRaised.forEach(notifyRaised);
    changes.newlyOverdue.forEach(function (item) {
      notify("Заявка" + numberOf(item) + " ждёт уже " + item.age_label, item, "overdue");
    });
    changes.freshCalls.forEach(notifyCall);
    changes.freshStalled.forEach(function (item) {
      notify(
        "Заявка" + numberOf(item) + " в работе уже " + item.in_work_label, item, "stalled",
        " · сделано — нажмите «Готово»"
      );
    });
    changes.freshGuestInWork.forEach(function (item) {
      notify(guestTitle(item), item, "guest", " · в работе " + item.in_work_label);
    });
  }

  function setBanner(state) {
    banners["logged-out"].hidden = state !== "logged-out";
    banners.offline.hidden = state !== "offline";
  }

  /* `session` ответа: null у запомненной — плашек нет; при отказе опроса
   * плашки сессии прячутся — говорит плашка отказа. */
  function showSession(session) {
    var state = null;
    if (session && session.locked) {
      state = "locked";
    } else if (session && session.locks_in !== null && session.locks_in <= LOCK_WARNING_SECONDS) {
      state = "locks-soon";
    }
    Object.keys(sessionBanners).forEach(function (key) {
      sessionBanners[key].hidden = key !== state;
    });
  }

  /* Отказ звучит один раз на эпизод: повтор превратил бы короткий деплой в
   * сирену. Данные о срочной устарели — её повтор молчит до первого удачного
   * опроса. */
  function enterFailure(state) {
    var wasHealthy = failureState === null;
    if (!wasHealthy && failureState !== "offline") return;
    failureState = state;
    hasUrgent = false;
    clearTimeout(urgentTimer);
    urgentTimer = null;
    setBanner(state);
    showSession(null);
    updateTitle(0);
    if (wasHealthy) play("failure");
  }

  var failures = 0;

  function countFailure() {
    failures += 1;
    if (failures >= FAILURES_BEFORE_OFFLINE && failureState === null) enterFailure("offline");
  }

  async function pollOnce() {
    var controller = new AbortController();
    var timer = setTimeout(function () { controller.abort(); }, POLL_TIMEOUT_MS);
    try {
      var response = await fetch(signalUrl, {
        cache: "no-store",
        headers: { Accept: "application/json" },
        signal: controller.signal
      });
      /* Сессию закрыли или истёк её срок; 403 — в этом браузере вошли в другой
       * отель. На вход сигнал НЕ уходит, как queue.js: в фоне это тоже тишина. */
      if (response.status === 401 || response.status === 403) {
        enterFailure("logged-out");
        return;
      }
      if (!response.ok) {
        countFailure();
        return;
      }
      var data = await response.json();
      /* Отказ снимает только разобранный ответ: ошибка разбора тоже дойдёт до
       * плашки, а не замолчит, и не сбросит её на каждом опросе. */
      var changes = compare(data.unclaimed, data.turnovers, data.stalled);
      failures = 0;
      failureState = null;
      setBanner(null);
      showSession(data.session);
      announce(data.unclaimed, data.turnovers, changes);
    } catch (error) {
      countFailure();
    } finally {
      clearTimeout(timer);
    }
  }

  var inFlight = false;
  var again = false;

  async function poll() {
    if (inFlight) {
      again = true;
      return;
    }
    inFlight = true;
    try {
      await pollOnce();
    } finally {
      inFlight = false;
    }
    if (again) {
      again = false;
      poll();
    }
  }

  /* «Продолжить работу»: POST — действие человека, он и продлевает сессию на
   * сервере; запертую уже не продлить (401) — это покажет следующий опрос. */
  if (keepaliveButton) {
    keepaliveButton.addEventListener("click", async function () {
      keepaliveButton.disabled = true;
      try {
        await fetch(keepaliveUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: "{}"
        });
      } catch (error) {
        /* Нет сети — плашка останется, кнопку можно нажать снова. */
      } finally {
        keepaliveButton.disabled = false;
      }
      poll();
    });
  }

  setInterval(poll, POLL_INTERVAL_MS);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) poll();
  });
  /* «Взять» в очереди (queue.js) — опрос сразу: повтор срочной не должен
   * звучать ещё 15 секунд после нажатия. */
  document.addEventListener("staff-queue-changed", poll);
  /* Шаг на доске выездов (turnovers.js) — счётчик номеров сразу. */
  document.addEventListener("staff-turnovers-changed", poll);
  poll();
})();
