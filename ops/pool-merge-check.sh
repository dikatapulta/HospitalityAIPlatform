# shellcheck shell=bash
# Required check `check` на голове PR для конвейера слияния (ops/pool-merge.sh): чей итог
# считать и что делать с отменённым прогоном (#1230). Подключается из ops/pool.sh.
# Тесты — tests/test_pool_merge_check.py.
#
# Прогонов CI на голове бывает два: на один update-branch GitHub в одну секунду запускает
# два прогона pull_request (12.11–01.12 — 5 голов из 17, после обычного push — 0 из 178),
# и группа concurrency отменяет один из них — не всегда более старый. `check` отменённого
# всё равно отрабатывает (`if: always()` в ci.yml) и пишет failure: это не итог.
# Решает последний прогон, который не отменён. Но merge GitHub разрешает по `check` самого
# нового прогона: отменён он — зелёной голове отказывает, пока его не перезапустить (27.11, #1170).

CHECK_INTERVAL_SEC="${POOL_CHECK_INTERVAL_SEC:-30}"
CHECK_MAX_SEC="${POOL_CHECK_MAX_SEC:-2400}"

# Прогоны workflow CI на commit'е: первая строка — голова PR, дальше по прогону на строку,
# старые сверху: «прогон итог-прогона check». Незаконченное — pending.
# «CI» — поле name в .github/workflows/ci.yml.
# shellcheck disable=SC2016 # $owner и прочие — переменные GraphQL, их подставляет gh
CHECK_QUERY='query($owner:String!,$repo:String!,$pr:Int!,$oid:GitObjectID!){repository(owner:$owner,name:$repo){
  pullRequest(number:$pr){headRefOid}
  object(oid:$oid){... on Commit{checkSuites(last:50){nodes{conclusion
    workflowRun{databaseId workflow{name}}
    checkRuns(first:1,filterBy:{checkName:"check",checkType:LATEST}){nodes{conclusion}}}}}}}}'
CHECK_JQ='def v: . // "PENDING" | ascii_downcase;
    .data.repository | .pullRequest.headRefOid, (
        [.object.checkSuites.nodes[] | select(.workflowRun.workflow.name == "CI")]
        | sort_by(.workflowRun.databaseId)[]
        | "\(.workflowRun.databaseId) \(.conclusion | v) \(.checkRuns.nodes[0].conclusion | v)")'

# «голова статус отменённый»: статус — pending, success или заключение GitHub в нижнем
# регистре (failure, timed_out…) у последнего не отменённого прогона; cancelled — отменены
# все. Отменённый — самый новый прогон, если отменён он (его и перезапускать), иначе «-».
# Отменён после зелёного `check` (дорабатывали необязательные задачи) — итог есть.
pr_check() { # PR голова
    local out id run check status="" cancelled=-
    out="$(gh api graphql -f owner="${REPO%%/*}" -f repo="${REPO#*/}" -F pr="$1" -f oid="$2" \
        -f query="$CHECK_QUERY" --jq "$CHECK_JQ")" || return 1
    while read -r id run check; do
        if [ "$run" = cancelled ] && [ "$check" != success ]; then
            cancelled="$id" status="${status:-cancelled}"
        else
            cancelled=- status="$check"
        fi
    done < <(tail -n +2 <<<"$out")
    echo "${out%%$'\n'*} ${status:-pending} ${cancelled}"
}

# Итог — success сразу, любой другой — когда повторился двумя опросами подряд: у прогона,
# который сейчас отменяют, `check` краснеет на секунды раньше, чем прогон станет отменённым,
# а второй прогон виден не сразу.
wait_check() { # PR голова → success | moved | timeout | cancelled | заключение check
    local waited=0 head st last="" step
    step="$(step_of "$CHECK_INTERVAL_SEC")"
    while :; do
        if read -r head st _ < <(pr_check "$1" "$2" 2>/dev/null); then
            if [ "$head" != "$2" ]; then echo moved; return 0; fi
            if [ "$st" = success ] || { [ "$st" != pending ] && [ "$st" = "$last" ]; }; then
                echo "$st"
                return 0
            fi
            last="$st"
        fi
        if [ "$waited" -ge "$CHECK_MAX_SEC" ]; then echo timeout; return 0; fi
        sleep "$CHECK_INTERVAL_SEC"
        waited=$((waited + step))
    done
}

# Самый новый прогон головы отменён — перезапустить: 0 — перезапущен (пауза — чтобы GitHub
# показал его идущим), 1 — перезапускать нечего или не вышло. Прогон, отменённый человеком,
# тоже перезапускается: PR в очереди останавливают черновик и request changes.
rerun_cancelled() { # PR голова
    local head id err
    read -r head _ id < <(pr_check "$1" "$2" 2>/dev/null) || return 1
    if [ "$head" != "$2" ] || [ "$id" = - ]; then return 1; fi
    if ! err="$(gh run rerun "$id" -R "$REPO" 2>&1)"; then
        log "$1" "прогон CI ${id} отменён, перезапуск не прошёл: ${err}"
        return 1
    fi
    log "$1" "прогон CI ${id} отменён — перезапущен"
    sleep "$WORKER_INTERVAL_SEC"
}
