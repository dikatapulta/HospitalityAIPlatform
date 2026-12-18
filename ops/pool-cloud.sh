# shellcheck shell=bash
# Облачные окна пула без Терминала и без окна Mac (#1535, #1538; слово основателя 18.12).
# Подключается из ops/pool.sh после ops/pool-spawn-work.sh: записи сторожа, WORK, held и
# spawn_journal — там. Шаги окон и диспетчера — docs/QUEUE.md, «Пул окон», блок «Облачное окно».
# Тесты — tests/test_pool_cloud.py.
#
# Запуск — меткой на issue. Плановая задача Claude Code стартует облачную сессию по событию
# GitHub «на issue поставили метку» (проба 18.12, #1538: сессия создана через секунду, номер
# issue приходит ей блоком github-trigger-context). Меток две:
#   «облако»            — заявка: пункт занят облачным окном (её читает ops/queue.sh), висит до PR;
#   «облако-пуск-<вид>» — запуск: high, xhigh (Opus) или fable; ставится после заявки и сразу
#                         снимается. Фильтр задачи смотрит все метки issue, а не добавленную:
#                         оставленная метка запуска стартовала бы второе окно на любой новой метке.
# Запускает сторож: свободный пункт раздела 1 с пометкой «[облако]» (ставит диспетчер), пока
# работающих облачных окон меньше предела (`ops/pool.sh cloud N`) и PR, ждущих ревью и слияния,
# меньше CLOUD_BACKLOG_MAX. Окно с человеком запускает пункт само: `ops/pool.sh cloud-launch`.
#
# PR — без окна. Ветку `pool/cloud-<N>-*`, чей последний коммит несёт строку «Отчёт облачного
# окна» (ops/cloud-window-prompt.md, пункт 7), сторож превращает в PR основным аккаунтом:
# заголовок и тело — из этого коммита. До открытия: в коммитах ветки нет трейлера
# Claude-Session, коммиты и текст проходят ops/public_guard.py scan с закрытым списком; отказ —
# PR нет, запись «Сторож» в журнале. После: записи pr0000 переименованы номером PR коммитом
# в ветку, «Слово основателя …» — комментарием в issue, «Найдена уязвимость» — вопросом
# основателю, метка-заявка снята — дальше пункт занят самим PR. Ветка, остановленная
# «Передачей» (пункт 8 задания: работа не доделана), открывается обычным PR, но `Closes`
# в его теле становится `Refs`, а текст «Передачи» идёт комментарием в issue: иначе слияние
# сделанной части закрыло бы issue, и остаток пропал бы из очереди. Код ветки не исполняется.

CLOUD_DIR="$POOL_DIR/cloud" # не в workers/: каждая папка там — запись безголового окна
CLOUD_LABEL="${POOL_CLOUD_LABEL:-облако}"
CLOUD_LAUNCH="${POOL_CLOUD_LAUNCH_LABEL:-облако-пуск}"
CLOUD_CAP="${POOL_CLOUD_CAP:-6}" # слово основателя 18.12: разом не больше шести
CLOUD_BACKLOG_MAX="${POOL_CLOUD_BACKLOG_MAX:-8}"
CLOUD_EVERY_SEC="${POOL_CLOUD_EVERY_SEC:-300}"
CLOUD_SILENT_SEC="${POOL_CLOUD_SILENT_SEC:-28800}"
CLOUD_UNLAUNCH_DELAY_SEC="${POOL_CLOUD_UNLAUNCH_DELAY_SEC:-3}"
CLOUD_READY="Отчёт облачного окна"

cloud_cap() {
    local c
    c="$(cat "$WORKERS/.cloud-cap" 2>/dev/null || echo "$CLOUD_CAP")"
    case "$c" in '' | *[!0-9]*) c="$CLOUD_CAP" ;; esac
    echo "$c"
}

