/* Голос «Наставника» (spec 0110 §5; ADR-035; #1615): «Ответить голосом» и «Прослушать» в
 * «Тренировке» (поверх window.MentorChat) и «Прослушать» у статьи «Кодекса».
 *
 * Состояние — #mentor-voice-state (staff_portal/mentor_voice.page_context): адрес, тексты,
 * предел записи и что открыто. Кнопки видны, пока отвечает сервис речи; отказал — скрыты,
 * занятие идёт текстом, а со следующим вопросом спрашиваем сервис снова. «Прослушать» — только
 * у текста, на языке которого есть голос (data-language, spec 0116 §7); подпись этого голоса —
 * строкой #voice-credit: лицензия казахских голосов велит назвать автора.
 *
 * Микрофон включён, только пока идёт ответ: «Стоп», предел времени, уход со страницы и
 * любой другой шаг его выключают. Звук в браузере не сохраняется, текст кладётся в поле —
 * проверку отправляет сам сотрудник. Озвучка запрашивается ссылкой на показанное сервером
 * (вопрос, разбор, номер статьи), длинная — кусками.
 */
(function () {
  "use strict";

  var stateNode = document.getElementById("mentor-voice-state");
  if (!stateNode) return;
  var state = JSON.parse(stateNode.textContent);
  var texts = state.texts;
  var chat = window.MentorChat || null;  /* на «Кодексе» чата нет */
  var statusLine = document.getElementById("voice-status");
  var answerButton = document.getElementById("voice-answer");
  var listenTemplate = document.getElementById("voice-listen");
  var creditLine = document.getElementById("voice-credit");

  var available = false;
  var voices = {};       /* язык → подпись голоса; языка нет — читать на нём некому */
  var asked = false;     /* сервис речи уже спрашивали — на этой странице */
  var stage = "";
  var shown = null;      /* { target, approved, button } — вопрос или разбор «Тренировки» */
  var spent = false;     /* дневной лимит голосовых ответов выбран */
  var playing = null;    /* { button, stop } — что звучит */
  var recording = null;  /* идущая запись или её распознавание */
  var base = "";         /* текст поля до голоса */
  var filled = null;     /* поле сразу после голоса: не правили — новая запись заменит */

  var MIME = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"];
  var canRecord = !!(answerButton && window.MediaRecorder && navigator.mediaDevices &&
    navigator.mediaDevices.getUserMedia);

  function noop() {}

  /* ---------- вид ---------- */

  function paint(button, on, label) {
    button.setAttribute("aria-pressed", on ? "true" : "false");
    button.querySelector("span").textContent = label;
  }

  function say(text) {
    if (chat) statusLine.textContent = text || texts.notice;
    else if (text && window.StaffWindows) window.StaffWindows.toast(text, null);
  }

  /* Строка шага «ответ», когда голос молчит: почему кнопок нет или предупреждение об ИИ. */
  function hint() {
    if (stage !== "answer") return "";
    if (shown && !shown.approved) return texts.draft;
    if (!available) return texts.unavailable;
    return spent ? texts.limit : "";
  }

  function update() {
    if (answerButton) {
      answerButton.hidden = !(available && canRecord && !spent && stage === "answer" &&
        shown && shown.target === "question" && shown.approved);
    }
    var heard = false;
    var credits = [];
    document.querySelectorAll(".mentor-listen").forEach(function (button) {
      var credit = available ? voices[button.dataset.language] : undefined;
      button.hidden = credit === undefined || stage === "wait";
      if (credit !== undefined) heard = true;
      if (credit && credits.indexOf(credit) < 0) credits.push(credit);
    });
    if (!chat && statusLine) statusLine.hidden = !heard;
    creditLine.hidden = !credits.length;
    creditLine.textContent = texts.credit.split("{credit}").join(credits.join("; "));
  }

  async function checkService() {
    asked = true;
    try {
      var response = await fetch(state.api);
      var answer = response.ok ? await response.json() : {};
      available = answer.available === true;
      voices = answer.voices || {};
    } catch (error) {
      available = false;
    }
    update();
    if (chat && !recording && !playing) say(hint());
  }

  function serviceFailed() {
    available = false;
    update();
    say(chat && stage === "answer" ? texts.unavailable : texts.listen_unavailable);
  }

  async function errorCode(response) {
    if (response.status === 401) window.location.reload();  /* сессия истекла: на вход */
    try {
      return (await response.json()).error.code;
    } catch (error) {
      return String(response.status);
    }
  }

  /* ---------- «Прослушать» ---------- */

  var player = new Audio();

  /* iPhone разрешает звук только в самом нажатии, а озвучка приходит позже: пустой звук,
   * сыгранный в нажатии, открывает этому же элементу и следующие. */
  function silence() {
    var view = new DataView(new ArrayBuffer(46));
    var text = function (at, value) {
      for (var i = 0; i < value.length; i += 1) view.setUint8(at + i, value.charCodeAt(i));
    };
    text(0, "RIFF"); view.setUint32(4, 38, true); text(8, "WAVEfmt ");
    view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
    view.setUint32(24, 8000, true); view.setUint32(28, 16000, true);
    view.setUint16(32, 2, true); view.setUint16(34, 16, true);
    text(36, "data"); view.setUint32(40, 2, true);
    return new Blob([view.buffer], { type: "audio/wav" });
  }
  var silentUrl = URL.createObjectURL(silence());

  function hush() {
    if (!playing) return;
    playing.stop.abort();
    player.pause();
    paint(playing.button, false, texts.listen);
    playing = null;
  }

  async function fetchPart(target, article, part, stop) {
    var response = await fetch(state.api + "/speak", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target: target, article_number: article, part: part }),
      signal: stop.signal
    });
    if (!response.ok) throw new Error(await errorCode(response));
    return {
      audio: await response.blob(),
      total: Number(response.headers.get("X-Voice-Parts")) || 1
    };
  }

  function play(audio, stop) {
    return new Promise(function (resolve, reject) {
      var url = URL.createObjectURL(audio);
      var over = false;
      function finish(error) {
        if (over) return;
        over = true;
        URL.revokeObjectURL(url);
        stop.signal.removeEventListener("abort", aborted);
        if (error) reject(error);
        else resolve();
      }
      function aborted() { finish(new Error("stopped")); }
      stop.signal.addEventListener("abort", aborted);
      player.onended = function () { finish(null); };
      player.onerror = function () { finish(new Error("audio")); };
      player.src = url;
      player.play().catch(finish);
    });
  }

  async function listen(button, target, article) {
    var again = playing && playing.button === button;
    hush();
    if (again) return;
    cancelRecording();
    var stop = new AbortController();
    playing = { button: button, stop: stop };
    paint(button, true, texts.stop);
    player.onended = player.onerror = null;
    player.src = silentUrl;
    player.play().catch(noop);
    if (chat) say(texts.loading);
    var failed = false;
    try {
      var next = fetchPart(target, article, 0, stop);
      for (var part = 0, total = 1; part < total; part += 1) {
        var spoken = await next;
        total = spoken.total;
        if (part + 1 < total) {
          next = fetchPart(target, article, part + 1, stop);
          next.catch(noop);  /* ошибку следующего куска увидит следующий шаг цикла */
        }
        if (chat) say("");
        await play(spoken.audio, stop);
      }
    } catch (error) {
      failed = !stop.signal.aborted;
    }
    if (stop.signal.aborted) return;  /* остановил hush(): кнопка уже перекрашена */
    playing = null;
    paint(button, false, texts.listen);
    if (failed) serviceFailed();
    else if (chat) say(hint());
  }

  /* ---------- «Ответить голосом» ---------- */

  function idle() {
    recording = null;
    answerButton.disabled = false;
    paint(answerButton, false, texts.answer);
  }

  function release(mine) {
    window.clearInterval(mine.timer);
    if (mine.stream) mine.stream.getTracks().forEach(function (track) { track.stop(); });
  }

  /* Микрофон выключается, а записанное выбрасывается: отвечают текстом или ушли дальше. */
  function cancelRecording() {
    if (!recording) return;
    var mine = recording;
    mine.cancelled = true;
    mine.stop.abort();
    if (mine.recorder && mine.recorder.state !== "inactive") mine.recorder.stop();
    release(mine);
    idle();
  }

  function finishRecording() {
    if (recording && recording.recorder && recording.recorder.state !== "inactive") {
      recording.recorder.stop();
    }
  }

  async function startRecording() {
    hush();
    var mine = { chunks: [], cancelled: false, stop: new AbortController(), timer: 0 };
    recording = mine;
    try {
      mine.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (mine.cancelled) { release(mine); return; }  /* передумал, пока браузер спрашивал */
      var type = MIME.find(function (name) { return window.MediaRecorder.isTypeSupported(name); });
      mine.recorder = new window.MediaRecorder(mine.stream,
        type ? { mimeType: type, audioBitsPerSecond: 32000 } : {});
    } catch (error) {
      release(mine);
      if (!mine.cancelled) { idle(); say(texts.no_microphone); }
      return;
    }
    mine.recorder.ondataavailable = function (event) {
      if (event.data.size) mine.chunks.push(event.data);
    };
    mine.recorder.onstop = function () {
      release(mine);
      if (!mine.cancelled) recognize(mine);
    };
    mine.recorder.start();
    var started = performance.now();
    var tick = function () {
      var seconds = (performance.now() - started) / 1000;
      paint(answerButton, true, texts.stop + " · " + Math.floor(seconds) + " с");
      if (seconds >= state.max_seconds - 1) finishRecording();
    };
    tick();
    mine.timer = window.setInterval(tick, 250);
    say(texts.recording);
  }

  async function recognize(mine) {
    answerButton.disabled = true;
    paint(answerButton, false, texts.answer);
    say(texts.recognizing);
    var type = mine.recorder.mimeType || "audio/webm";
    var code = "";
    var text = "";
    try {
      var response = await fetch(state.api + "/transcribe", {
        method: "POST",
        headers: { "Content-Type": type },
        body: new Blob(mine.chunks, { type: type }),
        signal: mine.stop.signal
      });
      if (response.ok) text = (await response.json()).text;
      else code = await errorCode(response);
    } catch (error) {
      code = "network";
    }
    mine.chunks = [];
    if (mine.cancelled) return;
    idle();
    if (text) {
      fill(text);
      say(texts.check);
    } else if (!code || code === "ERR-SPEECH-003" || code === "ERR-PLATFORM-011") {
      say(texts.not_heard);
    } else if (code === "ERR-MENTOR-009") {
      spent = true;
      update();
      say(texts.limit);
    } else {
      serviceFailed();
    }
  }

  /* Написанное руками остаётся перед распознанным; повторная запись заменяет прошлую,
   * если её не правили. */
  function fill(text) {
    if (chat.input.value !== filled) base = chat.input.value.trim();
    chat.setText(base ? base + " " + text : text);
    filled = chat.input.value;
    if (window.matchMedia("(hover: hover)").matches) chat.input.focus();
  }

  /* ---------- «Тренировка» ---------- */

  /* `text` — что показано: approved и language события `done` или состояния страницы. */
  function show(message, target, text) {
    if (shown && shown.button) shown.button.remove();
    var button = null;
    if (text.approved) {
      button = listenTemplate.content.firstElementChild.cloneNode(true);
      button.dataset.language = text.language;
      button.addEventListener("click", function () { listen(button, target, null); });
      message.appendChild(button);
    }
    shown = { button: button, target: target, approved: text.approved };
    filled = null;
    /* Сервис отказал на прошлом вопросе — вдруг уже отвечает. */
    if (asked && !available) checkService();
  }

  if (chat) {
    chat.voice.shown = show;
    chat.voice.stage = function (name) {
      stage = name;
      hush();
      cancelRecording();
      update();
      say(hint());
    };
    if (canRecord) {
      answerButton.addEventListener("click", function () {
        if (recording) finishRecording();
        else startRecording();
      });
    }
    /* Телефон погас или страницу свернули — микрофон не слушает фоном. */
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) finishRecording();
    });
    window.addEventListener("pagehide", cancelRecording);
    var messages = chat.log.querySelectorAll(".mentor-msg-bot");
    if (state.shown && messages.length) {
      show(messages[messages.length - 1], state.shown.target, state.shown);
    }
    stage = chat.isOpen() ? "answer" : "after";
  } else {
    document.querySelectorAll(".mentor-listen[data-article]").forEach(function (button) {
      button.addEventListener("click", function () {
        listen(button, "article", button.dataset.article);
      });
    });
  }
  checkService();
})();
