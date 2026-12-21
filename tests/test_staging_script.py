"""Тесты ограничителя staging — ops/staging.sh (#1656, правило 12 плана исполнения).

Копия отеля с данными живых гостей стоит на том же сервере, что staging, — граница держится
скриптом. Поддельный `ssh` принимает только команду, начинающуюся с `cd /opt/hospitality && `,
и исполняет её в tmp-«сервере» обычным `sh`: так проверяется и текст команды, и то, что
пришедшее от окна доезжает до `docker` данными, а не кодом. `docker` и `flock` — тоже
поддельные: пишут, с чем и где их позвали.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "ops" / "staging.sh"
COMPOSE_FILE = REPO_ROOT / "ops" / "deploy" / "docker-compose.staging.yml"
PREFIX = "cd /opt/hospitality && "
COMPOSE = ["compose", "-p", "hospitality", "-f", "docker-compose.staging.yml", "--env-file", ".env"]

FAKE_SSH = f"""#!{sys.executable}
import json, os, shlex, subprocess, sys
cmd = sys.argv[-1]
with open(os.environ["FAKE_SSH_LOG"], "a") as f:
    f.write(json.dumps(cmd) + "\\n")
if not cmd.startswith({PREFIX!r}):
    sys.exit(99)
local = "cd " + shlex.quote(os.environ["FAKE_SERVER"]) + " && " + cmd[len({PREFIX!r}):]
sys.exit(subprocess.run(["sh", "-c", local]).returncode)
"""

FAKE_DOCKER = f"""#!{sys.executable}
import json, os, sys
with open(os.environ["FAKE_DOCKER_LOG"], "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd()}}) + "\\n")
print("вывод docker")
sys.exit(int(os.environ.get("FAKE_DOCKER_RC", "0")))
"""

FAKE_FLOCK = f"""#!{sys.executable}
import os, sys
with open(os.environ["FAKE_FLOCK_LOG"], "a") as f:
    f.write(" ".join(sys.argv[1:4]) + "\\n")
os.execvp(sys.argv[4], sys.argv[4:])
"""

ENV_FILE = """# staging
POSTGRES_PASSWORD=очень-секретно
ANTHROPIC_API_KEY=sk-ant-настоящий
ENABLE_ROOM_BOARD=false
TELEGRAM_TENANT_SLUG=demo-hotel
SENTRY_DSN=
"""


@dataclass(frozen=True)
class DockerCall:
    argv: list[str]
    cwd: str

    @property
    def after_compose(self) -> list[str]:
        assert self.argv[: len(COMPOSE)] == COMPOSE, self.argv
        return self.argv[len(COMPOSE) :]


class Server:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.dir = tmp_path / "opt-hospitality"
        self.dir.mkdir()
        self.env = self.dir / ".env"
        self.env.write_text(ENV_FILE, encoding="utf-8")
        self.env.chmod(0o600)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in (("ssh", FAKE_SSH), ("docker", FAKE_DOCKER), ("flock", FAKE_FLOCK)):
            path = bin_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        (tmp_path / "home").mkdir()
        self.environ = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path / "home"),
            "STAGING_HOST": "staging.invalid",
            "STAGING_SSH_KEY": "/nonexistent/key",
            "STAGING_BASE_URL": "https://staging.invalid",
            "FAKE_SERVER": str(self.dir),
            "FAKE_SSH_LOG": str(tmp_path / "ssh.log"),
            "FAKE_DOCKER_LOG": str(tmp_path / "docker.log"),
            "FAKE_FLOCK_LOG": str(tmp_path / "flock.log"),
        }

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            env={**self.environ, **env},
            capture_output=True,
            text=True,
            check=False,
            cwd=self.tmp,
        )

    def lines(self, name: str) -> list[str]:
        path = self.tmp / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def ssh_commands(self) -> list[str]:
        return [json.loads(line) for line in self.lines("ssh.log")]

    def docker_calls(self) -> list[DockerCall]:
        return [DockerCall(**json.loads(line)) for line in self.lines("docker.log")]


@pytest.fixture
def server(tmp_path: Path) -> Server:
    return Server(tmp_path)


def test_every_action_goes_only_into_the_staging_directory_and_project(server: Server) -> None:
    actions = [
        ("status",),
        ("logs", "app"),
        ("logs", "worker", "50"),
        ("env",),
        ("set", "ENABLE_ROOM_BOARD", "true"),
        ("apply",),
        ("tool", "seed"),
    ]
    for action in actions:
        done = server.run(*action)
        assert done.returncode == 0, (action, done.stderr)

    commands = server.ssh_commands()
    assert len(commands) == len(actions)
    for command in commands:
        assert command.startswith(PREFIX), command
        assert "hospitality-pilot" not in command and "/home/" not in command
    for call in server.docker_calls():
        assert call.cwd == str(server.dir.resolve())
    assert [call.after_compose[0] for call in server.docker_calls()] == [
        "ps",
        "logs",
        "logs",
        "up",
        "exec",
    ]


def test_set_and_apply_wait_for_the_deploy_lock(server: Server) -> None:
    assert server.run("set", "ENABLE_ROOM_BOARD", "true").returncode == 0
    assert server.run("apply").returncode == 0

    assert server.lines("flock.log") == ["-w 600 .deploy.lock"] * 2
    [up] = server.docker_calls()
    assert up.after_compose == ["up", "-d", "--wait", "--wait-timeout", "120"]


def test_set_replaces_the_line_and_keeps_the_rest_and_the_file_mode(server: Server) -> None:
    done = server.run("set", "ENABLE_ROOM_BOARD", "true")
    added = server.run("set", "STAFF_INVITE_TTL_HOURS", "48")

    assert done.returncode == 0 and added.returncode == 0, done.stderr + added.stderr
    text = server.env.read_text(encoding="utf-8")
    assert text.count("ENABLE_ROOM_BOARD=") == 1 and "ENABLE_ROOM_BOARD=true\n" in text
    assert text.endswith("STAFF_INVITE_TTL_HOURS=48\n")
    assert "POSTGRES_PASSWORD=очень-секретно\n" in text and text.startswith("# staging\n")
    assert stat.S_IMODE(server.env.stat().st_mode) == 0o600
    assert sorted(p.name for p in server.dir.iterdir()) == [".env"]


@pytest.mark.parametrize(
    "name",
    [
        "ANTHROPIC_API_KEY",
        "STAFF_PUSH_VAPID_PRIVATE_KEY",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_WEBHOOK_SECRET",
        "POSTGRES_PASSWORD",
        "SENTRY_DSN",
        "PUBLIC_BASE_URL",
        "CLOUDFLARED_CREDS_FILE",
        "BACKUP_DIR",
        "COMPOSE_PROJECT_NAME",
        "COMPOSE_FILE",
        "COMPOSE_PROFILES",
        "VIRUS_SCAN_BACKEND",
        "CLAMAV_HOST",
        "DOCKER_HOST",
        "APP_MEM_LIMIT",
        "DB_CPUS",
        "LLM_TENANT_DAILY_BUDGET_USD",
        "GUEST_CHAT_DAILY_BUDGET_SHARE",
        "SENTRY_ENVIRONMENT",
        "APP_IMAGE",
        "enable_room_board",
        "ENABLE ROOM",
    ],
)
def test_secret_path_and_compose_names_are_refused_before_ssh(server: Server, name: str) -> None:
    refused = server.run("set", name, "x")

    assert refused.returncode == 2
    assert "отказ" in refused.stderr
    assert server.ssh_commands() == []


@pytest.mark.parametrize("name", ["COMPOSE_PROFILES", "VIRUS_SCAN_BACKEND", "CLAMAV_HOST"])
def test_antivirus_is_refused_with_its_own_reason(server: Server, name: str) -> None:
    # Слово основателя 18.12 (PR #1669): антивирус на staging не включает никто, и отказ
    # называет причину, а не отсылает к окну с человеком.
    refused = server.run("set", name, "antivirus")

    assert refused.returncode == 2
    assert "#1406" in refused.stderr
    assert "окно с человеком" not in refused.stderr
    assert server.ssh_commands() == []


@pytest.mark.parametrize(
    "value",
    [
        "it's",
        'say "hi"',
        "line\nSECRET=1",
        "a\rb",
        "$HOME",
        "${TELEGRAM_BOT_TOKEN}",
        "`id`",
        "a b",
        "a;reboot",
        "/home/deploy/hospitality-pilot/backups",
        "../hospitality-pilot",
        "/opt/other",
        "x" * 201,
    ],
)
def test_odd_values_are_refused_before_ssh(server: Server, value: str) -> None:
    refused = server.run("set", "ENABLE_ROOM_BOARD", value)

    assert refused.returncode == 2
    assert server.ssh_commands() == []
    assert "ENABLE_ROOM_BOARD=false\n" in server.env.read_text(encoding="utf-8")


def test_plain_values_pass(server: Server) -> None:
    for value in ("", "Asia/Almaty", "172.16.0.0/12", "kk,ru,en", "0.1", "clamav"):
        assert server.run("set", "SOME_SETTING", value).returncode == 0, value
    text = server.env.read_text(encoding="utf-8")
    assert text.endswith("SOME_SETTING=clamav\n")


def test_env_shows_names_but_never_values(server: Server) -> None:
    done = server.run("env")

    assert done.returncode == 0, done.stderr
    assert "очень-секретно" not in done.stdout and "sk-ant" not in done.stdout
    assert done.stdout.splitlines() == [
        "POSTGRES_PASSWORD  — секрет, путь или деплой: set откажет",
        "ANTHROPIC_API_KEY  — секрет, путь или деплой: set откажет",
        "ENABLE_ROOM_BOARD",
        "TELEGRAM_TENANT_SLUG",
        "SENTRY_DSN  (пусто)  — секрет, путь или деплой: set откажет",
    ]


def test_tool_arguments_arrive_as_data_not_code(server: Server) -> None:
    pwned = server.tmp / "pwned"
    args = [
        "--name",
        "Отель «Тест» 2",
        f"'; touch {pwned}; '",
        f"$(touch {pwned})",
        f"`touch {pwned}`",
        "a\\b",
    ]

    done = server.run("tool", "staff_bootstrap", *args)

    assert done.returncode == 0, done.stderr
    assert not pwned.exists()
    [call] = server.docker_calls()
    assert call.after_compose == [
        "exec",
        "-T",
        "-e",
        "ANTHROPIC_API_KEY=",
        "-e",
        "OPENAI_API_KEY=",
        "app",
        "python",
        "-m",
        "hospitality.tools.staff_bootstrap",
        *args,
    ]


def test_tool_empties_every_model_provider_key_of_the_compose_file(server: Server) -> None:
    compose = COMPOSE_FILE.read_text(encoding="utf-8")
    keys = set(re.findall(r"^\s+([A-Z0-9_]+_API_KEY):", compose, re.M))
    assert keys, "в compose-файле staging не нашлось ключей провайдеров — сверка ослепла"

    assert server.run("tool", "seed").returncode == 0
    [call] = server.docker_calls()
    emptied = {arg.removesuffix("=") for arg in call.argv if arg.endswith("_API_KEY=")}
    missing = keys - emptied
    assert not missing, f"новый провайдер — пустым ключом в NO_PAID_KEYS ops/staging.sh: {missing}"


@pytest.mark.parametrize(
    "module",
    ["../seed", "hospitality.ai.gateway", "os", "-c", "Seed", "seed.py", "no_such_tool"],
)
def test_tool_runs_only_modules_of_hospitality_tools(server: Server, module: str) -> None:
    refused = server.run("tool", module, "x")

    assert refused.returncode == 2
    assert server.ssh_commands() == []


def test_tool_argument_with_newline_is_refused(server: Server) -> None:
    assert server.run("tool", "seed", "a\nb").returncode == 2
    assert server.ssh_commands() == []


@pytest.mark.parametrize(
    "args",
    [
        ("logs", "app; reboot"),
        ("logs", "../app"),
        ("logs", "app", "0"),
        ("logs", "app", "5001"),
        ("logs", "app", "10 app"),
        ("logs",),
        ("status", "extra"),
        ("prune",),
        ("volume", "rm", "x"),
        ("reboot",),
        ("ssh", "ls"),
        (),
    ],
)
def test_anything_outside_the_closed_list_is_refused_before_ssh(
    server: Server, args: tuple[str, ...]
) -> None:
    refused = server.run(*args)

    assert refused.returncode == 2
    assert server.ssh_commands() == []


def test_server_exit_code_comes_back(server: Server) -> None:
    failed = server.run("status", FAKE_DOCKER_RC="3")

    assert failed.returncode == 3
    assert "вывод docker" in failed.stdout
