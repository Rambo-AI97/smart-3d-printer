"""Background units on Windows: Task Scheduler instead of systemd. Same idea as the Linux units:
a unit outlives the process (or SSH session, or web request) that started it.

  start(unit, args)  writes %LOCALAPPDATA%\\p3d\\units\\<unit>.json and runs the registered task `<unit>` (p3d-web, p3d-print, p3d-cooldown)
  task action        `pythonw -m p3d.winsvc run <unit>`: reads the JSON, runs the same module/args the Linux unit would,
                     appends stdout/stderr to %LOCALAPPDATA%\\p3d\\logs\\<unit>.log
  is_active(unit)    pid file written by `run` + an OpenProcess liveness check (no powershell call per poll)
  stop(unit)         schtasks /End, then taskkill /T /F on the recorded pid tree
  install()          Register-ScheduledTask via PowerShell (`p3d install-service`)

Imports cleanly on every OS (the command builders are plain functions and are unit-tested on Linux)."""
import base64
import json
import os
import pathlib
import subprocess
import sys
import time

UNITS = {
    "p3d-web": ["-m", "p3d", "web", "--foreground"],
    "p3d-print": ["-m", "p3d.sender", "--queued"],
    "p3d-cooldown": ["-m", "p3d.sender", "--cooldown"],
}
STARTING_GRACE_S = 20      # a unit just started by start() counts as active until its pid file appears
ENV_KEYS = ("P3D_CONFIG", "P3D_DATA", "P3D_PORT", "P3D_STATE_DIR", "P3D_JOBS", "P3D_SHOTS", "P3D_ORCA_PROFILES",
            "P3D_ORCA_USER_DIR", "P3D_CAD_PYTHON", "P3D_NO_NOTIFY")
CREATE_NO_WINDOW = 0x08000000


def root():
    base = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home() / "AppData/Local")
    return pathlib.Path(base) / "p3d"


def units_dir():
    return root() / "units"


def logs_dir():
    return root() / "logs"


def task_name(unit):
    return unit if unit.startswith("p3d-") else f"p3d-{unit}"


def unit_file(unit):
    return units_dir() / f"{task_name(unit)}.json"


def pid_file(unit):
    return units_dir() / f"{task_name(unit)}.pid"


def log_file(unit):
    return logs_dir() / f"{task_name(unit)}.log"


def module_args(args):
    """(module, argv) for a unit's args: ['-m', 'p3d.netsender', ...] or bare sender args (same rule as service.exec_line)."""
    args = list(args)
    if args and args[0] == "-m":
        return args[1], args[2:]
    return "p3d.sender", args


# ---------- process liveness (ctypes, no psutil) ----------

def _proc_alive(pid):
    if not pid:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    import ctypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def _read_pid(unit):
    try:
        d = json.loads(pid_file(unit).read_text(encoding="utf-8"))
        return int(d.get("pid") or 0), float(d.get("started") or 0), float(d.get("requested") or 0)
    except (OSError, ValueError):
        return 0, 0.0, 0.0


def is_active(unit):
    pid, _, requested = _read_pid(unit)
    if pid and _proc_alive(pid):
        return True
    return bool(requested) and time.time() - requested < STARTING_GRACE_S and not pid


# ---------- command construction ----------

def python_exe(windowless=True):
    """sys.executable, or its pythonw.exe sibling (no console window) when it exists."""
    exe = pathlib.Path(sys.executable)
    if windowless and exe.name.lower() == "python.exe":
        w = exe.with_name("pythonw.exe")
        if w.exists():
            return str(w)
    return str(exe)


def task_action_args(unit):
    return f"-X utf8 -m p3d.winsvc run {task_name(unit)}"


def run_task_cmd(unit):
    return ["schtasks", "/Run", "/TN", task_name(unit)]


def end_task_cmd(unit):
    return ["schtasks", "/End", "/TN", task_name(unit)]


def kill_tree_cmd(pid):
    return ["taskkill", "/T", "/F", "/PID", str(pid)]


def query_task_cmd(unit):
    return ["schtasks", "/Query", "/TN", task_name(unit)]


def _env_snapshot():
    return {k: os.environ[k] for k in ENV_KEYS if os.environ.get(k)}


def write_unit(unit, args, env=None):
    units_dir().mkdir(parents=True, exist_ok=True)
    body = {"unit": task_name(unit), "args": list(args), "env": _env_snapshot() if env is None else env,
            "python": sys.executable, "written": time.time()}
    unit_file(unit).write_text(json.dumps(body, indent=1), encoding="utf-8")


