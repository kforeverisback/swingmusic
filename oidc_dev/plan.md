# OIDC Implementation Plan — Swingmusic

**Goal**: Add OpenID Connect as a second login method, fully backward-compatible with the existing username/password flow. Users without OIDC configured see no change.

**Frontend repo**: `swingmx/webclient` (separate — must be forked and rebuilt)
**Backend repo**: `swingmx/swingmusic` (this repo)

---

## Overview

```
Phase 1  Backend: Config + dependency
Phase 2  Backend: OIDC API blueprint (endpoints)
Phase 3  Backend: Wire into app (auth guard, blueprint registration, secret_key)
Phase 4  Backend: Expose OIDC state in /auth/users response
Phase 5  Frontend: Add OIDC button to AuthLogin.vue + config paths
Phase 6  Testing + hardening
Phase 7  (Optional) Admin Settings UI for OIDC config
```

OIDC is disabled by default. Existing login is unchanged. No database migrations required.

---

## Phase 1 — Backend: Config & Dependency

### 1.1 Add `authlib` dependency

**File**: `pyproject.toml`

```toml
dependencies = [
    ...
    "authlib>=1.3.0",
]
```

Also add to `requirements.txt`:
```
authlib>=1.3.0
```

### 1.2 Add OIDC fields to `UserConfig`

**File**: `src/swingmusic/config.py`

Add these fields to the `UserConfig` dataclass (after existing fields, before `__post_init__`):

```python
# OIDC / SSO
oidcEnabled: bool = False
oidcProviderName: str = ""          # Display name shown on the login button e.g. "Authentik"
oidcDiscoveryUrl: str = ""          # Base URL of the OIDC provider; discovery doc is at {url}/.well-known/openid-configuration
oidcClientId: str = ""
oidcClientSecret: str = ""          # Never return this via API
oidcAutoProvision: bool = True      # Create a local user on first SSO login
oidcDefaultRoles: list = field(default_factory=lambda: ["user"])  # Roles assigned to auto-provisioned users
```

**Why these fields**: `oidcDiscoveryUrl` is all Authlib needs to find the token and JWKS endpoints. `oidcAutoProvision` controls whether new IdP users get a local account automatically.

### 1.3 Strip `oidcClientSecret` from all API responses

**File**: `src/swingmusic/api/settings.py` — inside `get_all_settings()`, after building the `config` dict:

```python
# Never expose the OIDC client secret
config.pop("oidcClientSecret", None)
```

---

## Phase 2 — Backend: OIDC API Blueprint

**New file**: `src/swingmusic/api/oidc.py`

This module registers a new `APIBlueprint` at `/auth/oidc` with three public endpoints.

### Full implementation

