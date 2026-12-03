#!/usr/bin/env python3
"""Run the Workday half of the job alerts on this Mac every 10 minutes.

    python3 mac_job.py install      set up (or update) and start the background job
    python3 mac_job.py status       is it running, and what did the last check do
    python3 mac_job.py test         check now; send and save nothing
    python3 mac_job.py uninstall    stop it and remove its files and Keychain entries

The Telegram token is kept in the login Keychain, never in a file or the plist.
"""
import getpass
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time

LABEL = "com.job-alerts.workday"
HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
APP = os.path.join(HOME, "Library", "Application Support", "job-alerts")
PLIST = os.path.join(HOME, "Library", "LaunchAgents", f"{LABEL}.plist")
LOG = os.path.join(APP, "log.txt")
FILES = ["job_alerts.py", "mac_job.py", "config.json", "workday_facets.json"]
SERVICE = "job-alerts"
DOMAIN = f"gui/{os.getuid()}"


def keychain_get(name):
    done = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", name, "-w"],
                          capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else None


def keychain_set(name, value):
    # Through stdin, so the value never shows up in the process list. The character check
    # also rules out quoting problems.
    if not re.fullmatch(r"[A-Za-z0-9:_-]+", value):
        sys.exit(f"{name} contains unexpected characters.")
    subprocess.run(["security", "-i"], text=True, capture_output=True,
                   input=f'add-generic-password -U -s {SERVICE} -a {name} -w "{value}"\n')
    if keychain_get(name) != value:
        sys.exit(f"Could not save {name} to the Keychain.")


def ask_telegram():
    sys.path.insert(0, HERE)
    from setup_telegram import api
    token = getpass.getpass("Paste your Telegram bot token from @BotFather (hidden): ").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        sys.exit("That does not look like a bot token. Nothing was changed.")
    try:
        me = api(token, "getMe")
    except OSError as exc:
        sys.exit(f"Could not reach Telegram ({exc}). Check your connection and run install again.")
    if not me.get("ok"):
        sys.exit(f"Telegram rejected that token: {me.get('description', me)}")
    print(f"Token OK. Now send any message to @{me['result']['username']} in Telegram (waiting 3 minutes)...")
    offset, deadline = None, time.time() + 180
    while time.time() < deadline:
        params = {"timeout": 25, **({"offset": offset} if offset else {})}
        try:
            updates = api(token, "getUpdates", **params).get("result", [])
        except OSError as exc:  # a dropped connection while waiting is normal; try again
            print(f"  connection to Telegram dropped ({exc.__class__.__name__}), retrying...")
            time.sleep(3)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            chat = (update.get("message") or {}).get("chat", {})
            if chat.get("type") != "private":
                continue
            who = f"{chat.get('first_name', '')} @{chat.get('username', '-')}"
            if input(f"Message from {who}. Is that you? [y/N] ").strip().lower() == "y":
                return token, str(chat["id"])
    sys.exit("No message received. Run install again.")


def python_path():
    for path in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        if os.path.exists(path):
            return path
    return shutil.which("python3") or sys.executable


def plist():
    return {
        "Label": LABEL,
        "ProgramArguments": [python_path(), os.path.join(APP, "mac_job.py"), "run"],
        "StartInterval": 600,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": LOG,
        "StandardErrorPath": LOG,
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
    }


def stop():
    subprocess.run(["launchctl", "bootout", f"{DOMAIN}/{LABEL}"], capture_output=True)


def is_loaded():
    return subprocess.run(["launchctl", "print", f"{DOMAIN}/{LABEL}"], capture_output=True).returncode == 0


def install():
    if not (keychain_get("TELEGRAM_BOT_TOKEN") and keychain_get("TELEGRAM_CHAT_ID")):
        token, chat = ask_telegram()
        keychain_set("TELEGRAM_BOT_TOKEN", token)
        keychain_set("TELEGRAM_CHAT_ID", chat)
    stop()
    for _ in range(20):  # bootout returns before the old job is fully gone
        if not is_loaded():
            break
        time.sleep(0.5)
    os.makedirs(APP, mode=0o700, exist_ok=True)
    for name in FILES:
        shutil.copy2(os.path.join(HERE, name), os.path.join(APP, name))
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    with open(PLIST, "wb") as fh:
        plistlib.dump(plist(), fh)
    done = subprocess.run(["launchctl", "bootstrap", DOMAIN, PLIST], capture_output=True, text=True)
    if done.returncode:
        sys.exit(f"macOS did not start the job: {done.stderr.strip()}")
    print("Installed. It is checking now and then every 10 minutes while this Mac is awake.\n"
          "The first run sends every current match. See: python3 mac_job.py status")


def child_env():
    return dict(os.environ, JOB_ALERTS_STATE=os.path.join(APP, "state", "seen.json"))


def run():
    """What launchd calls."""
    if os.path.exists(LOG) and os.path.getsize(LOG) > 500_000:
        with open(LOG, "rb") as fh:
            tail = fh.read()[-100_000:]
        with open(LOG, "r+b") as fh:  # same file: launchd already has it open for appending
            fh.truncate(0)
            fh.write(tail)
    print(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')}")
    env = child_env()
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        value = keychain_get(name)
        if not value:
            sys.exit(f"{name} is not readable from the Keychain (locked, or run install again)")
        env[name] = value
    try:
        return subprocess.run([sys.executable, os.path.join(APP, "job_alerts.py"), "--only-workday"],
                              env=env, timeout=540).returncode
    except subprocess.TimeoutExpired:
        sys.exit("check took over 9 minutes and was stopped")


def test():
    here = HERE if os.path.exists(os.path.join(HERE, "job_alerts.py")) else APP
    return subprocess.run([sys.executable, os.path.join(here, "job_alerts.py"), "--only-workday", "--dry-run"],
                          env=child_env()).returncode


def status():
    print("Background job:", "running on schedule" if is_loaded() else "not installed")
    print("Telegram in Keychain:", "yes" if keychain_get("TELEGRAM_BOT_TOKEN") else "no")
    if os.path.exists(LOG):
        with open(LOG, encoding="utf-8", errors="replace") as fh:
            print("Last check:\n" + fh.read().rpartition("--- ")[2])


def uninstall():
    stop()
    if os.path.exists(PLIST):
        os.remove(PLIST)
    shutil.rmtree(APP, ignore_errors=True)
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        subprocess.run(["security", "delete-generic-password", "-s", SERVICE, "-a", name], capture_output=True)
    print("Removed the background job, its files and its Keychain entries.")


COMMANDS = {"install": install, "status": status, "test": test, "uninstall": uninstall, "run": run}

if __name__ == "__main__":
    if sys.platform != "darwin" or len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    sys.exit(COMMANDS[sys.argv[1]]())
