#!/usr/bin/env python3
"""
Telemt Manager UI — FastAPI web service.
Talks to Telemt Control API via httpx.

User lifecycle:
  create user  -> POST /v1/users, then PATCH /v1/config to add a profile,
                  then poll reload status.
  delete user  -> PATCH /v1/config to remove the profile first, then
                  DELETE /v1/users/{username}, then poll reload status.

TELEMT_WEB_HOST is optional. If empty, the host is taken from the first
configured web.vhosts entry. If still unknown, /api/users/{username}/link
returns a hint asking the operator to set TELEMT_WEB_HOST.
"""

import os
import re
import time

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

TELEMT_URL = os.environ.get("TELEMT_URL", "http://telemt:19091").rstrip("/")
# Sent verbatim as the Authorization header; no automatic "Bearer " prefix.
AUTH_HEADER = os.environ.get("TELEMT_AUTH", "")
# Optional. Empty means: resolve from the first web.vhosts entry.
WEB_HOST = os.environ.get("TELEMT_WEB_HOST", "")
WEB_BASE_PATH = os.environ.get("TELEMT_WEB_BASE_PATH", "")
SECRET_MODE = os.environ.get("TELEMT_SECRET_MODE", "dd")

DEFAULT_MAX_SESSIONS = 8
DEFAULT_MAX_STREAMS = 512
DEFAULT_MAX_STREAMS_PER_SESSION = 64

RELOAD_POLL_INTERVAL = 0.5
RELOAD_POLL_LIMIT = 30

app = FastAPI(title="Telemt Manager")


# ------------------------- helpers -------------------------

def fmt_bytes(n):
    if n is None:
        return "unlimited"
    value = float(n)
    if value < 1024:
        return f"{n} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024.0
        if value < 1024:
            return f"{value:.2f} {unit}"
    return f"{value:.2f} PiB"


def api(method: str, path: str, **kwargs):
    headers = {"Authorization": AUTH_HEADER}
    headers.update(kwargs.pop("headers", {}))
    try:
        with httpx.Client(base_url=TELEMT_URL, timeout=15.0) as c:
            r = c.request(method, path, headers=headers, **kwargs)
    except httpx.ConnectError as e:
        raise HTTPException(502, f"Cannot reach Telemt API: {e}")
    if r.status_code == 404:
        raise HTTPException(404, f"Not found: {path}")
    if r.status_code == 403:
        raise HTTPException(403, "Forbidden — check read_only in [server.api]")
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.text)
    return r.json()


def _resolve_web_host() -> str:
    if WEB_HOST:
        return WEB_HOST
    try:
        cfg = api("GET", "/v1/config")["data"]
        vhosts = cfg.get("web", {}).get("vhosts") or []
        if vhosts:
            host = vhosts[0].get("host") or ""
            if host:
                return host
            hosts = vhosts[0].get("hosts") or []
            if hosts:
                return hosts[0]
    except HTTPException:
        pass
    return ""


def _resolve_base_path() -> str:
    if WEB_BASE_PATH:
        return WEB_BASE_PATH
    try:
        cfg = api("GET", "/v1/config")["data"]
        vhosts = cfg.get("web", {}).get("vhosts") or []
        if vhosts:
            return vhosts[0].get("base_path", "") or ""
    except HTTPException:
        pass
    return ""


def extract_plain_secret(links: dict) -> str | None:
    for url in links.get("classic", []):
        m = re.search(r"secret=([0-9a-fA-F]{32})", url)
        if m:
            return m.group(1).lower()
    for url in links.get("secure", []):
        m = re.search(r"secret=dd([0-9a-fA-F]{32})", url)
        if m:
            return m.group(1).lower()
    for url in links.get("tls", []):
        m = re.search(r"secret=ee([0-9a-fA-F]{32})", url)
        if m:
            return m.group(1).lower()
    return None


