"""The owner approval page (``GET /oauth/device``): server-rendered, no JavaScript, no external assets.

Every dynamic value is HTML-escaped. Forms POST back to this origin; cookie-authenticated
POSTs carry a CSRF token (HMAC of the session) and are origin-checked in routes.py.
"""
from __future__ import annotations

import time
from html import escape

CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#06070b;color:#e8eaf0;
font:15px/1.5 system-ui,Segoe UI,sans-serif}
main{width:min(440px,92vw);background:#0e1017;border:1px solid #232733;border-radius:14px;padding:28px}
h1{font-size:18px;margin:0 0 4px}p{color:#9aa1b5;margin:6px 0 16px}
label{display:block;font-size:12px;color:#9aa1b5;margin:14px 0 6px}
input[type=text],input[type=password]{width:100%;padding:11px 12px;border-radius:8px;border:1px solid #2c3142;
background:#06070b;color:#fff;font:600 20px ui-monospace,Consolas,monospace;letter-spacing:.14em;text-transform:uppercase}
input[type=password]{font:15px ui-monospace,Consolas,monospace;letter-spacing:0;text-transform:none}
button{padding:10px 18px;border-radius:8px;border:1px solid #2c3142;background:#171a24;color:#e8eaf0;font:inherit;cursor:pointer}
button.ok{background:#1d6b4a;border-color:#2a8d63}button.no{background:#4a2026;border-color:#7a3038}
.row{display:flex;gap:10px;margin-top:18px}dl{margin:14px 0;display:grid;grid-template-columns:auto 1fr;gap:6px 14px}
dt{color:#9aa1b5}dd{margin:0;word-break:break-word}.code{font:700 26px ui-monospace,Consolas,monospace;letter-spacing:.16em}
.err{color:#ff8b94}.good{color:#6fe0a8}
.warn{border:1px solid #7a3038;background:#2a1216;border-radius:8px;padding:10px 12px;margin:12px 0;color:#ffb3ba}
.warn strong{color:#ff8b94;letter-spacing:.08em}
"""


def _page(title: str, body: str) -> str:
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><title>{escape(title)}</title>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><meta name=referrer content=no-referrer>"
            f"<style>{CSS}</style></head><body><main>{body}</main></body></html>")


def login_page(user_code: str = "", error: str = "") -> str:
    err = f"<p class=err>{escape(error)}</p>" if error else ""
    return _page("IRIS - owner sign-in", f"""
<h1>Approve a device</h1><p>Sign in as the owner. Paste the hub's IRIS_TOKEN (it stays in this browser
session for 15 minutes and is never stored).</p>{err}
<form method=post action="/oauth/device/login" autocomplete=off>
<input type=hidden name=user_code value="{escape(user_code)}">
<label for=t>Owner token</label><input id=t type=password name=token required autofocus>
<div class=row><button class=ok type=submit>Sign in</button></div></form>""")


def enter_code_page(csrf: str, user_code: str = "", error: str = "") -> str:
    err = f"<p class=err>{escape(error)}</p>" if error else ""
    return _page("IRIS - enter device code", f"""
<h1>Approve a device</h1><p>Enter the code shown on the device that wants access.</p>{err}
<form method=get action="/oauth/device" autocomplete=off>
<label for=c>Device code</label>
<input id=c type=text name=user_code value="{escape(user_code)}" maxlength=12 placeholder="XXXX-XXXX" required autofocus>
<div class=row><button class=ok type=submit>Continue</button></div></form>""")


def confirm_page(csrf: str, req: dict, notice: str = "") -> str:
    created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(req["created"]))
    mins = max(0, int((req["expires_at"] - time.time()) // 60))
    admin = "admin" in str(req.get("scope") or "").split()
    note = f"<p class=err>{escape(notice)}</p>" if notice else ""
    warn = confirm = ""
    if admin:
        # SA-AUTH-09: a friendly device name must never be enough to hand out an administrator grant
        warn = ("<div class=warn><strong>ADMINISTRATOR ACCESS</strong><br>This device asks to change every setting and "
                "approve other devices. The name it chose is not verified. Approve only a device you set up yourself "
                "a moment ago.</div>")
        confirm = ("<label for=ca>To approve administrator access type ADMIN</label>"
                   "<input id=ca type=text name=confirm_admin autocomplete=off placeholder=ADMIN>")
    return _page("IRIS - approve device", f"""
<h1>New device wants access</h1>{note}
<p>Only approve if you started this request and the code below matches the device's screen.</p>{warn}
<div class=code>{escape(req['user_code'])}</div>
<dl><dt>Device</dt><dd>{escape(req['device_name'])}</dd><dt>Type</dt><dd>{escape(req['kind'])}</dd>
<dt>Access</dt><dd><b>{escape(req['scope'].upper() if admin else req['scope'])}</b></dd><dt>From</dt><dd>{escape(str(req['ip'] or 'unknown'))}</dd>
<dt>Requested</dt><dd>{escape(created)} (expires in ~{mins} min)</dd></dl>
<form method=post action="/oauth/device/decision">
<input type=hidden name=csrf value="{escape(csrf)}"><input type=hidden name=user_code value="{escape(req['user_code'])}">{confirm}
<div class=row><button class=ok name=action value=approve type=submit>Approve</button>
<button class=no name=action value=deny type=submit>Deny</button></div></form>""")


def result_page(approved: bool, name: str) -> str:
    verdict = "<span class=good>Approved.</span> The device will connect in a few seconds." if approved else "Denied."
    return _page("IRIS - done", f"<h1>{verdict}</h1><p>{escape(name)}</p><p>You can close this tab.</p>")


def error_page(message: str) -> str:
    return _page("IRIS - error", f"<h1 class=err>Cannot continue</h1><p>{escape(message)}</p>")
