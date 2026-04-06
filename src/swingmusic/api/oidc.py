"""
OIDC / OpenID Connect SSO blueprint.
"""
from flask import redirect, request, current_app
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
    Called once per request so config changes take effect without restart.
    """
    global _oidc_client
    config = UserConfig()

    if not config.oidcEnabled:
        return None

    oauth.init_app(app)
    _oidc_client = oauth.register(
        name="oidc",
        client_id=config.oidcClientId,
        client_secret=config.oidcClientSecret,
        server_metadata_url=config.oidcDiscoveryUrl.rstrip("/") + "/.well-known/openid-configuration",
        client_kwargs={
            "scope": "openid email profile",
            "code_challenge_method": "S256",  # enables PKCE automatically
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
    client = get_oidc_client(current_app._get_current_object())

    if client is None:
        return {"msg": "OIDC is not enabled"}, 400

    redirect_uri = request.host_url.rstrip("/") + "/auth/oidc/callback"
    return client.authorize_redirect(redirect_uri)


@api.get("/callback")
def callback():
    """
    Handle the authorization code callback from the OIDC provider.
    Exchange the code for tokens, validate the id_token, look up or provision
    the user, and issue a Swingmusic JWT.
    """
    client = get_oidc_client(current_app._get_current_object())

    if client is None:
        return {"msg": "OIDC is not enabled"}, 400

    # Exchange authorization code for tokens; Authlib validates id_token automatically
    # (iss, aud, exp, nonce, signature against IdP JWKS)
    try:
        token = client.authorize_access_token()
    except Exception as e:
        return {"msg": f"OIDC callback failed: {str(e)}"}, 400

    userinfo = token.get("userinfo") or client.userinfo()

    sub = userinfo.get("sub")
    if not sub:
        return {"msg": "No subject claim in id_token"}, 400

    # Prefer 'sub' over email for account linking — never trust unverified email
    user = UserTable.get_by_oidc_sub(sub)

    if user is None:
        config = UserConfig()

        if not config.oidcAutoProvision:
            return {"msg": "No local account found for this identity. Contact the administrator."}, 403

        # Derive a username from OIDC claims: preferred_username > email local-part > sub prefix
        username = (
            userinfo.get("preferred_username")
            or (userinfo.get("email", "").split("@")[0])
            or sub[:20]
        )

        # Ensure uniqueness by appending a numeric suffix when needed
        base = username
        suffix = 1
        while UserTable.get_by_username(username):
            username = f"{base}_{suffix}"
            suffix += 1

        new_user = {
            "username": username,
            "password": "",  # OIDC-only users have no password; check_password("","") is always False
            "roles": config.oidcDefaultRoles,
            "extra": {"oidc_sub": sub},
        }
        UserTable.insert_one(new_user)
        user = UserTable.get_by_username(username)

        if user:
            HomepageStore.entries["recently_played"].add_new_user(user.id)

    else:
        # Keep oidc_sub current (defensive; sub should never change for an IdP)
        extra = dict(user.extra or {})
        if extra.get("oidc_sub") != sub:
            extra["oidc_sub"] = sub
            UserTable.update_one({"id": user.id, "extra": extra})

    if user is None:
        return {"msg": "Failed to provision user"}, 500

    # Issue a Swingmusic JWT and set the access cookie exactly like the password login does
    token_data = create_new_token(user.todict())
    response = redirect("/")
    set_access_cookies(response, token_data["accesstoken"], max_age=token_data["maxage"])
    return response
