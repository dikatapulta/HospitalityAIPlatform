/* Подпись с фото: где она на снимке и какие точки — чернила (spec 0077 §4.1). Только счёт:
 * экран — memo_signature_photo.js. Фото устройство не покидает: сервер получает готовый PNG и
 * всё равно собирает его заново (platform/file_signature.py).
 *
 *   NecturnInk.find(photo)                    — рамка подписи на снимке или null;
 *   NecturnInk.extract(photo, frame, clean)   — { canvas, problem, ink }: чернила на прозрачном
 *     фоне, обрезанные по ним; problem — "blank" | "solid" | null; ink — их края на снимке;
 *     clean 0…100 — сила очистки.
 *
 * Как отделяются чернила. Фон — «закрытие» снимка: наибольшая яркость вокруг точки, затем
 * наименьшая из них. Тонкие тёмные линии при этом исчезают, а тень, край листа и стол остаются,
 * какими были. Насколько точка темнее своего фона — столько в ней чернил, поэтому тень от
 * руки или телефона чернилами не становится.
 */
(function () {
  "use strict";

  // Цвет чернил — как у нарисованной подписи на печатном листе (memo_print.css).
  var INK = [22, 48, 110];
  // Рисунок, который хранит сервер (file_signature.SIGNATURE_BOX).
  var OUT_WIDTH = 1000;
  var OUT_HEIGHT = 400;
  var FIND_SIDE = 1000;
  var CELL = 10; // клетка поиска, точек
  var REACH = 4; // клеток между частями одной подписи
  var USUAL_CLEAN = 40; // ползунок на странице стоит здесь же
  // Те же пределы, что у сервера: пустое и сплошное не отправляем, а объясняем сразу.
  var VISIBLE = 64;
  var MIN_PIXELS = 150;
  var MIN_SIDE = 40;
  var MAX_SHARE = 0.5;
  var MAX_GROW = 4; // точек рисунка с каждой стороны линии

  /* Часть снимка в своём масштабе: пиксели и размеры. */
  function region(photo, frame, scale) {
    var width = Math.max(1, Math.round(frame.width * scale));
    var height = Math.max(1, Math.round(frame.height * scale));
    var canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    var context = canvas.getContext("2d", { willReadFrequently: true });
    context.imageSmoothingQuality = "high";
    // Прозрачный PNG — на белом: иначе пустое место стало бы чёрным.
    context.fillStyle = "white";
    context.fillRect(0, 0, width, height);
    context.drawImage(photo, frame.x, frame.y, frame.width, frame.height, 0, 0, width, height);
    return { data: context.getImageData(0, 0, width, height).data, width: width, height: height };
  }

  /* Яркость точки — по самому тёмному каналу относительно белого листа: синяя, чёрная и
   * красная ручки одинаково заметны, а жёлтый свет лампы бумагу чернилами не делает. */
  function brightness(pixels) {
    var count = pixels.width * pixels.height;
    var white = [0, 1, 2].map(function (channel) {
      var counts = new Uint32Array(256);
      for (var i = channel; i < count * 4; i += 4) counts[pixels.data[i]] += 1;
      var left = count * 0.1;
      var level = 255;
      while (level > 1 && (left -= counts[level]) > 0) level -= 1;
      return 255 / Math.max(40, level);
    });
    var light = new Float32Array(count);
    for (var i = 0, p = 0; i < count; i += 1, p += 4) {
      light[i] = Math.min(255, pixels.data[p] * white[0], pixels.data[p + 1] * white[1],
        pixels.data[p + 2] * white[2]);
    }
    return smooth(light, pixels.width, pixels.height);
  }

  /* Лёгкое сглаживание 1-2-1 по обеим осям: зерно камеры, а не линии. */
  function smooth(source, width, height) {
    [1, width].forEach(function (step) {
      var out = new Float32Array(source.length);
      for (var y = 0; y < height; y += 1) {
        for (var x = 0; x < width; x += 1) {
          var i = y * width + x;
          var before = step === 1 ? x > 0 : y > 0;
          var after = step === 1 ? x < width - 1 : y < height - 1;
          out[i] = (2 * source[i] + source[before ? i - step : i] + source[after ? i + step : i]) / 4;
        }
      }
      source = out;
    });
    return source;
  }

  /* Наибольшее (sign 1) или наименьшее (-1) в окне 2r+1 вдоль строк или столбцов — за один
   * проход при любом r (van Herk): накопленный максимум блоками вперёд и назад. */
  function extreme(source, width, height, radius, vertical, sign) {
    var length = vertical ? height : width;
    var lines = vertical ? width : height;
    var step = vertical ? width : 1;
    var lineStep = vertical ? 1 : width;
    var window_ = 2 * radius + 1;
    var total = length + 2 * radius;
    var ahead = new Float32Array(total);
    var behind = new Float32Array(total);
    var out = new Float32Array(source.length);
    for (var line = 0; line < lines; line += 1) {
      var start = line * lineStep;
      var i;
      var value;
      for (i = 0; i < total; i += 1) {
        value = sign * source[start + Math.min(length - 1, Math.max(0, i - radius)) * step];
        ahead[i] = i % window_ === 0 ? value : Math.max(ahead[i - 1], value);
      }
      for (i = total - 1; i >= 0; i -= 1) {
        value = sign * source[start + Math.min(length - 1, Math.max(0, i - radius)) * step];
        behind[i] = i === total - 1 || (i + 1) % window_ === 0 ? value
          : Math.max(behind[i + 1], value);
      }
      for (i = 0; i < length; i += 1) {
        out[start + i * step] = sign * Math.max(behind[i], ahead[i + 2 * radius]);
      }
    }
    return out;
  }

  /* Сколько чернил в точке, 0…1, и доля самой яркой бумаги под ней. */
  function density(pixels) {
    var width = pixels.width;
    var height = pixels.height;
    var light = brightness(pixels);
    // Толще двух радиусов — не штрих, а предмет: край стола, палец, тень.
    var radius = Math.max(8, Math.round(Math.max(width, height) / 32));
    var paper = light;
    [1, -1].forEach(function (sign) {
      paper = extreme(paper, width, height, radius, false, sign);
      paper = extreme(paper, width, height, radius, true, sign);
    });
    var brightest = 1;
    for (var i = 0; i < paper.length; i += 1) brightest = Math.max(brightest, paper[i]);
    var ink = new Float32Array(light.length);
    for (i = 0; i < ink.length; i += 1) {
      ink[i] = Math.max(0, paper[i] - light[i]) / Math.max(paper[i], brightest * 0.45);
    }
    return { ink: ink, paper: paper, brightest: brightest };
  }

  /* Насколько плотны чернила этой ручки — по самым тёмным точкам; 0 — чернил нет. */
  function penLevel(ink) {
    var counts = new Uint32Array(101);
    var total = 0;
    for (var i = 0; i < ink.length; i += 1) {
      if (ink[i] < 0.14) continue;
      counts[Math.min(100, Math.round(ink[i] * 100))] += 1;
      total += 1;
    }
    if (total < MIN_PIXELS / 3) return 0;
    var left = total * 0.2;
    var level = 100;
    while (level > 0 && (left -= counts[level]) > 0) level -= 1;
    return level / 100;
  }

  /* Связные части маски: отдаёт для каждой номера её точек. */
  function parts(mask, width, height, each) {
    var seen = new Uint8Array(mask.length);
    var stack = [];
    for (var first = 0; first < mask.length; first += 1) {
      if (!mask[first] || seen[first]) continue;
      var part = [];
      seen[first] = 1;
      stack.push(first);
      while (stack.length) {
        var at = stack.pop();
        part.push(at);
        var x = at % width;
        var y = (at - x) / width;
        for (var ny = Math.max(0, y - 1); ny <= Math.min(height - 1, y + 1); ny += 1) {
          for (var nx = Math.max(0, x - 1); nx <= Math.min(width - 1, x + 1); nx += 1) {
            var next = ny * width + nx;
            if (mask[next] && !seen[next]) { seen[next] = 1; stack.push(next); }
          }
        }
      }
      each(part);
    }
  }

  function boxOf(part, width) {
    var box = { left: Infinity, top: Infinity, right: -1, bottom: -1 };
    part.forEach(function (at) {
      var x = at % width;
      var y = (at - x) / width;
      box.left = Math.min(box.left, x);
      box.right = Math.max(box.right, x);
      box.top = Math.min(box.top, y);
      box.bottom = Math.max(box.bottom, y);
    });
    return box;
  }

  /* Где подпись: снимок клетками, соседние клетки с чернилами — одна надпись. Лучшая — где
   * чернил больше всего; у контура листа и краёв кадра их мало на такую площадь. */
  function find(photo) {
    var scale = Math.min(1, FIND_SIDE / Math.max(photo.width, photo.height));
    var whole = { x: 0, y: 0, width: photo.width, height: photo.height };
    var pixels = region(photo, whole, scale);
    var found = density(pixels);
    var level = penLevel(found.ink);
    if (!level) return null;
    var width = Math.ceil(pixels.width / CELL);
    var height = Math.ceil(pixels.height / CELL);
    var inked = new Uint16Array(width * height);
    for (var i = 0; i < found.ink.length; i += 1) {
      // Темнее половины листа — не бумага: стол, рукав, рамка сканера.
      if (found.ink[i] < Math.max(0.12, level * 0.4)) continue;
      if (found.paper[i] < found.brightest * 0.4) continue;
      var x = i % pixels.width;
      inked[Math.floor((i - x) / pixels.width / CELL) * width + Math.floor(x / CELL)] += 1;
    }
    var near = new Uint8Array(inked.length);
    inked.forEach(function (count, at) {
      if (count < 4) return;
      var x = at % width;
      var y = (at - x) / width;
      for (var ny = Math.max(0, y - REACH); ny <= Math.min(height - 1, y + REACH); ny += 1) {
        for (var nx = Math.max(0, x - REACH); nx <= Math.min(width - 1, x + REACH); nx += 1) {
          near[ny * width + nx] = 1;
        }
      }
    });
    var best = null;
    parts(near, width, height, function (part) {
      var own = part.filter(function (at) { return inked[at] >= 4; });
      var box = boxOf(own, width);
      var ink = own.reduce(function (sum, at) { return sum + inked[at]; }, 0);
      var area = (box.right - box.left + 1) * (box.bottom - box.top + 1) * CELL * CELL;
      var edge = box.left === 0 || box.top === 0 || box.right === width - 1
        || box.bottom === height - 1;
      var score = ink * Math.min(1, ink / area / 0.04) * (edge ? 0.2 : 1);
      if (ink >= MIN_PIXELS && (!best || score > best.score)) best = { box: box, score: score };
    });
    if (!best) return null;
    var side = CELL / scale;
    var rough = around(photo, best.box.left * side, best.box.top * side,
      (best.box.right + 1) * side, (best.box.bottom + 1) * side, side);
    // Второй взгляд — уже крупно: палец или пятно рядом рамку больше не раздувают.
    var ink = extract(photo, rough, USUAL_CLEAN).ink;
    return ink ? around(photo, ink.left, ink.top, ink.right, ink.bottom, side) : rough;
  }

  /* Рамка с полем вокруг, в пределах снимка. */
  function around(photo, left, top, right, bottom, margin) {
    var x = Math.max(0, left - margin);
    var y = Math.max(0, top - margin);
    return { x: x, y: y, width: Math.min(photo.width, right + margin) - x,
      height: Math.min(photo.height, bottom + margin) - y };
  }

  function extract(photo, frame, clean) {
    // Мелкую подпись увеличиваем не больше чем вдвое: дальше — размытие, а не чёткость.
    var scale = Math.min(OUT_WIDTH / frame.width, OUT_HEIGHT / frame.height, 2);
    // Запас вокруг рамки: фон у её края считается по бумаге, а не по обрезу.
    var margin = Math.max(frame.width, frame.height) / 16;
    var wide = { x: Math.max(0, frame.x - margin), y: Math.max(0, frame.y - margin) };
    wide.width = Math.min(photo.width, frame.x + frame.width + margin) - wide.x;
    wide.height = Math.min(photo.height, frame.y + frame.height + margin) - wide.y;
    var pixels = region(photo, wide, scale);
    var ink = density(pixels).ink;
    var width = Math.max(1, Math.min(pixels.width, Math.round(frame.width * scale)));
    var height = Math.max(1, Math.min(pixels.height, Math.round(frame.height * scale)));
    var left = Math.min(pixels.width - width, Math.round((frame.x - wide.x) * scale));
    var top = Math.min(pixels.height - height, Math.round((frame.y - wide.y) * scale));
    var inside = new Float32Array(width * height);
    for (var y = 0; y < height; y += 1) {
      inside.set(ink.subarray((y + top) * pixels.width + left, (y + top) * pixels.width + left
        + width), y * width);
    }
    var level = penLevel(inside);
    if (!level) return { canvas: null, problem: "blank" };
    var from = Math.max(0.07, level * (0.12 + clean * 0.005));
    var full = from + level * 0.3;
    var alpha = new Uint8ClampedArray(inside.length);
    for (var i = 0; i < alpha.length; i += 1) {
      alpha[i] = Math.round(((inside[i] - from) / (full - from)) * 255);
    }
    dropSpecks(alpha, width, height, clean);
    var result = trimmed(alpha, width, height);
    if (result.box) {
      result.ink = { left: frame.x + result.box.left / scale, top: frame.y + result.box.top / scale,
        right: frame.x + result.box.right / scale, bottom: frame.y + result.box.bottom / scale };
    }
    return result;
  }

  /* Крошки бумаги и зерно: мелкие или бледные отдельные точки — не штрихи. */
  function dropSpecks(alpha, width, height, clean) {
    var smallest = 6 + clean * 0.15;
    parts(alpha, width, height, function (part) {
      var darkest = part.reduce(function (most, at) { return Math.max(most, alpha[at]); }, 0);
      if (part.length >= smallest && darkest >= 110) return;
      part.forEach(function (at) { alpha[at] = 0; });
    });
  }

  function trimmed(alpha, width, height) {
    var visible = [];
    alpha.forEach(function (level, at) { if (level >= VISIBLE) visible.push(at); });
    if (visible.length < MIN_PIXELS) return { canvas: null, problem: "blank" };
    var box = boxOf(visible, width);
    var w = box.right - box.left + 1;
    var h = box.bottom - box.top + 1;
    if (Math.max(w, h) < MIN_SIDE) return { canvas: null, problem: "blank" };
    var canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    var context = canvas.getContext("2d");
    var image = context.createImageData(w, h);
    for (var y = 0; y < h; y += 1) {
      for (var x = 0; x < w; x += 1) {
        var to = (y * w + x) * 4;
        image.data[to] = INK[0];
        image.data[to + 1] = INK[1];
        image.data[to + 2] = INK[2];
        image.data[to + 3] = alpha[(y + box.top) * width + x + box.left];
      }
    }
    context.putImageData(image, 0, 0);
    if (visible.length > w * h * MAX_SHARE) return { canvas: canvas, box: box, problem: "solid" };
    return { canvas: thickened(canvas, visible, alpha, width), box: box, problem: null };
  }

  /* В строке согласующего подпись — 24 на 8 мм: линия ручки, уменьшенная вместе с листом, вышла
   * бы волоском рядом с нарисованной. Тонкую доводим до четверти миллиметра, толстую не трогаем;
   * форма прежняя. Толщина линии — точки чернил к точкам её края. */
  function thickened(canvas, visible, alpha, width) {
    var edge = visible.filter(function (at) {
      return [at - 1, at + 1, at - width, at + width].some(function (next) {
        return !(alpha[next] >= VISIBLE);
      });
    }).length;
    var line = (2 * visible.length) / Math.max(1, edge);
    var wanted = Math.max(canvas.height / 32, canvas.width / 96);
    var grow = Math.min(MAX_GROW, (wanted - line) / 2);
    if (grow < 0.3) return canvas;
    var pad = Math.ceil(grow);
    var out = document.createElement("canvas");
    out.width = canvas.width + 2 * pad;
    out.height = canvas.height + 2 * pad;
    var context = out.getContext("2d");
    for (var turn = 0; turn < 16; turn += 1) {
      var angle = (turn * Math.PI) / 8;
      context.drawImage(canvas, pad + grow * Math.cos(angle), pad + grow * Math.sin(angle));
    }
    return out;
  }

  window.NecturnInk = { find: find, extract: extract };
})();
