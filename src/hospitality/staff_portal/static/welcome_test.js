/* Welcome-тренинг: «Проверь себя» (spec 0118 §7, §11).
 *
 * Вопрос за вопросом: выбрал вариант — «Ответить» — сервер отдаёт разбор: верно ли, правильный
 * вариант и почему. Попытка живёт на сервере: закрыл страницу — вернулся на тот же вопрос. Ответ
 * ушёл, а разбор потерялся — тот же вариант шлётся ещё раз и засчитан один раз. Адреса и слова —
 * #welcome-test-state (templates/welcome_test.html); всё — узлами DOM, без innerHTML.
 */
(function () {
  "use strict";

  var node = document.getElementById("welcome-test-state");
  if (!node) return;
  var state = JSON.parse(node.textContent);
  var words = state.words;
  var label = document.getElementById("welcome-quiz-label");
  var text = document.getElementById("welcome-quiz-text");
  var options = document.getElementById("welcome-quiz-options");
  var why = document.getElementById("welcome-quiz-why");
  var steps = document.getElementById("welcome-quiz-steps");
  var status = document.getElementById("welcome-quiz-status");
  var go = document.getElementById("welcome-quiz-go");
  var done = document.getElementById("welcome-quiz-done");
  var test = null;    /* состояние попытки с сервера: номер вопроса, вопрос или итог */
  var choice = null;  /* выбранный вариант открытого вопроса */
  var action = start;

  function format(template, values) {
    return template.replace(/\{(\w+)\}/g, function (all, key) {
      return values[key] === undefined ? all : String(values[key]);
    });
  }

  function say(message) {
    status.textContent = message;
    status.hidden = !message;
  }

  function button(title, next, enabled) {
    go.textContent = title;
    go.disabled = !enabled;
    action = next;
  }

  async function post(path, body) {
    var response;
    try {
      response = await fetch(state.api + path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      });
    } catch (error) {
      say(words.failed);
      return null;
    }
    if (response.ok) return response.json();
    if (response.status === 401) window.location.reload();
    if (response.status === 409) {
      /* Вопросы сменились или попытку вели в другой вкладке: начатую вернёт сервер. */
      say(words.test_changed);
      button(words.test_start, start, true);
    } else {
      say(words.failed);
    }
    return null;
  }

  function clear() {
    say("");
    options.textContent = "";
    why.hidden = true;
    steps.hidden = true;
    steps.textContent = "";
  }

  async function start() {
    go.disabled = true;
    var result = await post("", {});
    go.disabled = false;
    if (!result) return;
    test = result;
    ask();
  }

  function ask() {
    clear();
    choice = null;
    label.textContent = format(words.test_question, { n: test.turn + 1, total: test.question_count });
    text.textContent = test.question.text;
    test.question.options.forEach(function (title, index) {
      var row = document.createElement("label");
      var input = document.createElement("input");
      var name = document.createElement("span");
      row.className = "welcome-quiz-option";
      input.type = "radio";
      input.name = "welcome-quiz";
      input.addEventListener("change", function () {
        choice = index;
        go.disabled = false;
      });
      name.textContent = title;
      row.appendChild(input);
      row.appendChild(name);
      options.appendChild(row);
    });
    button(words.test_answer, answer, false);
    text.focus();
  }

  async function answer() {
    go.disabled = true;
    var rows = options.querySelectorAll(".welcome-quiz-option");
    var inputs = options.querySelectorAll("input");
    inputs.forEach(function (input) { input.disabled = true; });
    say("");
    var sent = choice;
    var result = await post("/answer", { attempt_id: test.attempt_id, turn: test.turn, choice: sent });
    if (!result) {
      /* Разбор мог потеряться после записи — другой вариант сервер уже не примет. */
      go.disabled = false;
      return;
    }
    rows[result.correct_option].dataset.state = "right";
    if (!result.correct) rows[sent].dataset.state = "wrong";
    var verdict = result.correct
      ? words.test_right
      : format(words.test_wrong, { answer: test.question.options[result.correct_option] });
    /* «Почему: рана опасна» менеджер пишет после двоеточия — здесь это новое предложение. */
    why.textContent = verdict + ". " + result.explanation.charAt(0).toUpperCase() +
      result.explanation.slice(1);
    why.dataset.state = result.correct ? "right" : "wrong";
    why.hidden = false;
    test = result.test;
    if (test.question) button(words.test_next, ask, true);
    else button(words.test_result, finish, true);
  }

  function finish() {
    clear();
    var values = { percent: test.percent, pass_percent: test.pass_percent };
    label.textContent = "";
    text.textContent = format(test.passed ? words.test_ok : words.test_bad, values);
    why.textContent = test.passed ? words.test_ok_text : words.test_bad_text;
    why.dataset.state = test.passed ? "right" : "wrong";
    why.hidden = false;
    test.review_steps.forEach(function (step) {
      var link = document.createElement("a");
      link.className = "btn btn-secondary";
      link.href = state.steps + "/" + step.key;
      link.textContent = step.title;
      steps.appendChild(link);
    });
    steps.hidden = !test.review_steps.length;
    done.hidden = !test.passed;
    go.hidden = test.passed;
    if (!test.passed) button(words.test_again, start, true);
    text.focus();
  }

  go.addEventListener("click", function () { action(); });
})();
