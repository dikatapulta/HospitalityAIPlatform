"use strict";
// Форма жалобы без кода (spec 0119 §6): язык страницы, снимки, одна отправка с фото.
// Слова и контакт гостя никуда, кроме тела запроса, не кладутся: ни в адрес, ни в хранилище.
const $ = (id) => document.getElementById(id);
const root = document.documentElement;
const LANGS = ["kk", "ru", "en"];
const LANG_KEY = "necturn:chat-lang"; // общий с чатом: язык, выбранный там, остаётся здесь
const DEVICE_KEY = "necturn:complaint-device";
const MAX_PHOTOS = __MAX_PHOTOS__;
// Крупный снимок страница уменьшает (канон photo.js): три кадра камеры иначе — 15 МБ по Wi-Fi.
const PHOTO_BIG = 2 * 1024 * 1024, PHOTO_SIDE = 2400;
const PHOTO_REJECTED = ["ERR-FILES-001", "ERR-FILES-002"];
// Не `text`: этим id в стилях чата названа его строка ввода.
const words = $("words"), where = $("where"), contact = $("contact"), send = $("send");
const langBtn = $("lang"), langMenu = $("lang-menu");
const shots = $("shots"), addPhoto = $("add-photo"), photoFile = $("photo-file");
let photos = [];

// Хранилища может не быть вовсе (частный просмотр) — тогда ключ живёт до закрытия страницы.
function recall(kind, key) { try { return window[kind].getItem(key); } catch (e) { return null; } }
function keep(kind, key, value) { try { window[kind].setItem(key, value); } catch (e) { /* без хранилища */ } }

function setLang(code) {
  root.lang = code;
  langMenu.querySelectorAll("button").forEach((item) => {
    item.setAttribute("aria-pressed", String(item.dataset.lang === code));
    if (item.dataset.lang === code) langBtn.textContent = item.textContent;
  });
  for (const option of where.options) option.textContent = option.dataset[code];
  drawPhotos();
}
langBtn.disabled = false;
langBtn.addEventListener("click", () => {
  langMenu.hidden = !langMenu.hidden;
  langBtn.setAttribute("aria-expanded", String(!langMenu.hidden));
});
langMenu.addEventListener("click", (e) => {
  const code = e.target.dataset.lang;
  if (!code) return;
  keep("sessionStorage", LANG_KEY, code);
  setLang(code);
  langMenu.hidden = true;
  langBtn.setAttribute("aria-expanded", "false");
  langBtn.focus();
});

// Случайный ключ страницы — только для лимита «три жалобы в час»; о госте он ничего не говорит.
let device = recall("localStorage", DEVICE_KEY);
if (!device) { device = crypto.randomUUID(); keep("localStorage", DEVICE_KEY, device); }

function drawPhotos() {
  if (!shots) return;
  shots.replaceChildren(...photos.map((photo) => {
    const shot = document.createElement("div");
    shot.className = "shot";
    const img = document.createElement("img");
    img.src = photo.url; img.alt = "";
    const remove = document.createElement("button");
    remove.type = "button";
    remove.setAttribute("aria-label", $("remove-label").querySelector(`[data-l="${root.lang}"]`).textContent);
    remove.appendChild(document.createElement("span")).textContent = "×";
    remove.addEventListener("click", () => {
      URL.revokeObjectURL(photo.url);
      photos = photos.filter((other) => other !== photo);
      $("bad-photo").hidden = true;
      drawPhotos();
      addPhoto.focus();
    });
    shot.append(img, remove);
    return shot;
  }));
  addPhoto.hidden = photos.length >= MAX_PHOTOS;
}

async function shrinkPhoto(file) {
  try {
    const bitmap = await createImageBitmap(file);
    const scale = Math.min(1, PHOTO_SIDE / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(bitmap.width * scale); canvas.height = Math.round(bitmap.height * scale);
    canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise((done) => canvas.toBlob(done, "image/jpeg", 0.85));
    if (blob && blob.size < file.size) return new File([blob], "photo.jpg", {type: "image/jpeg"});
  } catch (e) { /* браузер не смог — решит сервер */ }
  return file;
}

if (addPhoto) {
  addPhoto.addEventListener("click", () => photoFile.click());
  photoFile.addEventListener("change", async () => {
    const picked = [...photoFile.files].slice(0, MAX_PHOTOS - photos.length);
    photoFile.value = "";
    for (const file of picked) {
      const ready = file.size > PHOTO_BIG ? await shrinkPhoto(file) : file;
      if (photos.length < MAX_PHOTOS) photos.push({file: ready, url: URL.createObjectURL(ready), id: crypto.randomUUID()});
    }
    $("bad-photo").hidden = true;
    drawPhotos();
  });
}

const chosen = recall("sessionStorage", LANG_KEY);
setLang(LANGS.includes(chosen) ? chosen : root.lang);

// Повтор после сбоя идёт с тем же ключом — второй жалобы не будет. Гость что-то поправил —
// ключ новый: первая попытка могла записаться, и правка иначе пропала бы молча.
let attempt = {body: null, key: null};
function attemptKey() {
  const body = JSON.stringify([words.value, where.value, contact.value, photos.map((photo) => photo.id)]);
  if (attempt.body !== body) attempt = {body, key: crypto.randomUUID()};
  return attempt.key;
}

function emptyText(on) {
  $("words-error").hidden = !on;
  if (on) { words.setAttribute("aria-invalid", "true"); words.focus(); } else words.removeAttribute("aria-invalid");
}
words.addEventListener("input", () => { if (words.value.trim()) emptyText(false); });

send.addEventListener("click", async () => {
  $("failed").hidden = true; $("bad-photo").hidden = true;
  if (!words.value.trim()) { emptyText(true); return; }
  send.disabled = true; send.setAttribute("aria-busy", "true");
  const body = new FormData();
  body.append("client_key", attemptKey());
  body.append("language", root.lang);
  body.append("text", words.value);
  body.append("where", where.value);
  body.append("contact", contact.value);
  body.append("website", $("website").value);
  photos.forEach((photo) => body.append("photo", photo.file, photo.file.name || "photo.jpg"));
  let response = null, data = null;
  try {
    const signal = AbortSignal.timeout && AbortSignal.timeout(9e4);
    response = await fetch(location.pathname, {method: "POST", headers: {"__DEVICE_HEADER__": device}, body, signal});
    data = await response.json();
  } catch (e) { /* сети нет, потолок вышел или не-JSON — ниже */ }
  send.disabled = false; send.removeAttribute("aria-busy");
  if (response && response.ok && data) { accepted(data); return; }
  const code = data && data.error && data.error.code;
  $(PHOTO_REJECTED.includes(code) && photos.length ? "bad-photo" : "failed").hidden = false;
});

function accepted(data) {
  document.querySelectorAll("[data-number]").forEach((node) => { node.textContent = data.number; });
  if (data.emergency) { $("emergency-text").textContent = data.emergency; $("emergency").hidden = false; }
  // Телефоном мог пользоваться не один человек: слова, контакт и снимки со страницы уходят.
  words.value = ""; contact.value = "";
  photos.forEach((photo) => URL.revokeObjectURL(photo.url));
  photos = [];
  $("questions").remove();
  $("done").hidden = false;
  $("done").focus();
}
