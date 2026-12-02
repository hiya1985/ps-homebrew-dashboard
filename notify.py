"""Desktop notifications (Windows toasts) for things that finish in the
background: automatic save backups, remote installs, auto-send, the console
coming online.

Uses Windows' own notification API through PowerShell, so nothing extra has
to be installed. The text is passed in environment variables, never pasted
into the script, so a game title or file name can't inject commands.
Elsewhere (Linux/macOS) it uses notify-send / osascript when available.
"""
import base64
import os
import shutil
import subprocess
import sys
import threading

APP_NAME = "PS Homebrew Dashboard"
# PowerShell's own app id: a toast needs a registered app id to be shown
_PS_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
_PS = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$n = $t.GetElementsByTagName('text')
$n.Item(0).AppendChild($t.CreateTextNode($env:PSHD_TITLE)) > $null
$n.Item(1).AppendChild($t.CreateTextNode($env:PSHD_TEXT)) > $null
$toast = [Windows.UI.Notifications.ToastNotification]::new($t)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:PSHD_APPID).Show($toast)
"""


def _windows(title, text):
    env = dict(os.environ, PSHD_TITLE=title[:120], PSHD_TEXT=text[:400], PSHD_APPID=_PS_APP_ID)
    enc = base64.b64encode(_PS.encode("utf-16-le")).decode()
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-EncodedCommand", enc], env=env, capture_output=True, text=True, timeout=20,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:200] or "PowerShell failed")


def _other(title, text):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", APP_NAME, title, text], timeout=10, check=True)
    elif sys.platform == "darwin" and shutil.which("osascript"):
        # title/text passed as arguments, not inside the script
        subprocess.run(["osascript", "-e", "on run argv", "-e",
                        "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run",
                        title, text], timeout=10, check=True)
    else:
        raise RuntimeError("no notification tool found on this system")


def send(title, text, wait=False):
    """Show a notification. Runs in the background unless wait=True (then
    errors are raised, for the Settings test button)."""
    def go():
        if os.name == "nt":
            _windows(title, text)
        else:
            _other(title, text)
    if wait:
        go()
        return
    def bg():
        try:
            go()
        except Exception:
            pass                       # a notification is never worth breaking anything for
    threading.Thread(target=bg, name="notify", daemon=True).start()
