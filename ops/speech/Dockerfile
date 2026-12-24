# Образ сервиса речи «Наставника» (ADR-035 п. 2): распознавание (faster-whisper), озвучка
# (Piper — код под GPL, отдельным процессом на каждый вызов) и разбор звука телефонов (PyAV —
# библиотеки ffmpeg внутри пакета). Моделей в образе нет: это файлы сервера отеля, каталог
# /models монтирует compose (ops/speech/README.md).
#
# Сборка — из корня репозитория:
#   docker build -f ops/speech/Dockerfile -t hospitality-speech:local .
#
# Базовый образ — тот же тег и дайджест, что у ops/Dockerfile (#186): Dependabot следит за
# тем файлом, этот поднимается вслед за ним.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ORT_DISABLE_TELEMETRY=1 \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1
# Выше — без звонков наружу: onnxruntime (его зовут Piper и фильтр тишины Whisper) с 1.32
# шлёт телеметрию Microsoft, пока ORT_DISABLE_TELEMETRY не задан; faster-whisper не ходит
# в Hugging Face за моделью. Выхода в сеть у контейнера и так нет (сеть `speech` в compose).
# Ровно версии и хэши из requirements.txt, без догрузки зависимостей (ADR-026).
COPY ops/speech/requirements.txt ./ops/speech/requirements.txt
RUN pip install --no-deps --require-hashes -r ops/speech/requirements.txt && pip check
COPY ops/speech/*.py ./ops/speech/
# Не root: процессу нечего писать, а модели он только читает.
RUN useradd --system --uid 10001 --no-create-home speech
USER speech
EXPOSE 8000
CMD ["python", "-m", "ops.speech"]
