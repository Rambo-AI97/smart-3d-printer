"""Windows port: winsvc command construction, Windows path defaults, and every module importing without fcntl/grp.
Platform independent: nothing here talks to systemd, Task Scheduler or a real printer."""
import base64
import importlib
import json
import pathlib
import pkgutil
import subprocess
import sys
import traceback

import pytest

import p3d
from p3d import config, winsvc


@pytest.fixture
def win(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("P3D_NO_NOTIFY", "1")
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(winsvc.subprocess, "run", fake_run)
    return calls


def test_paths_under_localappdata(win, tmp_path):
    assert winsvc.units_dir() == tmp_path / "local/p3d/units"
    assert winsvc.log_file("p3d-print") == tmp_path / "local/p3d/logs/p3d-print.log"
    assert winsvc.task_name("print") == "p3d-print" and winsvc.task_name("p3d-web") == "p3d-web"


def test_start_writes_json_and_runs_task(win, tmp_path, monkeypatch):
    monkeypatch.setenv("P3D_DATA", "D:/p3d-data")
    winsvc.start("p3d-print", ["-m", "p3d.netsender", "--queued"])
    spec = json.loads((tmp_path / "local/p3d/units/p3d-print.json").read_text())
    assert spec["args"] == ["-m", "p3d.netsender", "--queued"] and spec["env"]["P3D_DATA"] == "D:/p3d-data"
    assert win == [["schtasks", "/Run", "/TN", "p3d-print"]]
    assert winsvc.is_active("p3d-print")        # just requested: counts as active until the pid file appears


def test_start_failure_clears_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(winsvc.subprocess, "run", lambda c, *a, **k: subprocess.CompletedProcess(c, 1, "", "not found"))
    with pytest.raises(RuntimeError, match="install-service"):
        winsvc.start("p3d-print", ["--queued"])
    assert not winsvc.is_active("p3d-print")


def test_is_active_uses_pid_file(win, tmp_path, monkeypatch):
    f = winsvc.pid_file("p3d-web")
    f.parent.mkdir(parents=True)
    f.write_text(json.dumps({"pid": 4242, "started": 1}))
    monkeypatch.setattr(winsvc, "_proc_alive", lambda pid: pid == 4242)
    assert winsvc.is_active("p3d-web")
    monkeypatch.setattr(winsvc, "_proc_alive", lambda pid: False)
    assert not winsvc.is_active("p3d-web")
    assert not winsvc.is_active("p3d-cooldown")


def test_stop_ends_task_then_kills_tree(win, tmp_path, monkeypatch):
    f = winsvc.pid_file("p3d-print")
    f.parent.mkdir(parents=True)
    f.write_text(json.dumps({"pid": 777, "started": 1}))
    monkeypatch.setattr(winsvc, "_proc_alive", lambda pid: True)
    winsvc.stop("p3d-print")
    assert win == [["schtasks", "/End", "/TN", "p3d-print"], ["taskkill", "/T", "/F", "/PID", "777"]]
    assert not f.exists()


def test_register_script_web_vs_ondemand():
    web = winsvc.register_script("p3d-web", r"C:\Py\pythonw.exe", r"C:\data\p3d", trigger=True)
    assert "-AtStartup" in web and "-AtLogOn" in web
    assert "-RestartCount 999" in web and "-RestartInterval (New-TimeSpan -Minutes 1)" in web
    assert "-LogonType S4U" in web and "-RunLevel Limited" in web
    assert "-ExecutionTimeLimit ([TimeSpan]::Zero)" in web and "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries" in web
    assert "-MultipleInstances IgnoreNew" in web
    assert "'-X utf8 -m p3d.winsvc run p3d-web'" in web and r"'C:\Py\pythonw.exe'" in web
    job = winsvc.register_script("p3d-print", "pythonw.exe", "w")
    assert "-Trigger" not in job and "AtStartup" not in job and "-RestartCount" not in job
    assert "-TaskName 'p3d-print'" in job


def test_powershell_cmd_encodes_script():
    cmd = winsvc.powershell_cmd("Write-Output 'hi'")
    assert cmd[0] == "powershell.exe" and cmd[-2] == "-EncodedCommand"
    assert base64.b64decode(cmd[-1]).decode("utf-16-le") == "Write-Output 'hi'"


def test_install_registers_three_tasks(win, tmp_path, monkeypatch):
    monkeypatch.setattr(winsvc, "_read_pid", lambda u: (0, 0, 0))
    winsvc.install()
    ps = [c for c in win if c[0] == "powershell.exe"]
    scripts = [base64.b64decode(c[-1]).decode("utf-16-le") for c in ps]
    assert [n for n in ("p3d-web", "p3d-print", "p3d-cooldown") if any(f"-TaskName '{n}'" in s for s in scripts)] == \
        ["p3d-web", "p3d-print", "p3d-cooldown"]
    assert ["schtasks", "/Run", "/TN", "p3d-web"] in win
    for n in winsvc.UNITS:
        assert (tmp_path / f"local/p3d/units/{n}.json").exists()


def test_module_args():
    assert winsvc.module_args(["-m", "p3d", "web", "--foreground"]) == ("p3d", ["web", "--foreground"])
    assert winsvc.module_args(["--queued"]) == ("p3d.sender", ["--queued"])


def test_run_executes_module_and_cleans_pid(win, tmp_path, monkeypatch):
    marker = tmp_path / "ran.txt"
    pkg = tmp_path / "fakemod.py"
    pkg.write_text(f"import sys, pathlib\npathlib.Path(r'{marker}').write_text(' '.join(sys.argv))\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    winsvc.write_unit("p3d-print", ["-m", "fakemod", "--queued"])
    out, err = sys.stdout, sys.stderr
    try:
        assert winsvc.run("p3d-print") == 0
    finally:
        sys.stdout, sys.stderr = out, err
    assert marker.read_text() == "fakemod --queued"
    assert not winsvc.pid_file("p3d-print").exists()
    assert "fakemod --queued" in winsvc.log_file("p3d-print").read_text()


def test_python_exe_prefers_pythonw(tmp_path, monkeypatch):
    (tmp_path / "python.exe").write_text("")
    (tmp_path / "pythonw.exe").write_text("")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    assert winsvc.python_exe().endswith("pythonw.exe") and winsvc.python_exe(False).endswith("python.exe")


def test_windows_default_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "roam"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("P3D_CONFIG", raising=False)
    src = (config.PKG / "config.py").read_text()
    ns = {"__name__": "p3d._wincfg", "__file__": str(config.PKG / "config.py"), "__package__": "p3d"}
    exec(compile(src, "config.py", "exec"), ns)
    assert ns["CONFIG_FILE"] == tmp_path / "roam/p3d/config.toml"
    assert ns["XDG_DATA"] == tmp_path / "local"
    assert ns["ORCA_DIR"] == tmp_path / "roam/OrcaSlicer"


def test_windows_helpers_skip_linux_things(monkeypatch):
    monkeypatch.setattr(config, "WINDOWS", True)
    assert config.in_dialout_group() == (False, False)
    monkeypatch.delenv("XAUTHORITY", raising=False)
    config._x_auth()
    assert "XAUTHORITY" not in __import__("os").environ
    called = []
    monkeypatch.delenv("P3D_NO_NOTIFY", raising=False)
    monkeypatch.setattr(config.subprocess, "run", lambda *a, **k: called.append(a))
    config.desktop_notify("t", "m")
    assert not called
    assert "log file" in config.log_hint("p3d-print")


def test_linux_log_hint_unchanged(monkeypatch):
    monkeypatch.setattr(config, "WINDOWS", False)
    assert config.log_hint("p3d-print") == "journalctl --user -u p3d-print"


def test_runner_start_unit_routes_to_winsvc(monkeypatch):
    from p3d import runner
    monkeypatch.setattr(config, "WINDOWS", True)
    got = []
    monkeypatch.setattr(winsvc, "start", lambda unit, args: got.append((unit, args)))
    runner.start_unit("p3d-cooldown", ["--cooldown"])
    assert got == [("p3d-cooldown", ["--cooldown"])]


def test_camera_unavailable_without_fcntl(monkeypatch):
    from p3d import camera
    monkeypatch.setattr(camera, "fcntl", None)
    assert camera.find_device("") == "" and not camera.Camera().available()


def _all_modules():
    return [m.name for m in pkgutil.walk_packages(p3d.__path__, "p3d.")
            if m.name != "p3d.__main__" and not m.name.startswith(("p3d.model.", "p3d.shapes", "p3d.eng"))]


def test_every_module_imports_without_fcntl_and_grp(monkeypatch):
    """None in sys.modules makes `import fcntl` raise ImportError, like on Windows."""
    for name in ("fcntl", "grp", "termios", "pwd", "resource"):
        monkeypatch.setitem(sys.modules, name, None)
    for name in [n for n in sys.modules if n == "p3d" or n.startswith("p3d.")]:
        monkeypatch.delitem(sys.modules, name)
    failed = {}
    for name in _all_modules():
        try:
            importlib.import_module(name)
        except Exception as e:      # optional extras (paho, mcp, numpy) may be absent: only fcntl/grp matter here
            frames = [f for f in traceback.extract_tb(e.__traceback__) if not f.filename.startswith("<frozen")]
            ours = frames and frames[-1].filename.startswith(str(pathlib.Path(p3d.__file__).parent))
            if ours and any(k in str(e) for k in ("fcntl", "grp", "termios", "pwd", "resource")):
                failed[name] = repr(e)   # (pyserial itself needs fcntl on Linux; its Windows backend does not)
    assert not failed, failed