def build_web_link(secret_hex: str, host: str, base_path: str) -> str:
    if base_path:
        import base64
        server = f"{host}/{base_path}".replace("/", "%2F")
        client_secret = (
            b"\xdd" + bytes.fromhex(secret_hex)
            if SECRET_MODE == "dd"
            else bytes.fromhex(secret_hex)
        )
        raw = b"\x70" + client_secret
        secret_param = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    else:
        server = host
        secret_param = (
            "dd" + secret_hex if SECRET_MODE == "dd" else secret_hex
        )
    return f"tg://webproxy?server={server}&secret={secret_param}"


def _poll_reload(reload_id: str) -> dict:
    deadline = time.time() + RELOAD_POLL_LIMIT
    while time.time() < deadline:
        st = api("GET", f"/v1/system/reload/{reload_id}")["data"]
        state = st.get("state")
        if state in ("succeeded", "failed", "rolled_back"):
            return st
        time.sleep(RELOAD_POLL_INTERVAL)
    raise HTTPException(504, f"Reload {reload_id} did not finish in time")


def _patch_config_with_reload(new_vhosts: list) -> dict:
    r = api(
        "PATCH",
        "/v1/config",
        params={"reload": "instant"},
        json={"web": {"vhosts": new_vhosts}},
    )
    reload_id = r["data"]["reload"]["reload_id"]
    return _poll_reload(reload_id)


def _current_vhosts() -> list:
    cfg = api("GET", "/v1/config")["data"]
    return cfg["web"]["vhosts"]


def _add_profile_to_vhosts(vhosts: list, username: str) -> list:
    if not vhosts:
        raise HTTPException(500, "No web.vhosts configured")
    first = vhosts[0]
    profiles = first.setdefault("profiles", [])
    if any(p.get("user") == username for p in profiles):
        return vhosts
    profiles.append({
        "user": username,
        "secret_mode": SECRET_MODE,
        "max_sessions": DEFAULT_MAX_SESSIONS,
        "max_streams": DEFAULT_MAX_STREAMS,
        "max_streams_per_session": DEFAULT_MAX_STREAMS_PER_SESSION,
    })
    return vhosts


def _remove_profile_from_vhosts(vhosts: list, username: str) -> list:
    for vh in vhosts:
        profiles = vh.get("profiles")
        if profiles:
            vh["profiles"] = [p for p in profiles if p.get("user") != username]
    return vhosts


# ------------------------- HTML UI -------------------------

