/* «Наставник»: ход экзамена (spec 0048 §12; #779, #888) поверх чата static/mentor_chat.js.
 *
 * «Начать экзамен» — POST /exam/start (JSON: ход попытки), затем вопрос потоком
 * /exam/next. Ответ уходит в /exam/answer с attempt_id и turn — попыткой и номером
 * хода, которые видит сотрудник: вопрос сменился в другой вкладке — ERR-MENTOR-004,
 * а не проверка не того вопроса. В done проверки — ход: засчитан ли ответ, итог.
 * Над лентой — полоса хода (#exam-progress): номер вопроса, тема и счёт; пока экзамен
 * идёт, выбор темы спрятан, «Начать заново» открывает начальный экран. Назначенный экзамен
 * (spec 0072 §3) — кнопка у карточки «Назначены вам» (.exam-assigned-start): в /exam/start
 * вместо главы — assignment_id; снят или не для служб сотрудника — ERR-MENTOR-006 и его текст. Тексты и ход попытки при
 * загрузке — #mentor-exam-state (templates/mentor_chat.html); всё — узлами DOM, без innerHTML.
 * Назначенный не сдан — «Пройти ещё раз» в карточке итога повторяет то же назначение, а
 * кнопка экзамена для себя остаётся «Начать экзамен»: иначе пересдача шла бы мимо итогов
 * менеджера (#1218).
 */
