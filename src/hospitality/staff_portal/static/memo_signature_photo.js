/* «Моя подпись» → «Загрузить фото подписи» (spec 0077 §4.1; templates/memo_signature.html).
 * Фото открывается и обрабатывается здесь, на устройстве: сервер получает только готовый
 * рисунок подписи. Счёт — memo_signature_ink.js, отправка — memo_signature.js, ему этот файл
 * отдаёт window.NecturnSignaturePhoto:
 *   result() — { image: PNG base64 } или { problem: ключ текста data-msg-photo-* }.
 *
 * Рамку ставит сама программа; человек сдвигает её пальцем или мышью (за угол — меняет
 * размер, за середину — двигает целиком), поворачивает снимок и меняет силу очистки. Рамка
 * рисуется на canvas: CSP кабинета не пускает стили в разметку. Снимок показывается тоже на
 * canvas, поэтому `blob:` странице не нужен.
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-memo-signature]");
  if (!root || !window.NecturnInk) return;
  var msg = root.dataset;
  var file = root.querySelector("[data-photo-file]");
  var pick = root.querySelector("[data-photo-pick]");
  var edit = root.querySelector("[data-photo-edit]");
  var stage = root.querySelector("[data-photo-stage]");
  var clean = root.querySelector("[data-photo-clean]");
  var preview = root.querySelector("[data-photo-result]");
  var status = root.querySelector("[data-sample-status]");
  // Снимок в работе: больше не нужно и рисунку 1000 точек, а память телефона не бесконечна.
  var PHOTO_SIDE = 3000;
  var STAGE_SIDE = 1100;
  var GRIP = 30; // точек экрана вокруг угла рамки — под палец
  var photo = null; // canvas со снимком, уже повёрнутым
  var frame = null; // рамка в точках снимка
  var made = { canvas: null, problem: null };
  var drag = null;
  var waiting = null;

  function say(text) {
    status.textContent = text || "";
    status.hidden = !text;
  }

  function textOf(problem) {
    // "not_image" → data-msg-photo-not-image.
    return msg["msgPhoto" + problem.replace(/(?:^|_)(\w)/g, function (all, letter) {
      return letter.toUpperCase();
    })];
  }

  /* Снимок с поворотом камеры; старый браузер не знает параметра — повернёт человек. */
  async function open(chosen) {
    try {
      return await window.createImageBitmap(chosen, { imageOrientation: "from-image" });
    } catch (error) {
      return window.createImageBitmap(chosen);
    }
  }

  function draw(source, width, height, turned) {
    var canvas = document.createElement("canvas");
    canvas.width = turned ? height : width;
    canvas.height = turned ? width : height;
    var context = canvas.getContext("2d");
    context.imageSmoothingQuality = "high";
    if (turned) {
      context.translate(height, 0);
      context.rotate(Math.PI / 2);
    }
    context.drawImage(source, 0, 0, width, height);
    return canvas;
  }

  async function load(chosen) {
    say("");
    if (chosen.type === "application/pdf" || /\.pdf$/i.test(chosen.name)) {
      say(msg.msgPhotoPdf);
      return;
    }
    pick.disabled = true;
    try {
      var bitmap = await open(chosen);
      var scale = Math.min(1, PHOTO_SIDE / Math.max(bitmap.width, bitmap.height));
      photo = draw(bitmap, Math.max(1, Math.round(bitmap.width * scale)),
        Math.max(1, Math.round(bitmap.height * scale)), false);
      bitmap.close();
    } catch (error) {
      say(msg.msgPhotoNotImage);
      return;
    } finally {
      pick.disabled = false;
    }
    pick.textContent = pick.dataset.again;
    edit.hidden = false;
    findFrame();
  }

  function findFrame() {
    frame = window.NecturnInk.find(photo);
    if (frame) {
      say("");
    } else {
      frame = { x: photo.width * 0.1, y: photo.height * 0.1, width: photo.width * 0.8,
        height: photo.height * 0.8 };
      say(msg.msgPhotoNotFound);
    }
    var scale = Math.min(1, STAGE_SIDE / Math.max(photo.width, photo.height));
    stage.width = Math.round(photo.width * scale);
    stage.height = Math.round(photo.height * scale);
    make();
    show();
  }

  function make() {
    made = window.NecturnInk.extract(photo, frame, Number(clean.value));
    var context = preview.getContext("2d");
    // Без рисунка — пустое место той же формы.
    preview.width = made.canvas ? made.canvas.width : 340;
    preview.height = made.canvas ? made.canvas.height : 120;
    if (made.canvas) context.drawImage(made.canvas, 0, 0);
  }

  /* Пересчёт — десятки миллисекунд: за пальцем рамка идёт сразу, рисунок — чуть позже. */
  function remake() {
    window.clearTimeout(waiting);
    waiting = window.setTimeout(function () {
      waiting = null;
      make();
      say(made.problem ? textOf(made.problem) : "");
    }, 80);
  }

  function show() {
    var context = stage.getContext("2d");
    var scale = stage.width / photo.width;
    var x = frame.x * scale;
    var y = frame.y * scale;
    var width = frame.width * scale;
    var height = frame.height * scale;
    context.drawImage(photo, 0, 0, stage.width, stage.height);
    context.fillStyle = "rgba(0, 0, 0, 0.45)";
    context.beginPath();
    context.rect(0, 0, stage.width, stage.height);
    context.rect(x, y, width, height);
    context.fill("evenodd");
    var dot = stage.width / (stage.clientWidth || stage.width);
    context.strokeStyle = window.getComputedStyle(stage).color;
    context.fillStyle = context.strokeStyle;
    context.lineWidth = 2 * dot;
    context.strokeRect(x, y, width, height);
    [[x, y], [x + width, y], [x, y + height], [x + width, y + height]].forEach(function (corner) {
      context.beginPath();
      context.arc(corner[0], corner[1], 8 * dot, 0, 2 * Math.PI);
      context.fill();
    });
  }

  /* Палец в точках снимка и сколько точек снимка в одной точке экрана. */
  function pointer(event) {
    var box = stage.getBoundingClientRect();
    var ratio = photo.width / box.width;
    return { x: (event.clientX - box.left) * ratio, y: (event.clientY - box.top) * ratio,
      ratio: ratio };
  }

  function clamp(value, least, most) {
    return Math.min(Math.max(value, least), most);
  }

  stage.addEventListener("pointerdown", function (event) {
    if (!photo) return;
    event.preventDefault();
    stage.setPointerCapture(event.pointerId);
    var at = pointer(event);
    var reach = GRIP * at.ratio;
    var right = Math.abs(at.x - frame.x - frame.width);
    var bottom = Math.abs(at.y - frame.y - frame.height);
    var horizontal = Math.min(Math.abs(at.x - frame.x), right);
    var vertical = Math.min(Math.abs(at.y - frame.y), bottom);
    drag = { x: at.x, y: at.y, from: Object.assign({}, frame), least: 2 * reach };
    // Внутри маленькой рамки углам — не больше трети стороны: иначе её не взять за середину.
    var inside = at.x > frame.x && at.x < frame.x + frame.width
      && at.y > frame.y && at.y < frame.y + frame.height;
    var reachX = inside ? Math.min(reach, frame.width / 3) : reach;
    var reachY = inside ? Math.min(reach, frame.height / 3) : reach;
    if (horizontal < reachX && vertical < reachY) {
      drag.corner = { right: right === horizontal, bottom: bottom === vertical };
    }
  });

  stage.addEventListener("pointermove", function (event) {
    if (!drag) return;
    var at = pointer(event);
    var from = drag.from;
    var dx = at.x - drag.x;
    var dy = at.y - drag.y;
    if (!drag.corner) {
      frame.x = clamp(from.x + dx, 0, photo.width - from.width);
      frame.y = clamp(from.y + dy, 0, photo.height - from.height);
    } else {
      var leastX = Math.min(drag.least, from.width);
      var leastY = Math.min(drag.least, from.height);
      var left = from.x;
      var top = from.y;
      var right = from.x + from.width;
      var bottom = from.y + from.height;
      if (drag.corner.right) right = clamp(right + dx, left + leastX, photo.width);
      else left = clamp(left + dx, 0, right - leastX);
      if (drag.corner.bottom) bottom = clamp(bottom + dy, top + leastY, photo.height);
      else top = clamp(top + dy, 0, bottom - leastY);
      frame = { x: left, y: top, width: right - left, height: bottom - top };
    }
    show();
    remake();
  });
  ["pointerup", "pointercancel"].forEach(function (name) {
    stage.addEventListener(name, function () { drag = null; });
  });

  pick.addEventListener("click", function () { file.click(); });
  file.addEventListener("change", function () {
    var chosen = file.files && file.files[0];
    file.value = ""; // тот же файл можно выбрать снова
    if (chosen) load(chosen);
  });
  clean.addEventListener("input", function () { if (photo) remake(); });
  root.querySelector("[data-photo-rotate]").addEventListener("click", function () {
    photo = draw(photo, photo.width, photo.height, true);
    findFrame();
  });

  window.NecturnSignaturePhoto = {
    result: function () {
      if (!photo) return { problem: msg.msgPhotoMissing };
      if (waiting !== null) { // рамку только что отпустили
        window.clearTimeout(waiting);
        waiting = null;
        make();
      }
      if (made.problem) return { problem: textOf(made.problem) };
      return { image: made.canvas.toDataURL("image/png").split(",")[1] };
    },
    problemText: textOf
  };
})();
