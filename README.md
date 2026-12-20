# Telemt Manager

A lightweight web UI for managing users of a [Telemt](https://github.com/telemt/telemt) WEB proxy instance through its Control API.
It's intended for the cases when telemt is self-installed and is located behind a custom reverse proxy, and other panels like MTproxyL or MTProxyMax **can't manage it**.

<p align="left">
  <a href="ui.png">
    <img src="ui.png" alt="Telemt Manager UI" width="640">
  </a>
</p>

## Features

- List all users with traffic, quota, connection count, and active IP count
- Create users with optional traffic quota
- Enable / disable users
- Reset traffic counters
- Delete users (also removes the corresponding `[[web.vhosts.profiles]]` entry)
- Generate `tg://webproxy` links for users
- Manual refresh and auto-refresh (5s / 10s / 30s / 60s)

App is written using FastAPI for high performance.

## Architecture

```
Browser ──HTTPS──▶ Nginx (TLS) ──HTTP──▶ manager:8000 ──HTTP──▶ telemt:19091
```

- `manager` is a FastAPI service that calls the Telemt Control API via `httpx`.
- `telemt` is the Telemt container; the manager reaches it by service name on the Docker network.
- The manager UI is meant to be exposed through your own Nginx with TLS and authentication.

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `TELEMT_URL` | `http://telemt:19091` | Base URL of the Telemt Control API |
| `TELEMT_AUTH` | `""` | Value sent verbatim as the `Authorization` header. Must byte-match `[server.api].auth_header` in Telemt config. Do **not** add `Bearer ` unless it is literally part of `auth_header`. |
| `TELEMT_WEB_HOST` | `""` | Public host used in `tg://webproxy` links. If empty, resolved from the first `web.vhosts` entry. |
| `TELEMT_WEB_BASE_PATH` | `""` | Base path for WEB links. If empty, resolved from the first `web.vhosts` entry. |
| `TELEMT_SECRET_MODE` | `dd` | Secret mode used when building WEB links (`dd` or `plain`). |

## Docker images
Ready docker images can be taken from [GitHub](https://hub.docker.com/repository/docker/alexishw/telemt-manager/general)

## Docker Compose Example

```yaml
services:
  telemt:
    image: ghcr.io/telemt/telemt:3.5.17
    container_name: telemt
    restart: unless-stopped
    networks: [telemt]
    ports:
      - "443:443"
      - "127.0.0.1:19091:19091"
    volumes:
      - ./config:/etc/telemt:rw
    # ... other telemt settings ...

  manager:
    image: alexishw/telemt-manager:master
    container_name: telemt-manager
    restart: unless-stopped
    networks: [telemt]
    ports:
      - "127.0.0.1:8000:8000"
    environment:
      TELEMT_URL: "http://telemt:19091"
      TELEMT_AUTH: "your-actual-token"
    depends_on:
      telemt:
        condition: service_healthy

networks:
  telemt:
    name: telemt
    driver: bridge
```

## Nginx Integration

Expose the UI through your existing Nginx with TLS and basic auth:

```nginx
server {
    listen 443 ssl;
    http2 on;
    server_name manager.example.com;

    ssl_certificate     /etc/letsencrypt/live/manager.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/manager.example.com/privkey.pem;

    auth_basic "Telemt Manager";
    auth_basic_user_file /etc/nginx/.htpasswd-manager;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
    }
}
```

## Telemt Configuration Requirements

In your Telemt `config.toml`:

```toml
[server.api]
enabled = true
listen = "0.0.0.0:19091"
whitelist = ["127.0.0.1/32", "172.21.0.0/24", "::1/128"]
auth_header = "your-actual-token"
read_only = false
```

Important notes:

- `read_only = false` is required for user creation, deletion, quota reset, enable/disable.
- The config directory must be writable by the Telemt container user (`65532:65532` for the official image). Run:
  ```bash
  chown -R 65532:65532 /path/to/telemt-config
  ```
- `whitelist` must include the manager container's network (e.g. `172.21.0.0/24`) and `127.0.0.1/32`.

> [!WARNING]
> `PATCH /v1/config?reload=instant` returns 202 Accepted, which only means "the operation has been accepted," not that "activation > is complete". After accepting, Telemt needs to go through `preparing` → `activating` → `succeeded`, and this process is asynchronous.\
> That's why add/delete operations can take **tens of seconds**.

## HTTP API

The manager exposes the following endpoints. All responses are JSON unless noted.

### `GET /`

Returns the HTML UI.

### `GET /api/users`

List all users.

Response:

```json
[
  {
    "username": "web-user",
    "enabled": true,
    "total_octets": 12345678,
    "data_quota_bytes": null,
    "current_connections": 0,
    "active_unique_ips": 0
  }
]
```

### `POST /api/users`

Create a user and add a `[[web.vhosts.profiles]]` entry to the first configured vhost.

Request body:

```json
{
  "username": "alice",
  "quota_gb": 100
}
```

`quota_gb` is optional. `null` or omitted means unlimited.

Response:

```json
{
  "message": "Created alice and added WEB profile",
  "secret": "0123456789abcdef0123456789abcdef"
}
```

Status codes:

| Code | Meaning |
|---|---|
| 200 | Created and profile added, reload succeeded |
| 202 | Created, profile written, reload still in progress |
| 500 | Creation or profile patch failed |

### `POST /api/users/{username}/disable`

Disable a user. Active sessions are cancelled immediately.

Response: `{"message": "Disabled <username>"}`

### `POST /api/users/{username}/enable`

Re-enable a disabled user.

Response: `{"message": "Enabled <username>"}`

### `POST /api/users/{username}/reset-quota`

Reset the user's traffic counter to zero.

Response: `{"message": "Quota reset for <username>"}`

### `GET /api/users/{username}/link`

Build and return a `tg://webproxy` link for the user.

The secret is recovered from the native `tg://proxy` links returned by `GET /v1/users/{username}`:

- `classic` → `secret=<32-hex>`
- `secure` → `secret=dd<32-hex>` → strip `dd`
- `tls` → `secret=ee<32-hex><sni-hex>` → strip `ee`, take first 32

Response:

```json
{
  "link": "tg://webproxy?server=example.com&secret=dd0123456789abcdef0123456789abcdef"
}
```

Status codes:

| Code | Meaning |
|---|---|
| 200 | Link returned |
| 404 | Secret could not be recovered from native links |
| 503 | `TELEMT_WEB_HOST` empty and no `web.vhosts` host could be resolved |

### `DELETE /api/users/{username}`

Remove the user's `[[web.vhosts.profiles]]` entry, then delete the access user.

Response:

```json
{
  "message": "Deleted alice and removed its WEB profile"
}
```

Status codes:

| Code | Meaning |
|---|---|
| 200 | Profile removed and user deleted |
| 202 | Profile removed, reload still in progress; user deletion was still attempted |
| 500 | Profile removal failed |

## Telemt API Calls Made by the Manager

| Manager action | Telemt API call |
|---|---|
| List users | `GET /v1/users` |
| Create user | `POST /v1/users` |
| Add WEB profile | `GET /v1/config` → `PATCH /v1/config?reload=instant` |
| Remove WEB profile | `GET /v1/config` → `PATCH /v1/config?reload=instant` |
| Poll reload | `GET /v1/system/reload/{reload_id}` |
| Disable user | `POST /v1/users/{username}/disable` |
| Enable user | `POST /v1/users/{username}/enable` |
| Reset quota | `POST /v1/users/{username}/reset-quota` |
| Delete user | `DELETE /v1/users/{username}` |
| Get user details | `GET /v1/users/{username}` |

## Notes and Limitations

- Telemt 3.5.17 does not implement `GET /v1/users/{username}/links`; the manager constructs `tg://webproxy` links locally from the secret in native links.
- `PATCH /v1/config` replaces the `web.vhosts` array wholesale. The manager always reads the current vhosts, appends or removes one profile, and sends the full array back.
- `reload=instant` is used so user operations complete quickly. Old sessions belonging to the previous generation are cancelled immediately.
- Polling timeout (`RELOAD_POLL_LIMIT`) is 30 seconds. If the reload does not finish in time, the API returns 202 with a "reload still in progress" message instead of failing.
- The manager does not authenticate users. Put it behind Nginx with TLS and basic auth or another auth layer.