cmd_cloud() { # «облако N» основателя: разом не больше N облачных окон; 0 — не запускать
    local n="${1:-}"
    mkdir -p "$WORKERS"
    if [ -n "$n" ]; then
        case "$n" in *[!0-9]*) die "использование: ops/pool.sh cloud [N — сколько облачных окон разом, 0 — не запускать]" ;; esac
        printf '%s\n' "$n" >"$WORKERS/.cloud-cap"
    fi
    echo "pool: облачных окон разом — не больше $(cloud_cap) (0 — не запускать)"
}

# --- запуск меткой --------------------------------------------------------------

cloud_claims() { # номера issue с меткой-заявкой, через пробел; 1 — GitHub не ответил
    local out
    out="$(gh issue list --state open --label "$CLOUD_LABEL" --limit 100 --json number --jq '.[].number' 2>/dev/null)" || return 1
    tr '\n' ' ' <<<"$out"
}

# Сколько облачных окон работает: заявки моложе CLOUD_SILENT_SEC от первого раза, когда
# сторож увидел метку (запись cloud/issue-<N>). Молчащее окно место не держит, а пункт
# остаётся занят, пока диспетчер не снимет метку (make queue — «облако молчит»).
cloud_working() { # заявки через пробел → число
    local n count=0 rec f
    mkdir -p "$CLOUD_DIR"
    for n in $1; do
        rec="$CLOUD_DIR/issue-$n"
        if [ ! -f "$rec" ]; then now >"$rec"; fi
        if [ $(($(now) - $(cat "$rec" 2>/dev/null || echo 0))) -lt "$CLOUD_SILENT_SEC" ]; then count=$((count + 1)); fi
    done
    for f in "$CLOUD_DIR"/issue-*; do # заявка снята — запись не нужна
        if [ -f "$f" ]; then case " $1 " in *" ${f##*issue-} "*) ;; *) rm -f "$f" ;; esac; fi
    done
    echo "$count"
}

cloud_labels_ready() { # метки в репозитории — один раз на папку пула; «уже есть» не ошибка
    local kind
    mkdir -p "$CLOUD_DIR"
    if [ -f "$CLOUD_DIR/.labels" ]; then return 0; fi
    gh label create "$CLOUD_LABEL" --color 1D76DB \
        --description "Заявка: пункт делает облачное окно пула (docs/QUEUE.md, «Облачное окно»)" >/dev/null 2>&1 || true
    for kind in high xhigh fable; do
        gh label create "${CLOUD_LAUNCH}-${kind}" --color BFD4F2 \
            --description "Запуск облачного окна: ставит и сразу снимает ops/pool.sh" >/dev/null 2>&1 || true
    done
    : >"$CLOUD_DIR/.labels"
}

cloud_unlaunch() { # issue вид — снять метку запуска; не вышло — повторит следующий ход сторожа
    if gh issue edit "$1" --remove-label "${CLOUD_LAUNCH}-$2" >/dev/null 2>&1; then
        rm -f "$CLOUD_DIR/unlaunch-$1-$2"
    else
        : >"$CLOUD_DIR/unlaunch-$1-$2"
    fi
}

cloud_unlaunch_pending() {
    local f rest
    for f in "$CLOUD_DIR"/unlaunch-*; do
        if [ -f "$f" ]; then
            rest="${f##*unlaunch-}"
            cloud_unlaunch "${rest%%-*}" "${rest#*-}"
        fi
    done
}

# Заявка, запуск, метка запуска снята — строго в этом порядке (шапка файла). 0 — окно запущено.
cloud_launch() { # issue вид
    local labels
    cloud_labels_ready
    gh issue edit "$1" --add-label "$CLOUD_LABEL" >/dev/null 2>&1 || return 1
    if ! gh issue edit "$1" --add-label "${CLOUD_LAUNCH}-$2" >/dev/null 2>&1; then
        # Ошибка ответа не значит, что метка не встала (обрыв связи после записи). Метки на issue
        # нет — запуска не было: заявку снять, повторит следующий ход. Метка есть или узнать
        # не вышло — окно могло стартовать: заявка остаётся, метка запуска снимается ниже.
        if labels="$(gh issue view "$1" --json labels --jq '.labels[].name' 2>/dev/null)" &&
            ! grep -qx "${CLOUD_LAUNCH}-$2" <<<"$labels"; then
            gh issue edit "$1" --remove-label "$CLOUD_LABEL" >/dev/null 2>&1 || true
            return 1
        fi
    fi
    sleep "$CLOUD_UNLAUNCH_DELAY_SEC" # событие метки уже ушло; пауза — запас на его доставку
    cloud_unlaunch "$1" "$2"
    now >"$CLOUD_DIR/issue-$1"
}

