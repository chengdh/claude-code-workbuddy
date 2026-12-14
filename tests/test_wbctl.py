#!/usr/bin/env python3
"""End-to-end smoke tests for wbctl using a throwaway HOME/config dir.

Checks: settings generation, unauthenticated health, and the 401 error envelope
Claude Code would see before `wbctl login`.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WBCTL = os.path.join(ROOT, "src", "wbctl.py")
failures = []


def check(label, got, want):
    if got != want:
        failures.append(label)
        print("FAIL %s\n     got  %r\n     want %r" % (label, got, want))
    else:
        print("PASS %s" % label)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run(args, env):
    return subprocess.run([sys.executable, WBCTL, *args], env=env,
                          capture_output=True, text=True, timeout=60)


def main():
    tmp = tempfile.mkdtemp(prefix="wbctl-test-")
    cfg = os.path.join(tmp, "config")
    env = dict(os.environ, WORKBUDDY_CONFIG_DIR=cfg, PYTHONUNBUFFERED="1")
    port = free_port()
    env["WORKBUDDY_BRIDGE_PORT"] = str(port)
    proc = None
    try:
        # settings profile
        res = run(["settings", "--model", "glm-5.3"], env)
        check("settings exit", res.returncode, 0)
        path = os.path.join(cfg, "settings.json")
        data = json.load(open(path))
        check("settings model", data["model"], "glm-5.3")
        check("settings base url", data["env"]["ANTHROPIC_BASE_URL"],
              "http://127.0.0.1:%s" % port)
        check("settings context window", data["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "1000000")
        check("settings perms", oct(os.stat(path).st_mode & 0o777), "0o600")

        # bridge starts without a credential and answers 401
        proc = subprocess.Popen([sys.executable, WBCTL, "serve"], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        health = None
        for _ in range(50):
            try:
                with urllib.request.urlopen("http://127.0.0.1:%s/health" % port, timeout=1) as r:
                    health = json.loads(r.read())
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        check("bridge health", bool(health and health.get("ok")), True)
        check("bridge reports unauthenticated", health.get("authenticated"), False)

        req = urllib.request.Request(
            "http://127.0.0.1:%s/v1/messages" % port,
            data=json.dumps({"model": "x", "max_tokens": 8,
                             "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"content-type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=10)
            check("unauthenticated status", 200, 401)
        except urllib.error.HTTPError as e:
            check("unauthenticated status", e.code, 401)
            payload = json.loads(e.read())
            check("unauth error type", payload["error"]["type"], "authentication_error")
            check("unauth hint", "wbctl login" in payload["error"]["message"], True)

        # doctor notices the missing credential
        res = run(["doctor"], env)
        check("doctor fails without credential", res.returncode, 1)
        check("doctor mentions login", "wbctl login" in res.stdout, True)

        # models table renders every known id
        res = run(["models"], env)
        check("models exit", res.returncode, 0)
        check("models lists glm-5.3", "glm-5.3" in res.stdout, True)

        # --- integrate / deintegrate -------------------------------------------
        claude_dir = os.path.join(tmp, "claude")
        os.makedirs(claude_dir)
        claude_settings = os.path.join(claude_dir, "settings.json")
        original = {
            "env": {"ANTHROPIC_BASE_URL": "https://ark.example.com/api/plan",
                    "ANTHROPIC_AUTH_TOKEN": "tok-123",
                    "ANTHROPIC_MODEL": "ark-code-latest",
                    "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "1048576"},
            "model": "deepseek-v4-flash",
            "modelPicker": {"options": [{"model": "ark-code-latest", "label": "Ark"}]},
        }
        with open(claude_settings, "w") as f:
            json.dump(original, f)
        ienv = dict(env, CLAUDE_CONFIG_DIR=claude_dir)

        # The picker rows must be exactly the curated set the bridge can translate.
        model_list = run(["models"], env).stdout
        curated_full = [ln.split()[0] for ln in model_list.splitlines() if ln.startswith("wb/")]
        check("curated ids unique", len(set(curated_full)), len(curated_full))

        res = run(["integrate"], ienv)
        check("integrate exit", res.returncode, 0)
        merged = json.load(open(claude_settings))
        genv = merged["env"]
        check("integrate base url", genv["ANTHROPIC_BASE_URL"], "http://127.0.0.1:%s" % port)
        check("integrate token swapped", genv["ANTHROPIC_AUTH_TOKEN"], "workbuddy-bridge")
        check("integrate default from env", merged["model"], "ark-code-latest")
        options = merged["modelPicker"]["options"]
        wb_rows = [r for r in options if r["model"].startswith("wb/")]
        check("integrate curated rows", len(wb_rows), len(curated_full))
        check("integrate rows match models",
              [r["model"] for r in wb_rows],
              curated_full)
        check("integrate kept upstream row", options[0]["model"], "ark-code-latest")
        check("integrate behavesAs", wb_rows[0].get("behavesAs"), "claude-sonnet-4-5")

        upstream = json.load(open(os.path.join(cfg, "upstream.json")))
        check("integrate upstream url", upstream["base_url"], "https://ark.example.com/api/plan")
        check("integrate upstream token", upstream["auth_token"], "tok-123")

        res = run(["integrate"], ienv)
        again = json.load(open(claude_settings))
        check("integrate idempotent rows",
              len([r for r in again["modelPicker"]["options"] if r["model"].startswith("wb/")]),
              len(curated_full))

        res = run(["deintegrate"], ienv)
        check("deintegrate exit", res.returncode, 0)
        restored = json.load(open(claude_settings))
        check("deintegrate base url", restored["env"]["ANTHROPIC_BASE_URL"],
              "https://ark.example.com/api/plan")
        check("deintegrate token", restored["env"]["ANTHROPIC_AUTH_TOKEN"], "tok-123")
        check("deintegrate model", restored["model"], "deepseek-v4-flash")
        check("deintegrate rows", len(restored["modelPicker"]["options"]), 1)
        check("deintegrate upstream file removed",
              os.path.exists(os.path.join(cfg, "upstream.json")), False)
    finally:
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if failures:
        print("%d failure(s): %s" % (len(failures), ", ".join(failures)))
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