HTML_PAGE = """
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Telemt Manager</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 2rem; background:#f7f7f8; }
    h1 { margin-bottom: 1rem; }
    .toolbar { display:flex; align-items:center; gap:1rem; margin-bottom:1rem; }
    table { border-collapse: collapse; width: 100%; background:#fff; }
    th, td { padding: .5rem .75rem; border-bottom: 1px solid #e5e5e5; text-align:left; }
    th { background:#fafafa; }
    button { padding:.4rem .8rem; margin:.2rem; cursor:pointer; }
    .bar { height: 10px; background:#ddd; border-radius:4px; overflow:hidden; }
    .bar > span { display:block; height:100%; background:#4caf50; }
    .msg { margin:1rem 0; color:#333; }
    .muted { color:#888; font-size:.9rem; }
  </style>
</head>
<body>
<h1>Telemt Manager</h1>

<div class="toolbar">
  <button onclick="loadUsers()">Refresh</button>
  <label>
    <input type="checkbox" id="autoRefresh" onchange="toggleAutoRefresh()">
    Auto-refresh every
    <select id="refreshInterval" onchange="toggleAutoRefresh()">
      <option value="5">5s</option>
      <option value="10" selected>10s</option>
      <option value="30">30s</option>
      <option value="60">60s</option>
    </select>
  </label>
  <span class="muted" id="lastRefresh"></span>
</div>

<div id="msg" class="msg"></div>

<table>
  <thead>
    <tr><th>Username</th><th>Enabled</th><th>Traffic</th><th>Quota</th>
        <th>Connections</th><th>IPs</th><th>Actions</th></tr>
  </thead>
  <tbody id="users"></tbody>
</table>

<h2>Create User</h2>
<form id="createForm">
  <input id="newName" placeholder="username" required>
  <input id="newQuota" type="number" placeholder="quota GiB (optional)">
  <button type="submit">Create</button>
</form>

<script>
let autoTimer = null;

async function loadUsers() {
  const r = await fetch('/api/users');
  let data;
  try { data = await r.json(); } catch (e) { setMsg('Bad response'); return; }
  if (!Array.isArray(data)) {
    setMsg('Error: ' + (data.detail || JSON.stringify(data)));
    return;
  }
  const tb = document.getElementById('users');
  tb.innerHTML = '';
  for (const u of data) {
    const quota = u.data_quota_bytes;
    const total = u.total_octets || 0;
    const pct = quota ? Math.min(100, total / quota * 100) : null;
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${u.username}</td>
      <td>${u.enabled ? '✅' : '❌'}</td>
      <td>${fmt(total)}</td>
      <td>${quota ? fmt(quota) : 'unlimited'}
          ${pct !== null ? `<div class="bar"><span style="width:${pct}%"></span></div>` : ''}</td>
      <td>${u.current_connections ?? 0}</td>
      <td>${u.active_unique_ips ?? 0}</td>
      <td>
        <button onclick="toggle('${u.username}', ${u.enabled})">${u.enabled ? 'Disable' : 'Enable'}</button>
        <button onclick="resetQuota('${u.username}')">Reset quota</button>
        <button onclick="showLink('${u.username}')">Get link</button>
        <button onclick="deleteUser('${u.username}')">Delete</button>
      </td>`;
    tb.appendChild(tr);
  }
  document.getElementById('lastRefresh').textContent =
    'Last refresh: ' + new Date().toLocaleTimeString();
}

function toggleAutoRefresh() {
  if (autoTimer) { clearInterval(autoTimer); autoTimer = null; }
  const enabled = document.getElementById('autoRefresh').checked;
  if (enabled) {
    const secs = Number(document.getElementById('refreshInterval').value);
    autoTimer = setInterval(loadUsers, secs * 1000);
  }
}

function fmt(n) {
  if (n === null || n === undefined) return 'unlimited';
  const units = ['B','KiB','MiB','GiB','TiB'];
  let i = 0; let v = Number(n);
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return v.toFixed(i ? 2 : 0) + ' ' + units[i];
}

async function toggle(name, enabled) {
  const action = enabled ? 'disable' : 'enable';
  await fetch(`/api/users/${encodeURIComponent(name)}/${action}`, {method:'POST'});
  setMsg(`${action}d ${name}`);
  loadUsers();
}

async function resetQuota(name) {
  await fetch(`/api/users/${encodeURIComponent(name)}/reset-quota`, {method:'POST'});
  setMsg(`Quota reset for ${name}`);
  loadUsers();
}

async function showLink(name) {
  const r = await fetch(`/api/users/${encodeURIComponent(name)}/link`);
  const data = await r.json();
  if (data.link) {
    prompt('WEB link for ' + name, data.link);
  } else {
    setMsg('No link: ' + JSON.stringify(data));
  }
}

async function deleteUser(name) {
  if (!confirm(`Delete ${name}? This will also remove its WEB profile.`)) return;
  const r = await fetch(`/api/users/${encodeURIComponent(name)}`, {method:'DELETE'});
  const data = await r.json();
  setMsg(data.message || JSON.stringify(data));
  loadUsers();
}

function setMsg(m) { document.getElementById('msg').textContent = m; }

document.getElementById('createForm').addEventListener('submit', async e => {
  e.preventDefault();
  const name = document.getElementById('newName').value.trim();
  const quota = document.getElementById('newQuota').value;
  const r = await fetch('/api/users', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username:name, quota_gb: quota ? Number(quota) : null})
  });
  const data = await r.json();
  setMsg(data.message || JSON.stringify(data));
  document.getElementById('newName').value = '';
  document.getElementById('newQuota').value = '';
  loadUsers();
});

loadUsers();
</script>
</body>
</html>
"""