(function () {
  "use strict";

  var chat = window.MentorChat;
  var stateNode = document.getElementById("mentor-exam-state");
  if (!chat || !stateNode) return;

  var state = JSON.parse(stateNode.textContent);
  var texts = state.texts;
  var progress = state.progress;  /* идущая попытка или null */
  var api = chat.root.dataset.api;
  var topic = document.getElementById("exam-topic");
  var start = document.getElementById("exam-start");
  var nextButton = document.getElementById("exam-next");
  var restart = document.getElementById("exam-restart");
  var strip = document.getElementById("exam-progress");
  var stripLabel = document.getElementById("exam-progress-label");
  var stripBar = document.getElementById("exam-progress-bar");
  var stripTally = document.getElementById("exam-progress-tally");
  var stripTopic = strip.querySelector(".mentor-progress-meta span");
  var restartConfirmed = false;
  var startLabel = start.textContent;
  /* С чего начата идущая попытка: {body, topic} для повтора назначенной. Попытка с прошлой
   * загрузки — назначенная, если её тема совпала с темой карточки «Назначены вам». */
  var origin = null;
  if (progress) {
    document.querySelectorAll(".exam-assigned-start").forEach(function (button) {
      if (button.dataset.topic === state.topic) {
        origin = { body: { assignment_id: button.dataset.assignment }, topic: state.topic };
      }
    });
  }

  function format(template, values) {
    return template.replace(/\{(\w+)\}/g, function (all, key) {
      return values[key] === undefined ? all : String(values[key]);
    });
  }

  function addLine(className, text) {
    var line = document.createElement("p");
    line.className = className;
    line.textContent = text;
    chat.log.appendChild(line);
    chat.scrollDown();
  }

  /* Полоса хода: «Вопрос 3 из 10», шкала отвеченных, тема и счёт; нет попытки — спрятана. */
  function showProgress() {
    strip.hidden = !progress;
    if (!progress) return;
    stripLabel.textContent = format(texts.progress, {
      n: Math.min(progress.answered + 1, progress.total), total: progress.total
    });
    stripBar.max = progress.total;
    stripBar.value = progress.answered;
    stripTally.textContent = format(texts.tally, progress);
  }

  function showResult(exam) {
    var card = document.createElement("div");
    card.className = "mentor-result " + (exam.passed ? "mentor-result-pass" : "mentor-result-fail");
    var title = document.createElement("b");
    title.textContent = format(exam.passed ? texts.passed : texts.failed, exam);
    var score = document.createElement("p");
    score.textContent = format(texts.score, exam);
    card.appendChild(title);
    card.appendChild(score);
    var assigned = origin && origin.body.assignment_id ? origin : null;
    if (assigned && !exam.passed) {
      var again = document.createElement("button");
      again.type = "button";
      again.className = "btn btn-primary";
      again.textContent = texts.again;
      again.addEventListener("click", function () { begin(assigned.body, assigned.topic); });
      card.appendChild(again);
    }
    chat.log.appendChild(card);
    chat.scrollDown();
  }

  async function next() {
    if (chat.isBusy() || !progress) return;
    var label = format(texts.label, { n: progress.answered + 1, total: progress.total });
    chat.stage("wait");
    var result = await chat.call("/exam/next", { attempt_id: progress.attempt_id }, label);
    if (result && result.type === "done" && result.exam) {
      progress = result.exam;
      showProgress();
      chat.setOpen(true);
      chat.stage("answer");
      if (window.matchMedia("(hover: hover)").matches) chat.input.focus();
    } else {
      chat.stage("after");  /* вопрос не дошёл — можно взять ещё раз */
    }
  }

  chat.exam.answer = function (message) {
    return chat.call("/exam/answer", {
      message: message, attempt_id: progress.attempt_id, turn: progress.turn
    });
  };

  chat.exam.checked = function (result) {
    progress = result.exam;
    if (!progress.counted) addLine("mentor-note", texts.not_counted);
    if (progress.finished) {
      showResult(progress);
      start.textContent = origin && origin.body.assignment_id ? startLabel : texts.again;
      progress = null;
      origin = null;
      showProgress();
      chat.stage("setup");
    } else {
      showProgress();
      chat.stage("after");
    }
  };

  function clearLog() {
    chat.log.querySelectorAll(".mentor-msg, .mentor-note, .mentor-cut, .mentor-result")
      .forEach(function (node) { node.remove(); });
  }

  /* Текст отказа «Начать экзамен»: назначенный недоступен — свой, иначе «не отвечает». */
  async function refusal(response) {
    try {
      var payload = await response.json();
      if (payload.error && payload.error.code === "ERR-MENTOR-006") return texts.unavailable_assigned;
    } catch (error) { /* не JSON — общий текст */ }
    return chat.root.dataset.unavailable;
  }

  /* Новая попытка: body — {chapter_number} экзамена для себя или {assignment_id}. */
  async function begin(body, topicText) {
    if (chat.isBusy()) return;
    if (progress && !restartConfirmed && !window.confirm(texts.restart)) return;
    chat.setBusy(true);
    var response = null;
    try {
      response = await fetch(api + "/exam/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      });
    } catch (error) { /* нет связи — ниже та же строка, что при отказе */ }
    chat.setBusy(false);
    if (response && response.status === 401) {
      window.location.reload();  /* сессия истекла: страница уведёт на вход */
      return;
    }
    if (!response || !response.ok) {
      addLine("mentor-cut", response ? await refusal(response) : chat.root.dataset.unavailable);
      return;
    }
    progress = await response.json();
    origin = { body: body, topic: topicText };
    restartConfirmed = false;
    stripTopic.textContent = topicText;
    clearLog();
    chat.hello.hidden = true;
    chat.setOpen(false);
    showProgress();
    await next();
  }

  start.addEventListener("click", function () {
    begin({ chapter_number: topic.value ? Number(topic.value) : null },
      topic.options[topic.selectedIndex].text);
  });

  document.querySelectorAll(".exam-assigned-start").forEach(function (button) {
    button.addEventListener("click", function () {
      begin({ assignment_id: button.dataset.assignment }, button.dataset.topic);
    });
  });

  /* «Начать заново» посреди экзамена: спросить один раз и вернуть начальный экран —
   * «Назначены вам» и выбор темы экзамена для себя. */
  restart.addEventListener("click", function () {
    if (chat.isBusy() || !window.confirm(texts.restart)) return;
    restartConfirmed = true;
    clearLog();
    strip.hidden = true;
    chat.hello.hidden = false;
    chat.setOpen(false);
    chat.stage("setup");
  });

  nextButton.addEventListener("click", next);

  /* Попытка идёт, а открытого вопроса нет (вопрос оборвался, страницу обновили). */
  if (progress && !chat.isOpen()) chat.stage("after");
})();