def registered(unit):
    try:
        r = subprocess.run(query_task_cmd(unit), capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def start(unit, args):
    """Write the unit's args and run its task. Raises RuntimeError (with the fix) when the task is not registered."""
    unit = task_name(unit)
    write_unit(unit, args)
    pid_file(unit).write_text(json.dumps({"pid": 0, "requested": time.time()}), encoding="utf-8")
    r = subprocess.run(run_task_cmd(unit), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        pid_file(unit).unlink(missing_ok=True)
        raise RuntimeError(f"could not start task {unit} ({(r.stderr or r.stdout).strip()}): run `p3d install-service` once")


def stop(unit, graceful_s=0):
    """End the task, then kill the recorded process tree. Callers that want a graceful stop (the sender's stop file)
    do that first and call this after; graceful_s waits for the unit to exit by itself before the hard kill."""
    unit = task_name(unit)
    deadline = time.time() + graceful_s
    while graceful_s and time.time() < deadline and is_active(unit):
        time.sleep(0.5)
    subprocess.run(end_task_cmd(unit), capture_output=True, timeout=60)
    pid, _, _ = _read_pid(unit)
    if pid and _proc_alive(pid):
        subprocess.run(kill_tree_cmd(pid), capture_output=True, timeout=60)
    pid_file(unit).unlink(missing_ok=True)


# ---------- registering the tasks ----------

def _q(s):
    return "'" + str(s).replace("'", "''") + "'"


def register_script(unit, exe, workdir, trigger=False):
    """PowerShell that registers one task. web: at startup + at logon, restart every minute (999x); others: on demand.
    All: S4U as the current user (runs without a login session), no time limit, battery ok, no second instance."""
    name = task_name(unit)
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name",
        f"$a = New-ScheduledTaskAction -Execute {_q(exe)} -Argument {_q(task_action_args(name))} -WorkingDirectory {_q(workdir)}",
    ]
    settings = ("New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
                "-ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable")
    if trigger:
        settings += " -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)"
        lines.append("$t = @((New-ScheduledTaskTrigger -AtStartup), (New-ScheduledTaskTrigger -AtLogOn -User $me))")
    lines += [f"$s = {settings}",
              "$p = New-ScheduledTaskPrincipal -UserId $me -LogonType S4U -RunLevel Limited"]
    reg = f"Register-ScheduledTask -TaskName {_q(name)} -Action $a -Settings $s -Principal $p -Force"
    if trigger:
        reg += " -Trigger $t"
    lines.append(reg + " | Out-Null")
    return "\n".join(lines)


def powershell_cmd(script):
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]


def install(start_web=True, print_running=False):
    exe = python_exe()
    workdir = str(root())
    root().mkdir(parents=True, exist_ok=True)
    logs_dir().mkdir(parents=True, exist_ok=True)
    for name, args in UNITS.items():
        if name == "p3d-print" and print_running:
            print(f"skip {name}: a print is running (run again when it ends)")
            continue
        write_unit(name, args)
        r = subprocess.run(powershell_cmd(register_script(name, exe, workdir, trigger=(name == "p3d-web"))),
                           capture_output=True, text=True, timeout=120)
        if r.returncode:
            print(f"FAILED to register {name}: {(r.stderr or r.stdout).strip()[:400]}")
            continue
        print(f"registered task {name}  ({exe} {task_action_args(name)})")
    if start_web:
        if is_active("p3d-web"):
            stop("p3d-web")
        try:
            start("p3d-web", UNITS["p3d-web"])
        except RuntimeError as e:
            print(e)


# ---------- the task action: python -m p3d.winsvc run <unit> ----------

def run(unit):
    """Run inside the scheduled task: stdout/stderr to the log, pid file, then the unit's module."""
    import runpy
    unit = task_name(unit)
    logs_dir().mkdir(parents=True, exist_ok=True)
    log = open(log_file(unit), "a", encoding="utf-8", buffering=1)   # pythonw has no stdout: always redirect
    sys.stdout = sys.stderr = log
    try:
        spec = json.loads(unit_file(unit).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"{time.strftime('%F %T')} {unit}: no unit file ({e}); run `p3d install-service`", flush=True)
        return 2
    os.environ.update(spec.get("env") or {})
    os.environ.setdefault("PYTHONUTF8", "1")
    pid_file(unit).write_text(json.dumps({"pid": os.getpid(), "started": time.time()}), encoding="utf-8")
    module, argv = module_args(spec["args"])
    print(f"\n=== {time.strftime('%F %T')} {unit}: python -m {module} {' '.join(argv)}", flush=True)
    code = 0
    sys.argv = [module, *argv]
    try:
        runpy.run_module(module, run_name="__main__", alter_sys=False)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if e.code not in (None, 0):
            print(f"exit: {e.code}", flush=True)
    except BaseException:
        import traceback
        traceback.print_exc()
        code = 1
    finally:
        pid, _, _ = _read_pid(unit)
        if pid == os.getpid():
            pid_file(unit).unlink(missing_ok=True)
    return code


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if len(a) == 2 and a[0] == "run":
        return run(a[1])
    print("usage: python -m p3d.winsvc run <unit>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
