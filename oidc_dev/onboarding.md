# Swingmusic Onboarding — OIDC Implementation Guide

This document is a practical onboarding guide for anyone implementing OIDC in Swingmusic. It covers what the server does, how it is structured, where to find the relevant code, and exactly what you need to change.

---

## What Swingmusic Does

Swingmusic is a self-hosted music streaming server. It:

- Scans local directories for audio files and extracts metadata
- Stores metadata in a SQLite database via SQLAlchemy
- Loads all tracks, albums, and artists into in-memory stores at startup (fast reads, no per-request DB queries for library browsing)
- Serves a Vue.js SPA (single-page app) as the web client alongside a REST API
- Supports multiple users with role-based access (`admin`, `user`, `curator`, `guest`)
- Authenticates users with JWT tokens (stored in cookies or `Authorization` header)

---

## How to Run Locally

```bash
# Install in editable mode (from repo root)
pip install -e .

# Run with defaults (0.0.0.0:1970)
python -m swingmusic

# Common options
python -m swingmusic --host 127.0.0.1 --port 1970 --debug
python -m swingmusic --config /path/to/config/dir   # custom config dir
python -m swingmusic --client /path/to/webclient     # custom web UI folder
python -m swingmusic --password-reset               # reset admin password
```

The first run creates `~/.config/swingmusic/` (or platform equivalent) containing:

- `config.json` — all settings
- `swingmusic.db` — SQLite database
- `client/` — web UI static files (extracted from bundled `client.zip`)

Default credentials: `admin` / `admin`.

---

## Repository Layout

```
src/swingmusic/
├── __main__.py          # CLI entrypoint: parses args, calls start_swingmusic()
├── start_swingmusic.py  # Startup orchestration: setup → build app → load memory
├── app_builder.py       # Flask/OpenAPI app factory; JWT config; auth middleware
├── config.py            # UserConfig singleton — JSON-backed settings object
├── settings.py          # Path resolution, Singleton metaclass, asset downloads
│
├── api/                 # All REST endpoints (flask-openapi3 APIBlueprints)
│   ├── __init__.py      # Imports/re-exports all blueprints
│   ├── auth.py          # ← Primary auth code: login, logout, user CRUD
│   ├── settings.py      # /notsettings/* — server config API
│   └── ...              # album, artist, stream, search, etc.
│
├── db/
│   ├── engine.py        # DbEngine: SQLAlchemy engine + session manager
│   ├── __init__.py      # Base ORM class with shared CRUD helpers
│   ├── userdata.py      # UserTable, PluginTable, and other user-scoped tables
│   └── utils.py         # Row → dataclass converters
│
├── models/
│   └── user.py          # User dataclass (id, username, password, roles, extra)
│
├── setup/
│   ├── __init__.py      # run_setup() and load_into_mem()
│   └── sqlite.py        # Creates DB tables, inserts default admin user
│
├── store/               # In-memory stores (TrackStore, AlbumStore, ArtistStore, FolderStore)
├── lib/                 # Business logic: scanning, indexing, tagging, search
├── migrations/          # Simple migration system applied at startup
├── utils/
│   └── auth.py          # hash_password(), check_password(), get_current_userid()
└── plugins/             # LastFM, lyrics, mixes
```

---

## Startup Sequence

```
python -m swingmusic
  └─ __main__.run()
       └─ start_swingmusic(host, port)
            ├─ config_mimetypes()
            ├─ run_setup()                      # config file, serverId UUID, SQLite tables, migrations
            ├─ app_builder.build()              # create Flask app, attach JWT + middleware
            ├─ load_into_mem()                  # bulk-load tracks/albums/artists into memory stores
            └─ run_swingmusic() [background]    # register plugins, start cron jobs
```

The WSGI server (`waitress` on Windows, `bjoern` on Linux if available, otherwise Flask dev server) is started inside `start_swingmusic` after `app_builder.build()`.

---

## Current Auth System (username + password)

### How it works