cloud_queue_text() { # очередь без похода в GitHub: есть ли в ней вообще пункты «[облако]»
    if [ -n "$QUEUE_SRC" ]; then cat "$QUEUE_SRC" 2>/dev/null; return 0; fi
    git -C "$ROOT" show origin/main:docs/QUEUE.md 2>/dev/null
}

# Ход сторожа: запустить облачные окна под свободные пункты «[облако]». В GitHub ходит не чаще
# раза в CLOUD_EVERY_SEC и только когда пометка в очереди есть.
cloud_launch_tick() {
    local cap text claims working backlog what n rest kind
    cap="$(cloud_cap)"
    if [ "$cap" -le 0 ]; then return 0; fi
    if [ -d "$CLOUD_DIR" ]; then cloud_unlaunch_pending; fi
    stamp_due cloud "$CLOUD_EVERY_SEC" || return 0
    now >"$WORKERS/.cloud-last"
    if [ -z "$QUEUE_SRC" ]; then git -C "$ROOT" fetch -q origin main >/dev/null 2>&1 || true; fi
    text="$(cloud_queue_text)" || return 0
    grep -qE '^- \*\*#[0-9]+( \+ #[0-9]+)*\*\*( \[[^]]*\])* \[облако\]' <<<"$text" || return 0
    free_work || return 0
    claims="$(cloud_claims)" || return 0
    working="$(cloud_working "$claims")"
    backlog="$(awk '$1 == "pr" && $3 ~ /^(REVIEW_REQUIRED|REWORK_PUSHED|DOCS_CONFLICT|CHANGES_REQUESTED|APPROVED|APPROVE_COMMENTED)$/ { n++ } END { print n + 0 }' <<<"$WORK")"
    if [ "$backlog" -ge "$CLOUD_BACKLOG_MAX" ]; then return 0; fi # воронка полна — новое только растит очередь
    while read -r what n rest; do
        if [ "$what" != item ]; then continue; fi
        case "$rest" in *" cloud-"*) kind="${rest##* cloud-}" ;; *) continue ;; esac
        if [ "$working" -ge "$cap" ]; then break; fi
        # Лимит модели держит и её облачные окна; Fable — не чаще раза в час, как окно Mac.
        if ! model_free "${rest%% *}"; then continue; fi
        if cloud_launch "$n" "$kind"; then
            working=$((working + 1))
            if [ "$kind" = fable ]; then now >"$WORKERS/.fable-last"; fi
            say "облачное окно: #${n} (${kind}) — запущено меткой, всего в работе ${working} из ${cap}"
        else
            say "облачное окно: #${n} — метка не встала (GitHub не ответил?), повторю"
        fi
    done <<<"$WORK"
}

cmd_cloud_launch() { # окно с человеком, по слову основателя: пункт — в облако, без Терминала
    local n="${1:-}" kind="${2:-high}" claims
    case "$n" in '' | *[!0-9]*) die "использование: ops/pool.sh cloud-launch <issue> [high|xhigh|fable]" ;; esac
    case "$kind" in high | xhigh | fable) ;; *) die "вид облачного окна — high, xhigh или fable, а не «${kind}»" ;; esac
    mkdir -p "$WORKERS"
    claims="$(cloud_claims)" || die "GitHub не ответил — облачное окно не запущено"
    case " $claims " in *" $n "*)
        echo "pool: #${n} уже делает облачное окно (метка «${CLOUD_LABEL}»)" >&2
        exit 1
        ;;
    esac
    if [ "$(cloud_working "$claims")" -ge "$(cloud_cap)" ]; then
        echo "pool: облачных окон уже $(cloud_cap) — предел; меняет его слово основателя (ops/pool.sh cloud N)" >&2
        exit 1
    fi
    [ "$(gh issue view "$n" --json state --jq .state 2>/dev/null)" = OPEN ] || die "issue #${n} не открыт или GitHub не ответил"
    cloud_launch "$n" "$kind" || die "метка на #${n} не встала — облачное окно не запущено"
    echo "pool: #${n} — облачное окно (${kind}) запущено меткой; PR из его ветки откроет сторож"
}