# ------------------------- routes -------------------------

@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_PAGE


@app.get("/api/users")
def list_users():
    data = api("GET", "/v1/users")["data"]
    return JSONResponse([
        {
            "username": u["username"],
            "enabled": u.get("enabled", True),
            "total_octets": u.get("total_octets"),
            "data_quota_bytes": u.get("data_quota_bytes"),
            "current_connections": u.get("current_connections"),
            "active_unique_ips": u.get("active_unique_ips"),
        }
        for u in data
    ])


@app.post("/api/users")
async def create_user(req: Request):
    body = await req.json()
    username = body.get("username")
    quota_gb = body.get("quota_gb")
    payload = {"username": username}
    if quota_gb:
        payload["data_quota_bytes"] = int(quota_gb * 1024**3)

    try:
        d = api("POST", "/v1/users", json=payload)["data"]
        secret = d.get("secret")
    except HTTPException as e:
        return JSONResponse({"message": e.detail}, status_code=e.status_code)

    try:
        vhosts = _current_vhosts()
        vhosts = _add_profile_to_vhosts(vhosts, username)
        try:
            st = _patch_config_with_reload(vhosts)
            if st.get("state") != "succeeded":
                return JSONResponse(
                    {"message": f"User created, profile reload state: {st.get('state')}"},
                    status_code=202,
                )
        except HTTPException as e:
            if e.status_code == 504:
                # Reload still running in background; profile already written
                return JSONResponse(
                    {"message": f"User {username} created, profile added, reload still in progress"},
                    status_code=202,
                )
            raise
    except HTTPException as e:
        return JSONResponse(
            {"message": f"User created, but failed to add WEB profile: {e.detail}"},
            status_code=500,
        )

    return {"message": f"Created {username} and added WEB profile", "secret": secret}


@app.post("/api/users/{username}/disable")
def disable_user(username: str):
    api("POST", f"/v1/users/{username}/disable")
    return {"message": f"Disabled {username}"}


@app.post("/api/users/{username}/enable")
def enable_user(username: str):
    api("POST", f"/v1/users/{username}/enable")
    return {"message": f"Enabled {username}"}


@app.post("/api/users/{username}/reset-quota")
def reset_quota(username: str):
    api("POST", f"/v1/users/{username}/reset-quota")
    return {"message": f"Quota reset for {username}"}


@app.get("/api/users/{username}/link")
def get_link(username: str):
    host = _resolve_web_host()
    if not host:
        raise HTTPException(
            503,
            "TELEMT_WEB_HOST is empty and no web.vhosts host could be resolved. "
            "Set TELEMT_WEB_HOST or add a web.vhosts entry.",
        )
    base_path = _resolve_base_path()

    u = api("GET", f"/v1/users/{username}")["data"]
    secret = extract_plain_secret(u.get("links", {}))
    if not secret:
        raise HTTPException(404, "Cannot recover secret from native links")
    return {"link": build_web_link(secret, host, base_path)}


@app.delete("/api/users/{username}")
def delete_user(username: str):
    try:
        vhosts = _current_vhosts()
        vhosts = _remove_profile_from_vhosts(vhosts, username)
        try:
            st = _patch_config_with_reload(vhosts)
            if st.get("state") != "succeeded":
                # Reload reached a non-success terminal state
                return JSONResponse(
                    {"message": f"Profile removal reload state: {st.get('state')}"},
                    status_code=202,
                )
        except HTTPException as e:
            if e.status_code == 504:
                # Reload still running in background; profile removal already written
                return JSONResponse(
                    {"message": f"Profile for {username} removed, reload still in progress"},
                    status_code=202,
                )
            raise
    except HTTPException as e:
        return JSONResponse(
            {"message": f"Failed to remove WEB profile: {e.detail}"},
            status_code=500,
        )

    api("DELETE", f"/v1/users/{username}")
    return {"message": f"Deleted {username} and removed its WEB profile"}