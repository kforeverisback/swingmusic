# OIDC Flow Diagrams

## 1. End-to-End Login Sequence

```mermaid
sequenceDiagram
    actor User
    participant Browser
    participant Swingmusic as Swingmusic Flask
    participant Provider as OIDC Provider
    participant DB as UserTable

    Note over Browser,Swingmusic: 1. App boot
    Browser->>Swingmusic: GET /auth/user
    Swingmusic-->>Browser: 401 Unauthorized

    Note over Browser,Swingmusic: 2. Login modal
    Browser->>Swingmusic: GET /auth/users
    Swingmusic-->>Browser: users + settings.oidc

    Note over User,Provider: 3. Authorization redirect with PKCE
    User->>Browser: Click "Sign in with providerName"
    Browser->>Swingmusic: GET /auth/oidc/authorize
    Swingmusic->>Provider: GET /.well-known/openid-configuration
    Provider-->>Swingmusic: Discovery doc (auth endpoint, token endpoint, JWKS URI)
    Swingmusic-->>Browser: 302 to provider /authorize

    Browser->>Provider: GET /authorize
    Provider-->>Browser: Login page
    User->>Browser: Enter credentials
    Browser->>Provider: POST credentials
    Provider-->>Browser: 302 to /auth/oidc/callback?code&state

    Note over Browser,DB: 4. Callback — token exchange and provisioning
    Browser->>Swingmusic: GET /auth/oidc/callback?code&state
    Swingmusic->>Provider: POST /token (code + code_verifier)
    Provider-->>Swingmusic: access_token + id_token + userinfo
    Swingmusic->>Swingmusic: Validate id_token via JWKS

    Swingmusic->>DB: get_by_oidc_sub(sub)
    alt Existing user
        DB-->>Swingmusic: User record
        Swingmusic->>Swingmusic: create_new_token(user)
        Swingmusic-->>Browser: 302 / + Set-Cookie access_token_cookie
    else New user + oidcAutoProvision=true
        DB-->>Swingmusic: None
        Swingmusic->>DB: insert_one(username, oidc_sub, roles)
        DB-->>Swingmusic: Provisioned user
        Swingmusic->>Swingmusic: create_new_token(user)
        Swingmusic-->>Browser: 302 / + Set-Cookie access_token_cookie
    else New user + oidcAutoProvision=false
        DB-->>Swingmusic: None
        Swingmusic-->>Browser: 403 Contact administrator
    end
```

---

## 2. Callback Decision Logic

```mermaid
flowchart TD
    CB([GET /auth/oidc/callback]) --> EX[Exchange code for tokens via POST /token]
    EX --> VAL{id_token valid?}
    VAL -->|Invalid or expired| ERR1[400 OIDC callback failed]
    VAL -->|Valid| SUB{sub claim present?}
    SUB -->|Missing| ERR2[400 No subject claim]
    SUB -->|Present| LK[get_by_oidc_sub sub]
    LK --> FOUND{User found in DB?}
    FOUND -->|Yes| UPD[Update oidc_sub in extra if changed]
    UPD --> JWT[create_new_token user]
    FOUND -->|No| AP{oidcAutoProvision?}
    AP -->|false| ERR3[403 Contact administrator]
    AP -->|true| DU[Derive username from preferred_username / email / sub]
    DU --> UNQ{Username unique?}
    UNQ -->|Taken| SFX[Append _N suffix]
    SFX --> UNQ
    UNQ -->|Unique| INS[UserTable.insert_one with oidc_sub stored in extra]
    INS --> JWT
    JWT --> REDIR[302 redirect to / + Set-Cookie access_token_cookie]
```