# --- PR из готовой ветки ---------------------------------------------------------

cloud_guard() { # аргументы scan → 0 только при «чисто»: ошибка самого щита — тоже отказ
    local out
    out="$(cd "$ROOT" && python3 "${SELF%/*}/public_guard.py" scan "$@" 2>&1)" || true
    grep -q '^щит публичности: чисто$' <<<"$out"
}

cloud_refuse() { # ветка причина — PR не открыт: одна запись «Сторож» на голову ветки
    say "облачная ветка ${1}: PR не открыт — ${2}"
    spawn_journal "облачная ветка ${1} — PR не открыт" "сторож не стал открывать PR: ${2}" \
        "окну с человеком: посмотреть ветку и поправить её или открыть PR руками (docs/QUEUE.md, «Облачное окно»)"
}

cloud_unclaim() { # заявка переходит к PR: метка снята, запись окна убрана
    gh issue edit "$1" --remove-label "$CLOUD_LABEL" >/dev/null 2>&1 || true
    rm -f "$CLOUD_DIR/issue-$1"
}

# Записи docs/founder-review и docs/later с «pr0000» в имени — номером PR, вместе со ссылками
# на них, одним коммитом в ветку. Только записи, которые добавила сама ветка: «pr0000», уже
# лежащий в main, — запись чужого PR (18.12 три ветки одной волны переименовали одни и те же
# четыре старые записи тремя номерами). Своя временная копия: рабочие папки окон не трогаются.
cloud_rename() { # ветка голова issue PR → 0 — нечего или сделано
    local branch="$1" sha="$2" issue="$3" pr="$4" files tmp rc=0
    files="$(git -C "$ROOT" diff --name-only --diff-filter=A "origin/main...${sha}" -- docs/founder-review docs/later 2>/dev/null |
        grep -E '/[0-9]{4}-[0-9]{2}-[0-9]{2}-pr0000-[^/ ]+\.md$' || true)"
    if [ -z "$files" ]; then return 0; fi
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/pool-cloud.XXXXXX")"
    if ! git -C "$ROOT" worktree add -q --detach "$tmp/w" "$sha" >/dev/null 2>&1; then
        rm -rf "$tmp"
        return 1
    fi
    (
        cd "$tmp/w" || exit 1
        for old in $files; do
            new="${old/-pr0000-/-pr${pr}-}"
            git mv "$old" "$new" || exit 1
            for f in $(git grep -l -F -- "${old##*/}" || true); do
                OLD="${old##*/}" NEW="${new##*/}" perl -pi -e 's/\Q$ENV{OLD}\E/$ENV{NEW}/g' "$f" || exit 1
            done
        done
        git add -A || exit 1
        git commit -q -m "Облачное окно: записи pr0000 переименованы номером PR #${pr} (#${issue})" || exit 1
        git push -q origin "HEAD:refs/heads/${branch}"
    ) >/dev/null 2>&1 || rc=1
    git -C "$ROOT" worktree remove --force "$tmp/w" >/dev/null 2>&1 || true
    rm -rf "$tmp"
    return "$rc"
}

cloud_comment() { # issue текст — комментарий основным аккаунтом; не ушёл — строка в логе сторожа
    local note
    note="$(mktemp "${TMPDIR:-/tmp}/pool-cloud-word.XXXXXX")"
    printf '%s\n' "$2" >"$note"
    gh issue comment "$1" --body-file "$note" >/dev/null 2>&1 || say "облачное окно #${1}: комментарий в issue не ушёл"
    rm -f "$note"
}

