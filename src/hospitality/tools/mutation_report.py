"""Итог ночной мутационной проверки (#1040, spec 0092): числа по областям и выжившие.

Прогон — `mutation_nightly.py`; здесь только данные мутанта и отчёт. `report.md` job
кладёт в сводку прогона GitHub Actions, `results.json` — для итога пробы по многим
ночам (п. 4 #1040). Таймаут — отдельная колонка и в «убит» не входит.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

Verdict = Literal["killed-area", "killed-full", "survived", "timeout", "error", "unchecked"]

COLUMNS: tuple[tuple[Verdict, str], ...] = (
    ("killed-area", "убит тестами области"),
    ("killed-full", "убит полным набором"),
    ("survived", "выжил"),
    ("timeout", "таймаут"),
    ("error", "ошибка прогона"),
    ("unchecked", "не проверен"),
)


@dataclass(frozen=True)
class Mutant:
    area: str
    job_id: str
    module: str
    operator: str
    occurrence: int
    line: int


@dataclass(frozen=True)
class Outcome:
    mutant: Mutant
    verdict: Verdict
    # Строки «-» и «+» испорченного места; пусто — файл не трогали.
    diff: str = ""
    note: str = ""


def counts(outcomes: Sequence[Outcome], area: str | None = None) -> Counter[str]:
    return Counter(o.verdict for o in outcomes if area is None or o.mutant.area == area)


def render(
    meta: Mapping[str, object],
    outcomes: Sequence[Outcome],
    notes: Sequence[str],
    titles: Mapping[str, str],
) -> str:
    """Markdown для сводки прогона: таблица по областям, выжившие, заметки."""
    base, head = str(meta["base"])[:8], str(meta["head"])[:8]
    lines = [
        f"## Мутационная проверка: строки, изменённые с {base} по {head} ({meta['since']})",
        "",
    ]
    if not outcomes:
        lines.append("Строки областей проверки за это время не менялись — проверять нечего.")
        lines.extend(_notes(notes))
        return "\n".join(lines) + "\n"
    header = ["Область", "мутантов", *(title for _, title in COLUMNS)]
    lines += ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for key in [*dict.fromkeys(o.mutant.area for o in outcomes), None]:
        row = counts(outcomes, key)
        name = "**итого**" if key is None else titles.get(key, key)
        cells = [name, str(sum(row.values())), *(str(row[v]) for v, _ in COLUMNS)]
        lines.append("| " + " | ".join(cells) + " |")
    lines += [
        "",
        "«Убит» — тесты покраснели; «выжил» — зелёными остались и тесты области, и полный",
        "набор; таймаут в «убит» не входит.",
    ]
    baselines = meta.get("baseline_seconds")
    if isinstance(baselines, Mapping) and baselines:
        spent = ", ".join(f"{titles.get(k, k)} — {v} с" for k, v in baselines.items())
        lines += [
            "",
            f"Замер наборов на неиспорченном коде: {spent}; прогон — {meta.get('minutes')} мин.",
        ]
    survivors = [o for o in outcomes if o.verdict == "survived"]
    if survivors:
        lines += ["", "### Выжившие — весь набор тестов зелёный на испорченной строке", ""]
        for o in survivors:
            m = o.mutant
            lines += [
                f"- `{m.module}:{m.line}` — {titles.get(m.area, m.area)}, `{m.operator}`",
                "",
                "  ```diff",
                *(f"  {d}" for d in o.diff.splitlines()),
                "  ```",
            ]
    errors = [o for o in outcomes if o.verdict == "error"]
    if errors:
        lines += ["", "### Ошибки прогона", ""]
        lines += [
            f"- `{o.mutant.module}:{o.mutant.line}` `{o.mutant.operator}` — {o.note}"
            for o in errors
        ]
    lines.extend(_notes(notes))
    return "\n".join(lines) + "\n"


def _notes(notes: Sequence[str]) -> list[str]:
    return ["", "### Заметки", "", *(f"- {n}" for n in notes)] if notes else []


def write_report(
    out: Path,
    meta: Mapping[str, object],
    outcomes: Sequence[Outcome],
    notes: Sequence[str],
    titles: Mapping[str, str],
) -> None:
    (out / "report.md").write_text(render(meta, outcomes, notes, titles), encoding="utf-8")
    data = {
        "meta": dict(meta),
        "counts": dict(counts(outcomes)),
        "notes": list(notes),
        "outcomes": [
            {**asdict(o.mutant), "verdict": o.verdict, "diff": o.diff, "note": o.note}
            for o in outcomes
        ],
    }
    (out / "results.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