```python
import secrets
from flask import redirect, request, session, url_for
from flask_jwt_extended import set_access_cookies
from flask import jsonify
from flask_openapi3 import APIBlueprint, Tag
from authlib.integrations.flask_client import OAuth

from swingmusic.api.auth import create_new_token
from swingmusic.config import UserConfig
from swingmusic.db.userdata import UserTable
from swingmusic.store.homepage import HomepageStore

bp_tag = Tag(name="OIDC", description="OpenID Connect SSO")
api = APIBlueprint("oidc", __name__, url_prefix="/auth/oidc", abp_tags=[bp_tag])

oauth = OAuth()
_oidc_client = None


def get_oidc_client(app):
    """
    Lazily initialise (or re-initialise) the Authlib OIDC client.
    Called once per app context so config changes take effect without restart.
    """
    global _oidc_client
    config = UserConfig()

    if not config.oidcEnabled:
        return None

    # Re-register any time this is called (safe; overwrite=True)
    oauth.init_app(app)
    _oidc_client = oauth.register(
        name="oidc",
        client_id=config.oidcClientId,
        client_secret=config.oidcClientSecret,
        server_metadata_url=config.oidcDiscoveryUrl.rstrip("/") + "/.well-known/openid-configuration",
        client_kwargs={
            "scope": "openid email profile",
            "code_challenge_method": "S256",   # enables PKCE automatically
        },
        overwrite=True,
    )
    return _oidc_client


@api.get("/config")
def oidc_config():
    """
    Return OIDC configuration visible to unauthenticated clients.
    Used by the login page to decide whether to show the SSO button.
    """
    config = UserConfig()
    return {
        "enabled": config.oidcEnabled,
        "providerName": config.oidcProviderName,
        "authorizeUrl": "/auth/oidc/authorize" if config.oidcEnabled else None,
    }


@api.get("/authorize")
def authorize():
    """
    Redirect the browser to the OIDC provider's authorization endpoint.
    """
    from flask import current_app
    client = get_oidc_client(current_app._get_current_object())

    if client is None:
        return {"msg": "OIDC is not enabled"}, 400

    # Build the absolute callback URL
    redirect_uri = request.host_url.rstrip("/") + "/auth/oidc/callback"
    return client.authorize_redirect(redirect_uri)


@api.get("/callback")
def callback():
    """
    Handle the authorization code callback from the OIDC provider.
    Exchange the code for tokens, validate the id_token, look up or provision
    the user, and issue a Swingmusic JWT.
    """
    from flask import current_app
    client = get_oidc_client(current_app._get_current_object())

    if client is None:
        return {"msg": "OIDC is not enabled"}, 400

    # Exchange code for tokens; Authlib validates id_token automatically
    # (iss, aud, exp, nonce, signature against IdP JWKS)
    try:
        token = client.authorize_access_token()
    except Exception as e:
        return {"msg": f"OIDC callback failed: {str(e)}"}, 400

    userinfo = token.get("userinfo") or client.userinfo()

    sub = userinfo.get("sub")
    if not sub:
        return {"msg": "No subject claim in id_token"}, 400

    # SECURITY: prefer 'sub' over email for linking; never trust unverified email
    user = UserTable.get_by_oidc_sub(sub)

    if user is None:
        config = UserConfig()

        if not config.oidcAutoProvision:
            return {"msg": "No local account found for this identity. Contact the administrator."}, 403

        # Derive username from claims: preferred_username > email local-part > sub
        username = (
            userinfo.get("preferred_username")
            or (userinfo.get("email", "").split("@")[0])
            or sub[:20]
        )

        # Ensure username is unique by appending a suffix if needed
        base = username
        suffix = 1
        while UserTable.get_by_username(username):
            username = f"{base}_{suffix}"
            suffix += 1

        new_user = {
            "username": username,
            "password": "",           # no password; OIDC-only users cannot use password login
            "roles": config.oidcDefaultRoles,
            "extra": {"oidc_sub": sub},
        }
        UserTable.insert_one(new_user)
        user = UserTable.get_by_username(username)

        if user:
            HomepageStore.entries["recently_played"].add_new_user(user.id)

    else:
        # Update oidc_sub in extra in case it changed (shouldn't, but be defensive)
        extra = dict(user.extra or {})
        if extra.get("oidc_sub") != sub:
            extra["oidc_sub"] = sub
            UserTable.update_one({"id": user.id, "extra": extra})

    if user is None:
        return {"msg": "Failed to provision user"}, 500

    # Issue Swingmusic JWT (reuses existing helper)
    token_data = create_new_token(user.todict())
    response = redirect("/")
    set_access_cookies(response, token_data["accesstoken"], max_age=token_data["maxage"])
    return response
```

### Add `get_by_oidc_sub` to `UserTable`

**File**: `src/swingmusic/db/userdata.py` — add method inside `UserTable`:

```python
@classmethod
def get_by_oidc_sub(cls, sub: str):
    """
    Find a user by their OIDC subject identifier stored in extra['oidc_sub'].
    Linear scan is acceptable; the user table is always small.
    """
    for user in cls.get_all():
        if (user.extra or {}).get("oidc_sub") == sub:
            return user
    return None
```

---

## Phase 3 — Wire OIDC into the App

### 3.1 Register the blueprint

**File**: `src/swingmusic/api/__init__.py` — add import:

```python
from swingmusic.api import oidc
```

Add `"oidc"` to `__all__`.

**File**: `src/swingmusic/app_builder.py` — inside `load_endpoints()`:

```python
web.register_api(swing_api.oidc.api)
```

### 3.2 Whitelist OIDC routes in `check_auth_need()`

**File**: `src/swingmusic/app_builder.py` — in `check_auth_need()`:

```python
urls = {
    "/auth/login",
    "/auth/users",
    "/auth/pair",
    "/auth/logout",
    "/auth/refresh",
    "/auth/oidc",          # covers /auth/oidc/authorize, /auth/oidc/callback, /auth/oidc/config
    "/docs",
}
```

### 3.3 Set `app.secret_key` (required for Flask session used by Authlib)

