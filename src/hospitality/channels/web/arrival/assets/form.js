"use strict";
// Анкета до заезда (spec 0104 §3): собрать ответы, отправить JSON-телом, показать «Спасибо».
// Ответы гостя никуда, кроме тела запроса, не кладутся: ни в адрес, ни в хранилище браузера.
const byId = (id) => document.getElementById(id);
const texts = JSON.parse(byId("form-texts").textContent);
const send = byId("send");
const error = byId("form-error");
const fields = [...document.querySelectorAll("#document input, #document select")];

const country = byId("citizenship");
if (country) {
  let names = null;
  try {
    names = new Intl.DisplayNames([navigator.language, "ru", "en"], {type: "region"});
  } catch (e) { /* старый браузер — останутся коды */ }
  const options = country.dataset.codes.split(" ").map((code) => {
    let name = code;
    try { name = (names && names.of(code)) || code; } catch (e) { /* код без названия */ }
    return [name, code];
  });
  options.sort((a, b) => a[0].localeCompare(b[0]));
  for (const [name, code] of options) country.add(new Option(name, code));
}

const birthDate = byId("birth_date");
if (birthDate) birthDate.max = new Date().toISOString().slice(0, 10);

const checked = (name) =>
  [...document.querySelectorAll(`[name="${name}"]:checked`)].map((input) => input.value);

function show(message) {
  error.textContent = message;
  error.hidden = !message;
}

// Блок документа — целиком или никак: первая ошибка — под фокус.
function documentProblem() {
  for (const field of fields) {
    field.removeAttribute("aria-invalid");
    // «’» вместо «'» ставит клавиатура iPhone (O’Brien).
    field.value = field.value.trim().replace(/’/g, "'");
  }
  if (!fields.some((field) => field.value)) return "";
  const empty = fields.filter((field) => !field.value);
  const wrong = empty.length ? empty : fields.filter((field) => !field.checkValidity());
  if (!wrong.length) return "";
  for (const field of wrong) field.setAttribute("aria-invalid", "true");
  wrong[0].focus();
  return empty.length ? texts.incomplete : texts.invalid;
}

function answers() {
  const body = {arrival_time: checked("arrival_time")[0], requests: checked("requests")};
  if (fields.some((field) => field.value)) {
    body.document = Object.fromEntries(fields.map((field) => [field.id, field.value]));
  }
  return body;
}

send.addEventListener("click", async () => {
  const problem = documentProblem();
  show(problem);
  if (problem) return;
  send.disabled = true;
  send.setAttribute("aria-busy", "true");
  try {
    const response = await fetch(location.pathname + "__SUBMIT_PATH__", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(answers()),
    });
    if (response.ok) {
      // Телефоном мог пользоваться не один человек: данные документа со страницы уходят.
      for (const field of fields) field.value = "";
      byId("questions").hidden = true;
      byId("sent").hidden = false;
      byId("sent").focus();
      return;
    }
    if (response.status === 404) { show(texts.changed); return; }
    if (response.status === 422) { show(texts.invalid); return; }
    if (response.status >= 500) { show(texts.down); return; }
    const data = await response.json();
    show(data.error.message);
  } catch (e) {
    show(texts.down);
  } finally {
    send.disabled = false;
    send.removeAttribute("aria-busy");
  }
});