cloud_after_open() { # ветка голова issue PR передача(0|1) — то, что раньше делало окно Mac
    local branch="$1" sha="$2" issue="$3" pr="$4" handoff="$5" body word state="открыт, ждёт ревью" from_founder="ничего"
    if [ "$pr" = 0 ] || ! cloud_rename "$branch" "$sha" "$issue" "$pr"; then
        say "облачная ветка ${branch}: записи pr0000 не переименованы — переименует ревьюер"
    fi
    body="$(git -C "$ROOT" log -1 --format=%b "$sha" 2>/dev/null || true)"
    word="$(awk '/^Слово основателя/ { on = 1 } on && /^$/ { on = 0; print "" } on { print }' <<<"$body")"
    if [ -n "$word" ]; then
        cloud_comment "$issue" "**Слово основателя — из тела коммита облачного окна** (ветка \`${branch}\`, PR #${pr}; перенёс сторож пула, человеком не сверено):

${word}"
    fi
    if [ "$handoff" = 1 ]; then
        state="открыт, работа не доделана («Передача» — в issue)"
        cloud_comment "$issue" "Передача — облачное окно остановилось, не доделав (ветка \`${branch}\`, PR #${pr}: сделанное в нём, issue им не закрывается; перенёс сторож пула из тела коммита).

$(awk -v stop="$CLOUD_READY" 'index($0, stop) == 1 { exit } { print }' <<<"$body")"
    fi
    if grep -q '^Найдена уязвимость' <<<"$body"; then
        from_founder="открыть на claude.ai/code облачную сессию задачи #${issue}: подробности уязвимости — в её последнем сообщении, записать их в приватный репозиторий (правило 9, «Уязвимость») может только окно с тобой"
        mkdir -p "$POOL_DIR/ask"
        printf '%s\n' "Сторож пула · облачное окно #${issue}, PR #${pr} · $(date '+%d.%m %H:%M')" "" \
            "Облачное окно нашло уязвимость. Подробностей в ветке и PR нет — они только в облачной сессии, её видит основатель." \
            "Что нужно: ${from_founder}." "" "блокирует: нет" "" >"$POOL_DIR/ask/cloud-${issue}-vuln.md"
    fi
    cloud_unclaim "$issue"
    spawn_journal "облачное окно #${issue} — PR #${pr} ${state}" \
        "сторож сам открыл PR из готовой облачной ветки ${branch}: без окна Mac и без Терминала" "$from_founder"
}

# 0 — голова разобрана (PR открыт, уже был или отказ щита); 1 — сбой сети: повторить.
cloud_open_pr() { # ветка голова issue
    local branch="$1" sha="$2" issue="$3" found log title file out pr handoff=0
    found="$(gh pr list --head "$branch" --state all --limit 1 --json number --jq '.[0].number // empty' 2>/dev/null)" || return 1
    if [ -n "$found" ]; then cloud_unclaim "$issue"; return 0; fi
    log="$(git -C "$ROOT" log --format=%B "origin/main..${sha}" 2>/dev/null)" || return 1
    if grep -q '^Claude-Session:' <<<"$log"; then
        cloud_refuse "$branch" "в коммитах ветки есть трейлер Claude-Session — ссылка на сессию в публичной истории"
        return 0
    fi
    if ! cloud_guard --range "origin/main..${sha}"; then
        cloud_refuse "$branch" "щит публичности не пропустил коммиты ветки (ops/public_guard.py scan --range origin/main..${sha:0:8})"
        return 0
    fi
    title="$(git -C "$ROOT" log -1 --format=%s "$sha" 2>/dev/null)" || return 1
    case "$title" in *"(#${issue})"*) ;; *) title="${title} (#${issue})" ;; esac
    file="$(mktemp "${TMPDIR:-/tmp}/pool-cloud-body.XXXXXX")"
    {
        git -C "$ROOT" log -1 --format=%b "$sha" | grep -v '^Co-Authored-By:' || true
        printf '\n%s\n' "Облачное окно: PR открыл сторож пула из ветки \`${branch}\` (ops/pool-cloud.sh)."
    } >"$file"
    case "$(awk 'NF { print $1; exit }' "$file")" in
    Передача*) # работа не доделана: слияние сделанной части issue не закрывает
        handoff=1
        perl -pi -e 's/^(?:Closes|Fixes|Resolves)( #\d+)/Refs$1/i' "$file"
        ;;
    esac
    if ! cloud_guard "$file" || ! cloud_guard - <<<"$title"; then
        rm -f "$file"
        cloud_refuse "$branch" "щит публичности не пропустил заголовок или тело будущего PR"
        return 0
    fi
    if ! out="$(gh pr create --head "$branch" --base main --title "$title" --body-file "$file" 2>&1)"; then
        rm -f "$file"
        say "облачная ветка ${branch}: PR не открылся — ${out##*$'\n'}; повторю"
        return 1
    fi
    rm -f "$file"
    pr="${out##*/}"
    case "$pr" in '' | *[!0-9]*) pr="$(gh pr list --head "$branch" --state open --limit 1 --json number --jq '.[0].number // empty' 2>/dev/null || true)" ;; esac
    say "облачная ветка ${branch}: открыт PR #${pr:-?}"
    cloud_after_open "$branch" "$sha" "$issue" "${pr:-0}" "$handoff"
}

