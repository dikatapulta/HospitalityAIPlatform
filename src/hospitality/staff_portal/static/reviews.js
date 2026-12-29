/* «Ответы на отзывы» (spec 0111 §4; #1658; templates/reviews.html, reviews_api.py).
 *
 * Отзыв, площадка, оценка и заметка → POST …/api/reviews/draft → черновик в поле, его правит,
 * копирует и публикует человек. «Другой вариант» — тот же запрос с прежним черновиком ИИ, если
 * отзыв не меняли. Правки в поле никуда не уходят, поэтому перед заменой правленого черновика —
 * вопрос. Длину проверяет скрипт, а не maxlength: тот молча обрезал бы вставленный отзыв.
 * Всё — textContent и value, разметки в JS нет.
 */
(function () {
  "use strict";

  var form = document.querySelector("[data-review-draft]");
  if (!form) return;
  var msg = form.dataset;
  var fields = form.elements;
  var run = form.querySelector("[data-draft-run]");
  var another = form.querySelector("[data-draft-another]");
  var copy = form.querySelector("[data-draft-copy]");
  var status = form.querySelector("[data-draft-status]");
  var result = form.querySelector("[data-draft-result]");
  var draft = form.querySelector("[data-draft-text]");
  var proposed = "";
  var proposedFor = "";

  /* Строка — внизу формы, под черновиком: `alert` — отказ, его ещё и показываем на экране. */
  function show(text, alert) {
    status.textContent = text || "";
    status.hidden = !text;
    status.classList.toggle("hint-alert", Boolean(alert));
    if (text) status.scrollIntoView({ block: "nearest" });
  }

  function refusal(code) {
    if (code === "ERR-AI-002") return msg.msgBudget;
    if (code === "ERR-AUTH-002") return msg.msgSession;
    if (code === "ERR-AUTH-003") return msg.msgConsent;
    return msg.msgFailed;
  }

  /* Шкала площадки: у Booking — из 10, у Google — из 5; лишние оценки не выбрать. */
  function syncRating() {
    var max = Number(fields.platform.selectedOptions[0].dataset.ratingMax);
    Array.from(fields.rating.options).forEach(function (option) {
      var extra = Number(option.value) > max;
      option.hidden = extra;
      option.disabled = extra;
    });
    if (Number(fields.rating.value) > max) fields.rating.value = "";
  }

  async function write(previous) {
    var review = fields.review.value.trim();
    var note = fields.note.value.trim();
    if (!review) { fields.review.focus(); show(msg.msgEmpty, true); return; }
    if (review.length > Number(msg.reviewMax)) { fields.review.focus(); show(msg.msgReviewLong, true); return; }
    if (note.length > Number(msg.noteMax)) { fields.note.focus(); show(msg.msgNoteLong, true); return; }
    if (draft.value.trim() && draft.value !== proposed && !window.confirm(msg.msgEdited)) return;
    run.disabled = another.disabled = true;
    show(msg.msgBusy);
    var text = null;
    var code = null;
    try {
      var response = await fetch(msg.endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          review: review,
          platform: fields.platform.value,
          rating: fields.rating.value ? Number(fields.rating.value) : null,
          note: note || null,
          previous: previous && review === proposedFor ? previous : null
        })
      });
      var data = null;
      try { data = await response.json(); } catch (error) { /* не конверт */ }
      if (response.ok && data) text = data.text;
      code = data && data.error ? data.error.code : null;
    } catch (error) { /* сеть: тот же текст, что у молчащего ИИ */ }
    run.disabled = another.disabled = false;
    if (!text) { show(refusal(code), true); return; }
    draft.value = text;
    /* textarea приводит переводы строк к \n — сравниваем с тем, что лежит в поле. */
    proposed = draft.value;
    proposedFor = review;
    result.hidden = false;
    show("");
    draft.focus({ preventScroll: true });
    result.scrollIntoView({ block: "nearest" });
  }

  fields.platform.addEventListener("change", syncRating);
  syncRating();

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    write(null);
  });
  another.addEventListener("click", function () { write(proposed); });

  copy.addEventListener("click", async function () {
    try {
      await navigator.clipboard.writeText(draft.value);
      show(msg.msgCopied);
    } catch (error) {
      draft.select();
      show(msg.msgNotCopied, true);
    }
  });
})();
