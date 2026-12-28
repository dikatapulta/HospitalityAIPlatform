/* Welcome-тренинг: экраны менеджера и старшего (spec 0118 §13; templates/welcome_manage*.html).
 *
 * Адрес действий и тексты — #welcome-manage-state. Действия — JSON по CSRF-контракту, архив и
 * фото — multipart/form-data, Origin браузер добавляет сам. Удалось — страница перезагружается:
 * списки, состояния и числа считает сервер. Отказ — строкой [data-manage-status] или у формы.
 * Ответ сервера показывается только textContent: в тексте ошибки — слова из чужого архива.
 */
(function () {
  "use strict";

  var stateNode = document.getElementById("welcome-manage-state");
  if (!stateNode) return;
  var state = JSON.parse(stateNode.textContent);
  var texts = state.texts;
  var status = document.querySelector("[data-manage-status]");

  /* На телефоне вкладки листаются пальцем: открытая — на виду, а не за краем. */
  var tab = document.querySelector('.tabs [aria-current="page"]');
  if (tab) tab.scrollIntoView({ block: "nearest", inline: "center" });

  function say(text) {
    status.textContent = text;
    status.hidden = !text;
    if (text) status.scrollIntoView({ block: "nearest" });
  }

  /* Коды, чей текст пишет сервер и пишет по-русски: архив — с файлом и строкой, файлы — с размером. */
  function problem(code, message) {
    if (code === "ERR-MENTOR-011" || code.indexOf("ERR-FILES-") === 0) return message;
    if (code === "ERR-MENTOR-014") return texts.replaced || texts.changed;
    if (code === "ERR-MENTOR-013" || code === "ERR-AUTH-008") return texts.changed;
    return "";
  }

  /* {data} — ответ; {error} — что сказать; {silent} — ответа не было вовсе. */
  async function send(path, options) {
    try {
      var response = await fetch(state.api + path, options);
      if (response.status === 401) { window.location.reload(); return { error: texts.failed }; }
      var data = null;
      try { data = await response.json(); } catch (error) { /* не JSON: ответил не кабинет */ }
      if (response.ok && data) return { data: data };
      if (!data) return { error: texts.failed, silent: true };
      var known = data.error ? problem(data.error.code, data.error.message) : "";
      return { error: known || texts.failed, status: response.status };
    } catch (failure) {
      return { error: texts.failed, silent: true };
    }
  }

  function post(path, body) {
    return send(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
  }

  /* Кнопка гаснет, пока идёт запрос; удалось — страница собирается заново. */
  async function act(button, path, body) {
    button.disabled = true;
    say("");
    var result = await post(path, body);
    if (result.data) { window.location.reload(); return; }
    button.disabled = false;
    say(result.error);
  }

  function submitButton(form) { return form.querySelector("button[type=submit]"); }
  function checked(form, name) {
    return Array.prototype.map.call(
      form.querySelectorAll('input[name="' + name + '"]:checked'),
      function (input) { return input.value; });
  }
  function onSubmit(selector, handle) {
    document.querySelectorAll(selector).forEach(function (form) {
      form.addEventListener("submit", function (event) { event.preventDefault(); handle(form); });
    });
  }
  function learnerOf(node) { return node.closest("[data-manage-learner]").dataset.manageLearner; }

  /* ---------- «Новички» ---------- */
  onSubmit("[data-manage-since]", function (form) {
    act(submitButton(form), "/since", { since: form.elements.since.value || null });
  });
  onSubmit("[data-manage-assign]", function (form) {
    var people = checked(form, "user_ids");
    if (!people.length) { say(texts.nobody); return; }
    act(submitButton(form), "/assign", { user_ids: people, assigned: true, tracks: null });
  });
  onSubmit("[data-manage-tracks]", function (form) {
    act(submitButton(form), "/assign",
      { user_ids: [learnerOf(form)], assigned: true, tracks: checked(form, "track") });
  });
  document.querySelectorAll("[data-manage-unassign]").forEach(function (button) {
    button.addEventListener("click", function () {
      act(button, "/assign", { user_ids: [learnerOf(button)], assigned: false, tracks: null });
    });
  });

  /* ---------- «Первая неделя» ---------- */
  document.querySelectorAll("[data-manage-confirm]").forEach(function (button) {
    button.addEventListener("click", function () {
      var task = button.closest("[data-task]").dataset.task;
      act(button, "/tasks/" + learnerOf(button) + "/" + task,
        { confirmed: button.dataset.manageConfirm === "true" });
    });
  });

  /* ---------- «Курс» ---------- */
  function fill(template, values) {
    return template.replace(/\{(\w+)\}/g, function (all, name) { return values[name]; });
  }

  function show(result, lines, tone) {
    result.replaceChildren();
    result.dataset.tone = tone;
    lines.forEach(function (line) {
      var paragraph = document.createElement("p");
      paragraph.textContent = line;
      result.appendChild(paragraph);
    });
    result.hidden = false;
  }

  function uploaded(result, data) {
    var lines = [fill(texts.uploaded, {
      edition: data.edition, steps: data.step_count,
      questions: data.question_count, tasks: data.task_count
    })];
    if (data.lost_positions.length) lines.push(fill(texts.lost, { names: data.lost_positions.join(", ") }));
    if (data.kept_positions.length) lines.push(fill(texts.kept, { names: data.kept_positions.join(", ") }));
    if (data.unused_files.length) lines.push(fill(texts.unused, { names: data.unused_files.join(", ") }));
    show(result, lines, data.lost_positions.length ? "warn" : "ok");
    var button = document.createElement("button");
    button.type = "button";
    button.className = "btn btn-secondary";
    button.textContent = texts.show;
    button.addEventListener("click", function () { window.location.reload(); });
    result.appendChild(button);
  }

  onSubmit("[data-manage-course]", async function (form) {
    var result = document.querySelector("[data-manage-result]");
    var file = form.elements.archive.files[0];
    if (!file) { show(result, [texts.no_file], "warn"); return; }
    var body = new FormData();
    body.append("archive", file, file.name);
    submitButton(form).disabled = true;
    show(result, [texts.loading], "wait");
    var answer = await send("/course", { method: "POST", body: body });
    submitButton(form).disabled = false;
    if (answer.data) { form.reset(); uploaded(result, answer.data); return; }
    show(result, [answer.silent ? texts.no_answer : answer.error], "warn");
  });

  /* ---------- «Люди» ---------- */
  document.querySelectorAll("form[data-manage-person]").forEach(function (form) {
    var note = form.querySelector("[data-manage-new-name]");
    form.addEventListener("input", function () {
      if (!note) return;
      var renamed = form.elements.full_name.value.trim() !== form.dataset.name;
      note.hidden = !renamed || form.elements.photo.files.length > 0;
    });
  });
  onSubmit("[data-manage-person]", async function (form) {
    var name = form.elements.full_name.value.trim();
    if (!name) { say(texts.name); return; }
    var body = new FormData();
    body.append("full_name", name);
    if (form.elements.drop_photo && form.elements.drop_photo.checked) body.append("drop_photo", "1");
    var file = form.elements.photo.files[0];
    if (file) body.append("photo", file, "photo");
    submitButton(form).disabled = true;
    say("");
    var answer = await send("/people/" + form.dataset.managePerson, { method: "POST", body: body });
    if (answer.data) { window.location.reload(); return; }
    submitButton(form).disabled = false;
    say(answer.status === 422 && answer.error === texts.failed ? texts.name : answer.error);
  });
  document.querySelectorAll("[data-manage-clear]").forEach(function (button) {
    button.addEventListener("click", function () {
      if (!window.confirm(texts.clear_confirm)) return;
      act(button, "/people/" + button.closest("form").dataset.managePerson + "/clear", {});
    });
  });
})();
