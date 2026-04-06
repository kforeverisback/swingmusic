# OIDC Research — Swingmusic

This document records findings from exploring both the backend (`swingmx/swingmusic`) and frontend (`swingmx/webclient`) codebases, relevant to implementing OIDC. Read this before touching any code.

---

## 1. Frontend Architecture (Critical)

The web client is a **separate repository**: [`swingmx/webclient`](https://github.com/swingmx/webclient) (Vue 3 + TypeScript + Vite + Pinia).

It is compiled and bundled as `client.zip`, then embedded in the Python wheel at `src/swingmusic/assets/client.zip`. At startup, the server extracts it to the config directory and serves it as static files.

**Implication**: Any login page change requires modifying the webclient repo, rebuilding it, and replacing the bundled `client.zip`. There is no way to modify the login UI without touching the frontend.

---

## 2. The Login Flow (End-to-End)

### Step 1 — App boot

`App.vue` calls `getLoggedInUser()` → `GET /auth/user` on mount. If it returns 401, the app does nothing further.

### Step 2 — Login modal trigger

The undefined path that triggers the modal: `GET /auth/user` returns 401, which causes the router guard (or nav bar) to call `modal.showLoginModal()`.

### Step 3 — `AuthLogin.vue` (the login modal)

```
onMounted:
  getAllUsers() → GET /auth/users?simplified=true
    returns: { users: [{id, username, firstname}], settings: {usersOnLogin, enableGuest} }

  if 0 users or only guest → show empty username input (manual entry mode)
  if 1 non-guest user → auto-select them after 250ms
  else → show all users as clickable cards

User selects a card → shows password input
User submits → auth.login(username, password) → POST /auth/login
  returns: { accesstoken, refreshtoken, maxage, msg }
  modal hides, page reloads
```

The "Or continue as guest" link at the bottom calls `guestLogin('guest', 'guest')`.

### Step 4 — JWT set

On successful login, the server sets:
- `access_token_cookie` (HttpOnly, 30-day expiry)
- Returns tokens in JSON body (for mobile/API clients)

All subsequent requests carry the cookie automatically. Headers also work (`Authorization: Bearer <token>`).

---

## 3. The `GET /auth/users` Response — The Right Hook

`AuthLogin.vue` **already calls `GET /auth/users`** on mount and reads `res.settings`. This is the right place to inject OIDC config into the frontend with minimal change.

Current response shape:
```json
{
  "users": [{ "id": 1, "username": "admin", "firstname": "" }],
  "settings": {
    "usersOnLogin": true,
    "enableGuest": false
  }
}
```

Proposed addition to `settings`:
```json
"oidc": {
  "enabled": true,
  "providerName": "Authentik",
  "authorizeUrl": "/auth/oidc/authorize"
}
```

This requires one backend change (add to `/auth/users` response) and one frontend change (read `settings.oidc` and conditionally render a button).

---

## 4. Current Auth Guard

`app_builder.py` — `check_auth_need()`:

```python
urls = {
    "/auth/login",
    "/auth/users",
    "/auth/pair",
    "/auth/logout",
    "/auth/refresh",
    "/docs",
}
```

All `/auth/oidc/*` endpoints must be added to this set — they are accessed before the user is authenticated.

---

## 5. UserConfig Singleton

`config.py` — `UserConfig` is a `metaclass=Singleton` dataclass. New fields are:
- Declared as dataclass fields with defaults
- Automatically persisted to `config.json` by `__setattr__`
- Read at startup from `config.json` in `__post_init__`
- Returned wholesale by `GET /notsettings` (minus sets, which become sorted lists)

**Important**: `oidcClientSecret` must be explicitly stripped before returning via `GET /notsettings`. Look at how `lastfmSessionKeys` is handled (line ~115 in `api/settings.py`) — it strips per-user keys and returns only the current user's. Do the same for `oidcClientSecret`: never return it at all.

---

## 6. Database — Where to Store `oidc_sub`

`UserTable` has an `extra` column: `Mapped[dict[str, Any]]` (SQLAlchemy JSON type, nullable).

The migration system is currently **non-functional** (the `modules = []` list in `migrations/__init__.py:apply_migrations()` means no migrations are ever registered or applied). Adding a new column via SQLAlchemy `ALTER TABLE` would require active migrations.

**Safest path**: Store `oidc_sub` inside the existing `extra` JSON field.

```python
# Writing
user.extra = {**(user.extra or {}), "oidc_sub": sub}
UserTable.update_one({"id": user.id, "extra": user.extra})

# Reading — new lookup method needed
@classmethod
def get_by_oidc_sub(cls, sub: str):
    # SQLite JSON: use JSON_EXTRACT
    from sqlalchemy import func, cast, String, text
    # Simpler: fetch all and filter in Python for now
    # (users table is tiny; acceptable until migrations are fixed)
    for user in cls.get_all():
        if (user.extra or {}).get("oidc_sub") == sub:
            return user
    return None
```

This avoids schema changes entirely and works with the current broken migration system.

---

## 7. Dependencies — Library Recommendation

### Authlib

[`authlib`](https://docs.authlib.org/en/latest/client/flask.html) is the recommended library. It:
- Handles OIDC discovery (fetches `/.well-known/openid-configuration`)
- Implements Authorization Code + PKCE flow
- Validates `id_token` (signature, `iss`, `aud`, `exp`, `nonce`)
- Has a native Flask integration via `authlib.integrations.flask_client`

```
pip install authlib
```

Authlib's Flask OAuth client uses Flask's `session` for storing OAuth state. This requires `app.secret_key`. Use `UserConfig().serverId` (the existing UUID) as the secret key — it is already used as the JWT secret.

### Alternative: manual implementation with `requests` + `PyJWT`

Possible but error-prone. Authlib is battle-tested; prefer it.

---

## 8. PKCE Implementation Notes

PKCE (RFC 7636) is required for public clients and recommended for all Authorization Code flows:

```python
import secrets, hashlib, base64

# code_verifier: 43–128 chars of [A-Z a-z 0-9 - . _ ~]
code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode()

# code_challenge: BASE64URL(SHA256(ASCII(code_verifier)))
digest = hashlib.sha256(code_verifier.encode()).digest()
code_challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode()
```

`code_verifier` is stored in the Flask session on `/authorize`, read back and included in the `/token` exchange on the callback.

---

## 9. OIDC id_token Validation Checklist

After receiving `id_token` from the IdP's token endpoint (or from Authlib, which validates automatically):

| Check | Value |
|---|---|
| `iss` | Must match `issuer` from discovery doc |
| `aud` | Must contain your `client_id` |
| `exp` | Must be in the future |
| `iat` | Should be reasonably recent |
| `nonce` | Must match if you sent one |
| `sub` | Non-empty; use as the stable user identifier |
| Signature | Verify against IdP's JWKs (`jwks_uri` from discovery) |

**Authlib does all of this automatically** if you use `oauth.oidc.authorize_access_token()`.

---

## 10. Flask Session for OAuth State

Authlib stores `oauth_state` and `oauth_nonce` in Flask's `session` during the `/authorize` redirect. Flask sessions are signed cookies (`itsdangerous`). This requires:

```python
app.secret_key = UserConfig().serverId  # already a random UUID per instance
```

Set this in `app_builder.config_jwt()` (or a new `config_oidc()` function).

---

## 11. Security Considerations

| Concern | Mitigation |
|---|---|
| State parameter tampering | Authlib validates `state` automatically |
| `id_token` forgery | Authlib verifies signature against IdP JWKs |
| CSRF on callback | `state` parameter (Authlib) |
| `oidcClientSecret` leakage | Strip from all API responses; never log |
| Open redirect after login | Only redirect to `/` — not to a user-supplied URL |
| Account takeover via email match | Prefer `sub` (stable, IdP-issued) over email for linking |
| Unverified emails | Only use email if `email_verified: true` in claims; fall back to `sub` |
| Auto-provisioned users with admin role | Default provisioned users to `["user"]` role |

---

## 12. Frontend `GET /auth/users` — Additional Required Change

`AuthLogin.vue` logic currently has a branch:

```ts
if (res.users.length === 0 || (res.users.length == 1 && res.users[0].username === 'guest')) {
    setUser({ id: 0, username: '', firstname: '' })
}
```

When OIDC is the only auth method and `usersOnLogin=false`, this branch fires and hides the user list — but we still need to show the OIDC button. The OIDC button rendering must be independent of the user list state.

---

## 13. Settings UI for Admins

Currently, settings are managed via `PUT /notsettings/update` with `{key, value}` body. The webclient's `Settings.vue` (and child components in `components/SettingsView/`) renders these.

For OIDC config (client ID, secret, discovery URL, enable toggle), a new settings section is needed in the frontend settings modal. This is a Phase 2 concern — initial implementation can configure OIDC by editing `config.json` directly.

---

## 14. IdP Compatibility

The implementation must work with any spec-compliant OIDC IdP:

| IdP | Discovery URL pattern |
|---|---|
| Authentik | `https://auth.example.com/application/o/<slug>/` |
| Keycloak | `https://kc.example.com/realms/<realm>` |
| Google | `https://accounts.google.com` |
| Dex | `https://dex.example.com` |
| Pocket ID | `https://id.example.com` |
| Authelia | `https://auth.example.com` |

All of these publish `/.well-known/openid-configuration` at the discovery URL. Authlib auto-fetches this.

---

## 15. Android Client (`swingmx/android`) — Impact Assessment

The Android app is a Kotlin/Compose client. Its auth module is in `auth/src/main/java/com/android/swingmusic/auth/`.

### How Android authenticates

The app has two login screens:

| Screen | API call | How it works |
|---|---|---|
| `LoginWithQrCode` (default) | `GET /auth/pair?code=XXXXXX` | Scans a QR code displayed by the web client at Settings → Pair Device. The code encodes `{serverUrl} {6-char-code}`. Returns `{accesstoken, refreshtoken, maxage}`. |
| `LoginWithUsername` (secondary) | `POST /auth/login` | Manual server URL + username + password entry. |

**Token storage**: `accessToken` and `refreshToken` are stored in Android `DataStore` and held in memory via `AuthTokenHolder`. All API calls use `Authorization: Bearer <token>` headers — **no cookies**. Tokens are refreshed via `POST /auth/refresh` with `Authorization: Bearer <refresh_token>`.

### `AllUsersDto` and `ProfileSettingsDto`

The Android app calls `GET /auth/users` to show the user list. Its DTOs currently map only:

```kotlin
data class ProfileSettingsDto(
    val enableGuest: Boolean,
    val usersOnLogin: Boolean
)
```

Adding an `oidc` field to the backend response is safe — Gson ignores unknown fields by default, so the Android app will not break.

### Do any Android files need to change?

**No — for the initial OIDC implementation.**

Here is why:

1. **QR code pairing already handles OIDC-provisioned users.** The flow is:
   - OIDC user logs in via the web browser (OIDC flow).
   - They open Settings → Pair Device on the web client to generate a QR code.
   - They scan the QR code with the Android app → get `accesstoken` + `refreshtoken`.
   - All subsequent Android API calls work normally.

2. **OIDC is a browser-based redirect flow** — it cannot be done inline in a mobile form. A full native OIDC implementation for Android would require `AppAuth-Android`, a custom redirect URI scheme (e.g., `swingmusic://auth/callback`), and a new Android `Activity` to handle the redirect. This is significant scope and not needed for Phase 1.

3. **OIDC-only users (empty password) cannot use `LoginWithUsername` screen.** This is a known limitation. Document it clearly: OIDC users must use the QR code pairing flow on Android. Alternatively, an admin can set a local password for a user after provisioning if Android access is needed before native OIDC is implemented.

### Future work — native Android OIDC (Phase 8, optional)

If native OIDC is ever wanted on Android:
- Add `AppAuth-Android` dependency
- Add `OidcLoginScreen` composable with a "Sign in with {providerName}" button
- New `AuthUiEvent.LogInWithOidc` event
- New `AuthApiService` method to fetch `/auth/oidc/config` and kick off the PKCE flow
- Handle redirect back via a deep link Activity

This can be deferred until Phase 1–6 are complete and stable.

---

## 16. Relevant Files — Quick Reference

| File | Relevance |
|---|---|
| `src/swingmusic/api/auth.py` | Login endpoint, `/auth/users` response |
| `src/swingmusic/app_builder.py` | `check_auth_need()`, JWT config, `build()` |
| `src/swingmusic/config.py` | `UserConfig` singleton — add OIDC fields here |
| `src/swingmusic/db/userdata.py` | `UserTable`, `extra` column — store `oidc_sub` here |
| `src/swingmusic/setup/sqlite.py` | Table creation; Authlib needs no new tables |
| `webclient/src/components/modals/AuthLogin.vue` | Login modal — add OIDC button here |
| `webclient/src/requests/auth.ts` | Add `getOidcConfig()` or extend `getAllUsers()` |
| `webclient/src/config.ts` | Add `paths.api.auth.oidcAuthorize` URL |
| `android/.../auth/data/dto/ProfileSettingsDto.kt` | Maps `/auth/users` `settings` — no change needed; Gson ignores new `oidc` field |
| `android/.../auth/presentation/screen/LoginWithQrCode.kt` | Primary Android login — no change needed |
| `android/.../auth/presentation/screen/LoginWithUsername.kt` | Secondary Android login — no change needed (OIDC users use QR pairing) |
