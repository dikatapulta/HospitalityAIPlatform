/* «Наставник»: «Урок дня» (spec 0114 §6–7; #1617) поверх чата static/mentor_chat.js.
 *
 * «Начать» и «Дальше» — POST /lesson/question: перед текстом вопроса приходит событие step —
 * номер вопроса, статья и правило (текст статьи кодекса, не модели), если его показывают до
 * вопроса. Ответ — POST /lesson/answer; в done: completed — урок пройден, graded — оценка
 * разобрана. Какой вопрос следующий, решает сервер.
 * Состояние при загрузке и тексты — #mentor-lesson-state (templates/mentor_lesson.html); всё —
 * узлами DOM, без innerHTML. Правило, вопрос и разбор — на языке занятия (spec 0116 §5): у статьи
 * без проверенного перевода — по-русски, с пометкой над вопросом (chat.language).
 */
(function () {
  "use strict";

  var chat = window.MentorChat;
  var stateNode = document.getElementById("mentor-lesson-state");
  if (!chat || !stateNode) return;

  var state = JSON.parse(stateNode.textContent);
  var texts = state.texts;
  var finish = document.getElementById("lesson-finish");
  var rule = null;               /* карточка правила вопроса, на который ещё не ответили */
  var round = 0;                 /* «Начать заново» — ответ, пришедший после, уже не к этой ленте */
  var waiting = state.waiting;   /* в уроке осталась статья без ответа */

  function format(template, values) {
    return template.replace(/\{(\w+)\}/g, function (all, key) {
      return values[key] === undefined ? all : String(values[key]);
    });
  }

  function line(tag, className, text) {
    var node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  }

  function ruleCard(step) {
    var card = line("div", "card mentor-rule", "");
    card.appendChild(line("b", "mentor-label", texts.rule));
    var body = line("p", "mentor-rule-text", step.rule.text);
    body.lang = step.language;
    card.appendChild(body);
    card.appendChild(line("p", "mentor-rule-source",
      format(texts.source, { source: step.rule.source })));
    return card;
  }

  /* О чём вопрос: подпись над ним и, если велел урок, правило перед ним. */
  chat.lesson.step = function (step, message) {
    chat.label(message, format(texts.label, step));
    if (rule) rule.remove();  /* прошлый вопрос не дошёл — его правило придёт снова */
    rule = step.rule ? ruleCard(step) : null;
    if (rule) message.parentNode.insertBefore(rule, message);
  };

  async function ask() {
    if (chat.isBusy()) return;
    var mine = round;
    chat.stage("wait");
    var result = await chat.call("/lesson/question", {});
    if (mine !== round) return;
    var asked = !!(result && result.type === "done");
    chat.setOpen(asked);
    chat.stage(asked ? "answer" : "after");  /* не дошёл — «Дальше» возьмёт его ещё раз */
    if (asked && window.matchMedia("(hover: hover)").matches) chat.input.focus();
  }

  chat.lesson.answer = function (message) {
    return chat.call("/lesson/answer", { message: message });
  };

  chat.lesson.checked = function (result) {
    rule = null;
    if (!result.graded) chat.log.appendChild(line("p", "mentor-note", texts.ungraded));
    waiting = !result.completed;
    finish.hidden = waiting;
    chat.stage(waiting ? "after" : "done");
    chat.scrollDown();
  };

  /* Диалог стёрт, а урок остаётся: расписание и ответы дня «Начать заново» не трогает. */
  chat.lesson.reset = function () {
    round += 1;
    rule = null;
    chat.log.querySelectorAll(".mentor-rule, .mentor-note, .mentor-past")
      .forEach(function (node) { node.remove(); });
    chat.hello.hidden = !finish.hidden;
    chat.stage(waiting ? "setup" : "done");
  };

  document.getElementById("lesson-start").addEventListener("click", ask);
  document.getElementById("lesson-next").addEventListener("click", ask);

  if (state.step) {
    chat.language(chat.log.lastElementChild, state.step);
    chat.lesson.step(state.step, chat.log.lastElementChild);
    chat.scrollDown();
  } else if (!waiting) {
    chat.stage("done");
  }
})();