Every request passes through a `@app.before_request` hook in `app_builder.py`:

```python
@app.before_request
def verify_auth():
    if check_auth_need():   # public routes bypass JWT check
        return
    verify_jwt_in_request() # raises 401 if token invalid/missing
```

Public routes (no token required):

```python
{"/auth/login", "/auth/users", "/auth/pair", "/auth/logout", "/auth/refresh", "/docs"}
# plus all static file extensions (.js, .css, .webp, .jpg, etc.)
```

### Login flow

```
POST /auth/login  { "username": "...", "password": "..." }
  └─ UserTable.get_by_username()
  └─ check_password()         # PBKDF2-SHA256; serverId UUID is the salt
  └─ create_access_token()    # JWT identity = user dict (minus password)
  └─ create_refresh_token()
  └─ set_access_cookies()     # sets HttpOnly cookie + returns token in body
```

### JWT identity / current_user

The JWT `sub` claim stores the full user dict:
`{"id": 1, "username": "admin", "roles": ["admin"], "image": null, "extra": {}}`

`flask-jwt-extended`'s `user_lookup_loader` re-hydrates `current_user` from DB on each request (keyed by `id`).

In any route handler, `current_user` is the live user dict from the database.

### Key files for auth

| File | Why You Care |
|---|---|
| `src/swingmusic/api/auth.py` | All `/auth/*` endpoints — login, logout, refresh, user CRUD |
| `src/swingmusic/app_builder.py` | `check_auth_need()`, JWT config, `verify_auth` hook, `user_lookup_loader` |
| `src/swingmusic/db/userdata.py` | `UserTable` ORM — `get_by_username`, `get_by_id`, `insert_one`, `update_one` |
| `src/swingmusic/models/user.py` | `User` dataclass — `todict()` strips password before JWT encoding |
| `src/swingmusic/utils/auth.py` | `hash_password()`, `check_password()`, `get_current_userid()` |
| `src/swingmusic/config.py` | `UserConfig.serverId` — the PBKDF2 salt and JWT secret |
| `src/swingmusic/setup/sqlite.py` | Inserts the default `admin`/`admin` user on first run |

---

## Data Flow for a Protected API Request

```
Client
  │  GET /album/get?id=xyz
  │  Cookie: access_token_cookie=<JWT>
  ▼
Flask before_request: verify_auth()
  └─ check_auth_need() → False (not a public path)
  └─ verify_jwt_in_request()  → decodes JWT, calls user_lookup_loader
  └─ current_user is now populated
  ▼
Route handler (api/album.py)
  └─ reads from AlbumStore (in-memory) or queries DB
  ▼
Flask after_request: refresh_expiring_jwt()
  └─ if token expires within 7 days, reissues + sets new cookie
  ▼
Response → Client
```

---

## Where to Add OIDC

The minimal surface area for adding OIDC without breaking the existing login:

### 1. New API blueprint: `src/swingmusic/api/oidc.py`

Create a new `APIBlueprint` at `/auth/oidc` with these endpoints:

- `GET /auth/oidc/authorize` — redirect to the IdP authorization endpoint
- `GET /auth/oidc/callback` — receive the code, exchange for tokens, look up or provision user, issue Swingmusic JWT
- `GET /auth/oidc/config` — return OIDC enabled/disabled state and the IdP name (for the frontend)

Register it in `app_builder.load_endpoints()` and add it to `api/__init__.py`.

### 2. Settings additions: `src/swingmusic/config.py` (`UserConfig`)

Add fields to `UserConfig`:

```python
oidcEnabled: bool = False
oidcProviderUrl: str = ""       # OIDC discovery doc base URL
oidcClientId: str = ""
oidcClientSecret: str = ""      # store-only, never return via API
oidcAutoProvision: bool = True  # create local user on first OIDC login
```

These are persisted automatically to `config.json` by `UserConfig.__setattr__`.

### 3. User model: `src/swingmusic/models/user.py` + `src/swingmusic/db/userdata.py`