**File**: `src/swingmusic/app_builder.py` — inside `config_jwt()` or a new `config_oidc()` function:

```python
web.secret_key = UserConfig().serverId  # already a random UUID per install
```

---

## Phase 4 — Expose OIDC State in `GET /auth/users`

`AuthLogin.vue` already calls `GET /auth/users` on mount and reads `res.settings`. Inject OIDC config here.

**File**: `src/swingmusic/api/auth.py` — inside `get_all_users()`, update the `settings` dict:

```python
config = UserConfig()
settings = {
    "enableGuest": False,
    "usersOnLogin": config.usersOnLogin,
    "oidc": {
        "enabled": config.oidcEnabled,
        "providerName": config.oidcProviderName,
        "authorizeUrl": "/auth/oidc/authorize" if config.oidcEnabled else None,
    },
}
```

This is returned to unauthenticated clients (the endpoint is already public via `@jwt_required(optional=True)`). `oidcClientSecret` is never referenced here — safe.

---

## Phase 5 — Frontend Changes

**Repo**: Fork [`swingmx/webclient`](https://github.com/swingmx/webclient)

Two files need changes:

### 5.1 `src/config.ts` — add route

Inside the `auth` object in `paths.api`:

```ts
get oidcAuthorize() {
    return this.base + '/oidc/authorize'
},
```

### 5.2 `src/components/modals/AuthLogin.vue`

All changes are additive — no existing logic is removed.

**In `<script setup>`**:

```ts
// Add to reactive state
const oidcEnabled = ref(false)
const oidcProviderName = ref('')

// Modify onMounted to read OIDC settings from the existing getAllUsers() response
onMounted(async () => {
    let res = await getAllUsers()

    // --- existing logic unchanged ---
    if (res.users.length === 0 || (res.users.length == 1 && res.users[0].username === 'guest')) {
        setUser({ id: 0, username: '', firstname: '' })
    }
    if (res.users.filter(user => user.username !== 'guest').length === 1) {
        setTimeout(() => {
            setUser(res.users[0])
        }, 250)
    }
    users.value = res.users
    // --- end existing logic ---

    // Read OIDC config injected by the backend
    if (res.settings?.oidc?.enabled) {
        oidcEnabled.value = true
        oidcProviderName.value = res.settings.oidc.providerName || 'SSO'
    }
})

function loginWithOidc() {
    window.location.href = paths.api.auth.oidcAuthorize
}
```

**In `<template>`**, after the `.guestlink` div (at the bottom of `.loginmodal`):

```vue
<div v-if="oidcEnabled" class="oidclink" @click="loginWithOidc">
    <span>Or sign in with {{ oidcProviderName }}</span>
</div>
```

**In `<style>`**, mirror the existing `.guestlink` style:

```scss
.oidclink {
    padding: 1rem;
    width: fit-content;
    margin: 0 auto;
    color: $gray2;
    display: flex;
    text-decoration: underline;
    cursor: pointer;
}
```

### 5.3 Rebuild and replace `client.zip`

```bash
# In the webclient repo
yarn install
yarn build
# dist/ is the built client

# Zip it
cd dist && zip -r ../client.zip .

# Replace in the swingmusic Python package
cp client.zip /path/to/swingmusic/src/swingmusic/assets/client.zip
```

For local development, use `python -m swingmusic --client /path/to/webclient/dist` to serve the built client without rebuilding the zip.

---

## Phase 6 — Testing & Hardening

### Test matrix

| Scenario | Expected |
|---|---|
| OIDC disabled (default) | No change to login UI; no `/auth/oidc/*` side effects |
| OIDC enabled, user clicks button | Browser redirects to IdP |
| Successful IdP auth, new user + `oidcAutoProvision=true` | Local user created with `oidcDefaultRoles`, logged in |
| Successful IdP auth, new user + `oidcAutoProvision=false` | 403 with clear message |
| Successful IdP auth, existing user | Logged in, no duplicate created |
| `sub` found in `extra.oidc_sub` | Correct user returned |
| OIDC callback with invalid `state` | Authlib raises; 400 returned |
| OIDC callback with expired `id_token` | Authlib raises; 400 returned |
| Password login while OIDC enabled | Works identically to before |
| Guest login while OIDC enabled | Works identically to before |
| Username collision during provisioning | Suffix appended (`john`, `john_1`, …) |

### Security checklist

- [ ] `oidcClientSecret` never appears in any API response or log line
- [ ] Redirect after callback is hard-coded to `/` — no open redirect
- [ ] `app.secret_key` is set (for Flask session integrity)
- [ ] PKCE is enabled (`code_challenge_method=S256` in Authlib kwargs)
- [ ] `id_token` validation is delegated to Authlib (do not skip)
- [ ] `email_verified` claim checked before trusting email (if email is used at all)
- [ ] OIDC-created users do not get `admin` role by default
- [ ] Empty `password` string on OIDC-provisioned users is intentional — `check_password("", "")` will return `False` because PBKDF2 of empty string ≠ empty string

---

## Phase 7 — (Optional) Admin Settings UI

For the admin to configure OIDC without editing `config.json` directly, add a settings section in the webclient.

**Backend**: The existing `PUT /notsettings/update` with `{key, value}` already supports any `UserConfig` key. No backend change needed. Confirm `oidcClientSecret` is handled: since `PUT /notsettings/update` writes to `UserConfig`, submitting `{key: "oidcClientSecret", value: "..."}` works for writing, but the value is stripped from `GET /notsettings` responses. This is correct.

**Frontend**: Add a new settings section `components/SettingsView/OidcSettings.vue`:
- Toggle for `oidcEnabled`
- Text input for `oidcProviderName`
- Text input for `oidcDiscoveryUrl`
- Text input for `oidcClientId`
- Password input for `oidcClientSecret` (write-only display)
- Toggle for `oidcAutoProvision`

---

## End State — What Changes Where

### Backend (`swingmx/swingmusic`)

| File | Change |
|---|---|
| `pyproject.toml` + `requirements.txt` | Add `authlib>=1.3.0` |
| `src/swingmusic/config.py` | Add 6 OIDC fields to `UserConfig` |
| `src/swingmusic/api/oidc.py` | **New file** — OIDC blueprint (3 endpoints) |
| `src/swingmusic/api/__init__.py` | Import and export `oidc` module |
| `src/swingmusic/api/auth.py` | Add `oidc` block to `settings` in `get_all_users()` |
| `src/swingmusic/api/settings.py` | Strip `oidcClientSecret` from `get_all_settings()` response |
| `src/swingmusic/db/userdata.py` | Add `get_by_oidc_sub()` class method to `UserTable` |
| `src/swingmusic/app_builder.py` | Register blueprint, whitelist `/auth/oidc`, set `secret_key` |

### Frontend (`swingmx/webclient` — fork)

| File | Change |
|---|---|
| `src/config.ts` | Add `oidcAuthorize` path |
| `src/components/modals/AuthLogin.vue` | Read OIDC settings from `getAllUsers()`, render SSO button |

### No changes needed

- Database schema (using `extra` JSON column)
- Migration system
- JWT token structure
- Existing login endpoint (`POST /auth/login`)
- Mobile pair code flow (`GET /auth/pair`, `GET /auth/getpaircode`)
- Any other API endpoint
- **Android app** — zero changes required (see note below)

### Android compatibility note

The Android app (`swingmx/android`) uses the **QR code pair flow** as its primary login method. This works as-is for OIDC-provisioned users:

1. User logs in via OIDC on the web browser.
2. User navigates to Settings → Pair Device on the web client.
3. User scans the QR code with the Android app → receives `accesstoken` + `refreshtoken`.
4. All Android API calls proceed normally.

The Android `ProfileSettingsDto` maps only `enableGuest` and `usersOnLogin` from the `GET /auth/users` response. Adding the new `oidc` block to that response is safe — Gson silently ignores unknown JSON fields.

OIDC-only users (empty password) **cannot** use the Android username/password login screen. This is expected. Workaround: admin can set a local password post-provisioning, or user uses QR code pairing. Native OIDC for Android can be added later (Phase 8, optional) using `AppAuth-Android`.

---

## Configuring OIDC After Implementation

Until the Settings UI is built (Phase 7), edit `~/.config/swingmusic/config.json` directly:

```json
{
  "oidcEnabled": true,
  "oidcProviderName": "Authentik",
  "oidcDiscoveryUrl": "https://auth.yourdomain.com/application/o/swingmusic/",
  "oidcClientId": "your-client-id",
  "oidcClientSecret": "your-client-secret",
  "oidcAutoProvision": true,
  "oidcDefaultRoles": ["user"]
}
```

Restart Swingmusic after editing. In your IdP, set the redirect URI to:
```
https://music.yourdomain.com/auth/oidc/callback
```
