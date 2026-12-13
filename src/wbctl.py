#!/usr/bin/env python3
"""wbctl -- manage the Claude Code x WorkBuddy AI bridge.

Subcommands:
  login            sign in to WorkBuddy (browser or any other device) and store the credential
  logout           remove the stored credential
  status           credential / service / bridge health at a glance
  serve            run the bridge in the foreground (systemd uses this)
  start|stop|restart
  service install|remove|enable|disable
  settings         write the Claude Code settings profile used by `claude-wb`
  models           list the WorkBuddy models this bridge knows about
  doctor           diagnose a broken setup
  version
"""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

VERSION = "0.1.0"
UNIT_NAME = "wb-bridge.service"
BASE = "https://www.workbuddy.cn"
UA = "CLI/2.63.2 CodeBuddy/2.63.2"
DEFAULT_MODEL = os.environ.get("WORKBUDDY_DEFAULT_MODEL") or "deepseek-v4-flash"


# --- paths ---------------------------------------------------------------------

def config_dir():
    return os.path.expanduser(
        os.environ.get("WORKBUDDY_CONFIG_DIR")
        or os.path.join(os.environ.get("XDG_CONFIG_HOME") or "~/.config",
                        "claude-code-workbuddy"))


def auth_path():
    return os.path.join(config_dir(), "workbuddy-bridge-auth.json")


def settings_path():
    return os.path.join(config_dir(), "settings.json")