# Ход сторожа: готовые облачные ветки → PR. Работает и на паузе: модели не тратит.
cloud_open_ready() {
    local lines sha ref branch issue rec body
    if [ -z "$ROOT" ]; then return 0; fi
    lines="$(git -C "$ROOT" -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=20 ls-remote --heads origin 'refs/heads/pool/cloud-*' 2>/dev/null)" || return 0
    if [ -z "$lines" ]; then return 0; fi
    mkdir -p "$CLOUD_DIR"
    while read -r sha ref; do
        branch="${ref#refs/heads/}"
        issue="${branch#pool/cloud-}"
        issue="${issue%%-*}"
        case "$issue" in '' | *[!0-9]*) continue ;; esac
        rec="$CLOUD_DIR/branch-$(printf '%s' "$branch" | tr -c 'A-Za-z0-9._-' '_')"
        if [ "$(cat "$rec" 2>/dev/null)" = "$sha" ]; then continue; fi # эту голову уже разбирали
        git -C "$ROOT" fetch -q origin main "+refs/heads/${branch}:refs/remotes/origin/${branch}" >/dev/null 2>&1 || continue
        body="$(git -C "$ROOT" log -1 --format=%b "$sha" 2>/dev/null)" || continue
        if grep -q "^${CLOUD_READY}" <<<"$body"; then
            cloud_open_pr "$branch" "$sha" "$issue" || continue
        fi
        printf '%s\n' "$sha" >"$rec" # не готова — ждать новой головы
    done <<<"$lines"
}

cmd_cloud_open() { # сторожа нет: тот же проход по облачным веткам делает окно с человеком
    need_owner
    ROOT="${POOL_SPAWN_ROOT:-$(main_root)}" || die "не нашёл корень репозитория"
    mkdir -p "$WORKERS"
    cloud_open_ready
    echo "pool: облачные ветки разобраны — открытые PR и отказы строками выше и в журнале основателя"
}

cloud_status() { # строка make pool — по записям сторожа, без похода в GitHub
    local f list=""
    for f in "$CLOUD_DIR"/issue-*; do
        if [ -f "$f" ]; then list="${list} #${f##*issue-}"; fi
    done
    echo "    облачные окна: разом не больше $(cloud_cap); в работе по записям сторожа:${list:- нет}"
}

cloud_cmd() { # команды облачных окон — из разбора команд ops/pool.sh
    local c="$1"
    shift
    case "$c" in
    cloud) cmd_cloud "$@" ;;
    cloud-launch) cmd_cloud_launch "$@" ;;
    cloud-open) cmd_cloud_open ;;
    esac
}