Add an `oidc_sub` (subject identifier) to the `User` dataclass and `UserTable`:

```python
# UserTable column
oidc_sub: Mapped[str] = mapped_column(String(), nullable=True, index=True)
```

Add a lookup method:

```python
@classmethod
def get_by_oidc_sub(cls, sub: str): ...
```

Write a migration in `src/swingmusic/migrations/` to add the column to existing installs.

### 4. Public routes: `src/swingmusic/app_builder.py`

Add the two OIDC callback/redirect URLs to the `urls` set in `check_auth_need()`:

```python
urls = {
    ...,
    "/auth/oidc",       # covers /auth/oidc/authorize and /auth/oidc/callback
}
```

### 5. Token issuance (reuse existing helper)

The `create_new_token()` function in `api/auth.py` accepts any user dict and returns
`{"accesstoken": ..., "refreshtoken": ..., "maxage": ...}`. Call it from the OIDC
callback after resolving the local user — no other plumbing needed.

---

## Suggested OIDC Flow (Authorization Code + PKCE)

```
Browser
  │  GET /auth/oidc/authorize
  ▼
/auth/oidc/authorize handler
  ├─ fetch OIDC discovery doc from {oidcProviderUrl}/.well-known/openid-configuration
  ├─ generate code_verifier + code_challenge (PKCE)
  ├─ store code_verifier in server-side session (or signed cookie)
  └─ redirect → IdP /authorize?response_type=code&...

IdP authenticates user, redirects back to:
  GET /auth/oidc/callback?code=...&state=...

/auth/oidc/callback handler
  ├─ verify state
  ├─ exchange code + code_verifier for id_token + access_token (IdP /token endpoint)
  ├─ validate id_token (signature, iss, aud, exp)
  ├─ extract sub, email, preferred_username from id_token claims
  ├─ UserTable.get_by_oidc_sub(sub) → found? use it
  │     not found + oidcAutoProvision? create user, set oidc_sub
  │     not found + no provision? return 403
  ├─ create_new_token(user.todict())
  ├─ set_access_cookies()
  └─ redirect → /   (client SPA)
```

---

## Recommended Library

Use [`Authlib`](https://docs.authlib.org/en/latest/client/flask.html) — it handles PKCE, discovery, token validation, and JWT verification without manual implementation.

```
pip install authlib requests
```

```python
from authlib.integrations.flask_client import OAuth
oauth = OAuth()
oidc = oauth.register("oidc", ...)
```

Authlib's Flask integration stores the OAuth session in Flask's `session` object, which requires `app.secret_key` to be set (use `UserConfig().serverId` for this, same as the JWT secret).

---

## What Not to Break

- `POST /auth/login` must keep working — OIDC is an additional auth method, not a replacement.
- `current_user` is used across many route handlers — the OIDC callback must produce the same shape dict (via `user.todict()`).
- `UserConfig` is a `Singleton` — changes to it are written to `config.json` automatically. Do not re-instantiate it.
- In-memory stores are populated once at startup. OIDC-provisioned users need only a `UserTable` insert; no memory reload is required (user data comes from DB on each request via `user_lookup_loader`).

---

## Files to Read First

1. [src/swingmusic/api/auth.py](../src/swingmusic/api/auth.py) — existing auth endpoints (login, logout, user CRUD)
2. [src/swingmusic/app_builder.py](../src/swingmusic/app_builder.py) — Flask app factory, JWT setup, auth middleware
3. [src/swingmusic/db/userdata.py](../src/swingmusic/db/userdata.py) — `UserTable` ORM
4. [src/swingmusic/models/user.py](../src/swingmusic/models/user.py) — `User` dataclass
5. [src/swingmusic/config.py](../src/swingmusic/config.py) — `UserConfig` singleton
6. [src/swingmusic/setup/sqlite.py](../src/swingmusic/setup/sqlite.py) — table creation and default user
7. [src/swingmusic/migrations/base.py](../src/swingmusic/migrations/base.py) — migration base class (for adding `oidc_sub` column)
