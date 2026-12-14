"""HostSkill: команды на самой хост-машине. Тесты запускают настоящие процессы."""
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.skills.host import HostSkill

windows_only = pytest.mark.skipif(os.name != "nt", reason="PowerShell и cmd — на Windows")


async def _skill(tmp_path) -> HostSkill:
    skill = HostSkill()
    skill.agent = SimpleNamespace(memory=SimpleNamespace(memory_dir=str(tmp_path)))
    await skill.start()
    return skill


async def test_python_runs_in_the_agent_workspace_and_keeps_cyrillic(tmp_path):
    skill = await _skill(tmp_path)
    r = await skill.python(code="import os\nprint('папка:', os.path.basename(os.getcwd()))\nopen('след.txt', 'w').close()")
    assert r["exit_code"] == 0, r
    assert r["stdout"].strip() == "папка: workspace"
    assert os.path.exists(tmp_path / "workspace" / "след.txt")


async def test_failed_code_returns_the_traceback(tmp_path):
    skill = await _skill(tmp_path)
    r = await skill.python(code="raise RuntimeError('не вышло')")
    assert r["exit_code"] == 1
    assert "RuntimeError: не вышло" in r["stderr"]


@windows_only
async def test_exec_and_powershell_keep_cyrillic(tmp_path):
    skill = await _skill(tmp_path)
    r = await skill.exec(command="echo привет из cmd")
    assert r["exit_code"] == 0 and r["stdout"].strip() == "привет из cmd", r
    r = await skill.powershell(command="Write-Output 'привет из powershell'")
    assert r["exit_code"] == 0 and r["stdout"].strip() == "привет из powershell", r


@windows_only
async def test_powershell_runs_a_multiline_script(tmp_path):
    skill = await _skill(tmp_path)
    r = await skill.powershell(command="$n = 0\nforeach ($i in 1..3) {\n    $n += $i\n}\nif ($n -eq 6) {\n    Write-Output \"сумма $n\"\n}")
    assert r["stdout"].strip() == "сумма 6", r


async def test_timeout_kills_the_command_with_its_children(tmp_path):
    # Дочерний процесс пишет свой pid и засыпает: браузер или сервер, запущенный командой,
    # не должен пережить таймаут.
    skill = await _skill(tmp_path)
    code = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
        "open('child.pid', 'w').write(str(child.pid))\n"
        "time.sleep(600)\n"
    )
    started = time.time()
    r = await skill.python(code=code, timeout=3)
    assert r == {"error": "timeout 3s"}
    assert time.time() - started < 30
    pid = int(open(tmp_path / "workspace" / "child.pid").read())
    if os.name == "nt":
        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        assert str(pid) not in listing, listing