def locate_bridge():
    """Find wb_bridge.py next to this file, in the installed libdir, or in a repo."""
    here = os.path.dirname(os.path.abspath(__file__))
    prefix = os.path.dirname(here)
    candidates = [
        os.environ.get("WB_BRIDGE_SCRIPT") or "",
        os.path.join(here, "wb_bridge.py"),
        os.path.join(prefix, "lib", "claude-code-workbuddy", "wb_bridge.py"),
        "/usr/lib/claude-code-workbuddy/wb_bridge.py",
        os.path.expanduser("~/.local/lib/claude-code-workbuddy/wb_bridge.py"),
        os.path.join(prefix, "src", "wb_bridge.py"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise SystemExit("wbctl: cannot find wb_bridge.py (set WB_BRIDGE_SCRIPT)")


def load_bridge():
    path = locate_bridge()
    spec = importlib.util.spec_from_file_location("wb_bridge", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bridge_url():
    port = os.environ.get("WORKBUDDY_BRIDGE_PORT") or "4318"
    return "http://127.0.0.1:%s" % port


# --- credential / HTTP ----------------------------------------------------------

def auth_headers(extra=None):
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": BASE,
        "Referer": BASE + "/",
        "User-Agent": UA,
        "X-Product": "SaaS",
        "X-No-Authorization": "true",
        "X-No-User-Id": "1",
        "X-No-Enterprise-Id": "1",
        "X-No-Department-Info": "1",
    }
    h.update(extra or {})
    return h


def http_json(path, payload=None, method=None, extra=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
                                 headers=auth_headers(extra), method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def read_cred():
    try:
        with open(auth_path()) as f:
            return json.load(f).get("credential") or None
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def write_cred(cred):
    os.makedirs(config_dir(), mode=0o700, exist_ok=True)
    path = auth_path()
    tmp = path + ".new"
    with open(tmp, "w") as f:
        json.dump({"version": 1, "credential": cred}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# --- systemd --------------------------------------------------------------------

def systemctl(*args, check=False):
    return subprocess.run(["systemctl", "--user", *args],
                          capture_output=True, text=True, check=check)


def systemd_usable():
    if not shutil.which("systemctl"):
        return False
    try:
        res = systemctl("show-environment")
    except OSError:
        return False
    return res.returncode == 0


def unit_path():
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return os.path.expanduser(os.path.join(base, "systemd", "user", UNIT_NAME))


UNIT_TEMPLATE = """[Unit]
Description=WorkBuddy AI bridge for Claude Code
Documentation=https://github.com/chengdh/claude-code-workbuddy
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={exec_start}
Environment=PYTHONUNBUFFERED=1
{environment}Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=default.target
"""


def write_unit():
    path = unit_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    exec_start = "%s %s serve" % (sys.executable, os.path.abspath(__file__))
    environment = ""
    if os.environ.get("WORKBUDDY_BRIDGE_PORT"):
        environment = "Environment=WORKBUDDY_BRIDGE_PORT=%s\n" % os.environ["WORKBUDDY_BRIDGE_PORT"]
    if os.environ.get("WORKBUDDY_DEFAULT_MODEL"):
        environment += "Environment=WORKBUDDY_DEFAULT_MODEL=%s\n" % os.environ["WORKBUDDY_DEFAULT_MODEL"]
    with open(path, "w") as f:
        f.write(UNIT_TEMPLATE.format(exec_start=exec_start, environment=environment))
    return path


# --- fallback (no systemd) ------------------------------------------------------

def pid_path():
    return os.path.join(config_dir(), "bridge.pid")


def direct_pid():
    try:
        with open(pid_path()) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return pid
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        return None


def direct_start():
    if direct_pid():
        return "already running"
    os.makedirs(config_dir(), mode=0o700, exist_ok=True)
    log = open(os.path.join(config_dir(), "bridge.log"), "ab")
    proc = subprocess.Popen([sys.executable, locate_bridge()],
                            stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                            start_new_session=True)
    with open(pid_path(), "w") as f:
        f.write(str(proc.pid))
    return "started pid %d" % proc.pid


def direct_stop():
    pid = direct_pid()
    if not pid:
        return "not running"
    os.kill(pid, 15)
    for _ in range(30):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    try:
        os.unlink(pid_path())
    except FileNotFoundError:
        pass
    return "stopped"


# --- commands -------------------------------------------------------------------

def cmd_login(args):
    nonce = uuid.uuid4().hex
    env = http_json("/v2/plugin/auth/state?platform=CLI&nonce=" + nonce, {"nonce": nonce})
    data = env.get("data") or {}
    state, url = data.get("state"), data.get("authUrl")
    if not state or not url:
        print("login failed: %s" % (env.get("msg") or env), file=sys.stderr)
        return 1
    print("Open this URL in any browser and approve the sign-in:\n")
    print("  " + url + "\n")
    print("Waiting for approval (Ctrl-C to abort) ...", flush=True)
    deadline = time.time() + (args.timeout or 900)
    while time.time() < deadline:
        try:
            res = http_json("/v2/plugin/auth/token?state=" + urllib.parse.quote(state))
        except Exception as exc:  # noqa: BLE001
            print("  poll error: %r" % (exc,), file=sys.stderr)
            time.sleep(3)
            continue
        code = res.get("code")
        if code == 11217:
            time.sleep(2)
            continue
        payload = res.get("data") or {}
        token = payload.get("accessToken") or ""
        if code != 0 or not token:
            print("login failed: %s %s" % (code, res.get("msg")), file=sys.stderr)
            return 1
        cred = {
            "accessToken": token,
            "refreshToken": payload.get("refreshToken") or "",
            "expiresAtMs": int(time.time() * 1000 + (payload.get("expiresIn") or 0) * 1000),
            "uid": payload.get("uid") or "",
            "domain": payload.get("domain") or "www.workbuddy.cn",
            "nickname": payload.get("nickname") or "",
        }
        write_cred(cred)
        print("signed in%s -- credential saved to %s"
              % (" as " + cred["nickname"] if cred["nickname"] else "", auth_path()))
        if systemd_usable() and systemctl("is-active", "--quiet", UNIT_NAME).returncode == 0:
            systemctl("restart", UNIT_NAME)
            print("bridge service restarted")
        return 0
    print("login timed out", file=sys.stderr)
    return 1


def cmd_logout(args):
    try:
        os.unlink(auth_path())
        print("credential removed")
    except FileNotFoundError:
        print("no credential stored")
    return 0


def cmd_status(args):
    cred = read_cred()
    health = None
    try:
        with urllib.request.urlopen(bridge_url() + "/health", timeout=3) as r:
            health = json.loads(r.read())
    except Exception:  # noqa: BLE001
        pass
    service = "unknown"
    if systemd_usable():
        service = systemctl("is-active", UNIT_NAME).stdout.strip() or "inactive"
    info = {
        "version": VERSION,
        "auth_file": auth_path(),
        "authenticated": bool(cred),
        "expires_at_ms": (cred or {}).get("expiresAtMs"),
        "nickname": (cred or {}).get("nickname"),
        "service": service,
        "bridge": health,
        "settings": settings_path(),
        "settings_exists": os.path.isfile(settings_path()),
        "claude": shutil.which("claude"),
    }
    if args.json:
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0
    print("wbctl %s" % VERSION)
    print("  service      : %s" % service)
    if health:
        print("  bridge       : %s %s (model %s)" % (bridge_url(), "up" if health.get("ok") else "down",
                                                     health.get("model")))
    else:
        print("  bridge       : %s unreachable" % bridge_url())
    if cred:
        left = ""
        exp = cred.get("expiresAtMs") or 0
        if exp:
            mins = int((exp / 1000 - time.time()) / 60)
            left = " (%s)" % ("expired" if mins <= 0 else "expires in %dm" % mins)
        print("  account      : %s%s" % (cred.get("nickname") or cred.get("uid") or "signed in", left))
    else:
        print("  account      : not signed in -- run `wbctl login`")
    print("  settings     : %s%s" % (settings_path(), "" if os.path.isfile(settings_path()) else " (missing)"))
    print("  claude       : %s" % (shutil.which("claude") or "not found"))
    return 0


def cmd_serve(args):
    bridge = load_bridge()
    return bridge.main()


def cmd_start(args):
    if systemd_usable() and os.path.exists(unit_path()):
        res = systemctl("start", UNIT_NAME)
        print(res.stderr.strip() or "bridge service started")
        return 0 if res.returncode == 0 else 1
    print(direct_start())
    return 0


def cmd_stop(args):
    if systemd_usable() and os.path.exists(unit_path()):
        res = systemctl("stop", UNIT_NAME)
        print(res.stderr.strip() or "bridge service stopped")
        return 0 if res.returncode == 0 else 1
    print(direct_stop())
    return 0


def cmd_restart(args):
    if systemd_usable() and os.path.exists(unit_path()):
        systemctl("daemon-reload")
        res = systemctl("restart", UNIT_NAME)
        print(res.stderr.strip() or "bridge service restarted")
        return 0 if res.returncode == 0 else 1
    direct_stop()
    print(direct_start())
    return 0


def cmd_service(args):
    action = args.action
    if action == "install":
        path = write_unit()
        print("wrote %s" % path)
        if systemd_usable():
            systemctl("daemon-reload")
        return 0
    if action == "remove":
        try:
            os.unlink(unit_path())
        except FileNotFoundError:
            pass
        if systemd_usable():
            systemctl("daemon-reload")
        print("unit removed")
        return 0
    if action in ("enable", "disable"):
        if not systemd_usable():
            print("systemd user instance is not available", file=sys.stderr)
            return 1
        res = systemctl(action, "--now", UNIT_NAME)
        if res.returncode != 0:
            print(res.stderr.strip(), file=sys.stderr)
            return 1
        print("service %sd" % action)
        return 0
    print("unknown service action", file=sys.stderr)
    return 2


def claude_model_settings(model):
    bridge = load_bridge()
    meta = bridge.MODEL_TABLE.get(model) or {}
    ctx = int(meta.get("ctx") or 200000)
    data = {
        "env": {
            "ANTHROPIC_BASE_URL": bridge_url(),
            "ANTHROPIC_AUTH_TOKEN": "workbuddy-bridge",
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_SMALL_FAST_MODEL": model,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(ctx),
        },
        "model": model,
        # Claude Code warns about model ids it does not know; map a known id onto
        # the bridge's model so the warning disappears without lying about the
        # context window.
        "modelOverrides": {"claude-opus-5.5": model},
    }
    return data


def cmd_settings(args):
    model = args.model or DEFAULT_MODEL
    path = settings_path()
    os.makedirs(config_dir(), mode=0o700, exist_ok=True)
    data = claude_model_settings(model)
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.chmod(path, 0o600)
    print("wrote %s (model %s)" % (path, model))
    print("run Claude Code through the bridge with:  claude-wb")
    return 0


def cmd_models(args):
    bridge = load_bridge()
    rows = sorted(bridge.MODEL_TABLE.items())
    print("%-22s %10s %10s" % ("model", "window", "max_tokens"))
    for name, meta in rows:
        print("%-22s %10s %10s" % (name, meta.get("ctx"), meta.get("max")))
    print("\ndefault: %s (override with --model or WORKBUDDY_DEFAULT_MODEL)" % DEFAULT_MODEL)
    return 0


def cmd_doctor(args):
    ok = True
    def line(good, label, detail=""):
        nonlocal ok
        ok = ok and good
        print("%s %-28s %s" % ("PASS" if good else "FAIL", label, detail))

    line(sys.version_info >= (3, 9), "python >= 3.9", sys.version.split()[0])
    line(shutil.which("claude") is not None, "claude on PATH", shutil.which("claude") or "")
    cred = read_cred()
    line(cred is not None, "credential", auth_path() if cred else "missing -- run `wbctl login`")
    if cred and cred.get("expiresAtMs"):
        alive = cred["expiresAtMs"] > time.time() * 1000
        line(alive, "credential fresh", "expires %s" % time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(cred["expiresAtMs"] / 1000)))
    health = None
    try:
        with urllib.request.urlopen(bridge_url() + "/health", timeout=3) as r:
            health = json.loads(r.read())
    except Exception:  # noqa: BLE001
        pass
    line(health is not None, "bridge reachable", bridge_url())
    line(os.path.isfile(settings_path()), "claude settings", settings_path())
    if systemd_usable():
        enabled = systemctl("is-enabled", UNIT_NAME).stdout.strip()
        line(enabled in ("enabled", "enabled-runtime"), "service enabled", enabled or "disabled")
    return 0 if ok else 1


def cmd_version(args):
    print("wbctl %s" % VERSION)
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="wbctl", description="Claude Code x WorkBuddy AI bridge")
    p.add_argument("--version", action="version", version="wbctl " + VERSION)
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("login", help="sign in to WorkBuddy and store the credential")
    sp.add_argument("--timeout", type=int, default=900)
    sp.set_defaults(func=cmd_login)

    sp = sub.add_parser("logout", help="remove the stored credential")
    sp.set_defaults(func=cmd_logout)

    sp = sub.add_parser("status", help="show credential, service and bridge state")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("serve", help="run the bridge in the foreground")
    sp.set_defaults(func=cmd_serve)

    for name, func in (("start", cmd_start), ("stop", cmd_stop), ("restart", cmd_restart)):
        sp = sub.add_parser(name, help="%s the bridge" % name)
        sp.set_defaults(func=func)

    sp = sub.add_parser("service", help="install/enable the systemd user unit")
    sp.add_argument("action", choices=("install", "remove", "enable", "disable"))
    sp.set_defaults(func=cmd_service)

    sp = sub.add_parser("settings", help="write the Claude Code settings profile")
    sp.add_argument("--model", help="WorkBuddy model id (default %s)" % DEFAULT_MODEL)
    sp.set_defaults(func=cmd_settings)

    sp = sub.add_parser("models", help="list known models")
    sp.set_defaults(func=cmd_models)

    sp = sub.add_parser("doctor", help="diagnose a broken setup")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("version", help="print the version")
    sp.set_defaults(func=cmd_version)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
