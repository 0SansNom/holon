"""SAML 2.0 Service Provider authentication."""

from __future__ import annotations

import os
import threading
import time
from typing import Any

# Common SAML attribute names IdPs actually send, normalized onto the
# claim keys federation.py already expects from OIDC userinfo.
_ATTRIBUTE_ALIASES = {
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress": "email",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name": "name",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/groups": "groups",
    "email": "email",
    "mail": "email",
    "name": "name",
    "displayName": "name",
    "groups": "groups",
    "Groups": "groups",
    "memberOf": "groups",
}


def saml_enabled() -> bool:
    return bool(os.environ.get("HOLON_SAML_IDP_METADATA_URL") or os.environ.get("HOLON_SAML_IDP_METADATA_XML"))


def _sp_private_key() -> str:
    """Resolve SP private key from secret provider or environment."""
    raw = os.environ.get("HOLON_SAML_SP_PRIVATE_KEY", "")
    if raw.startswith(("env:", "vault:", "k8s:", "aws:")):
        from holon_common.secrets import get_secret

        return get_secret(raw)
    return raw


# Remote IdP metadata is fetched once per TTL, not on every login.
_IDP_METADATA_TTL_SECONDS = 3600.0
_idp_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_idp_refresh = threading.Lock()


def _idp_settings() -> dict[str, Any]:
    from onelogin.saml2.idp_metadata_parser import OneLogin_Saml2_IdPMetadataParser

    xml = os.environ.get("HOLON_SAML_IDP_METADATA_XML")
    key = ("xml", xml) if xml else ("url", os.environ["HOLON_SAML_IDP_METADATA_URL"])

    def fresh() -> dict[str, Any] | None:
        cached = _idp_cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < _IDP_METADATA_TTL_SECONDS:
            return cached[1]
        return None

    hit = fresh()
    if hit is not None:
        return hit
    with _idp_refresh:
        hit = fresh()
        if hit is not None:
            return hit
        if xml:
            parsed = OneLogin_Saml2_IdPMetadataParser.parse(xml)
        else:
            parsed = OneLogin_Saml2_IdPMetadataParser.parse_remote(key[1])
        _idp_cache[key] = (time.monotonic(), parsed["idp"])
        return parsed["idp"]


def _acs_url() -> str:
    return os.environ.get("HOLON_SAML_SP_ACS_URL", "http://localhost:8001/saml/acs")


def _sp_settings() -> dict[str, Any]:
    return {
        "entityId": os.environ.get("HOLON_SAML_SP_ENTITY_ID", "http://localhost:8001/saml/metadata"),
        "assertionConsumerService": {
            "url": _acs_url(),
            "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST",
        },
        "NameIDFormat": "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent",
        "x509cert": os.environ.get("HOLON_SAML_SP_CERT", ""),
        "privateKey": _sp_private_key(),
    }


def _settings_dict() -> dict[str, Any]:
    """Build complete SAML settings dictionary for IdP interaction."""
    return {
        "strict": True,
        "debug": False,
        "sp": _sp_settings(),
        "idp": _idp_settings(),
        "security": {
            "wantAssertionsSigned": True,
            "wantMessagesSigned": False,
            "wantNameId": True,
            "rejectDeprecatedAlgorithm": True,
            "requestedAuthnContext": False,
        },
    }


def _prepare_request(*, https: bool, http_host: str, script_name: str, post_params: dict) -> dict[str, Any]:
    return {
        "https": "on" if https else "off",
        "http_host": http_host,
        "server_port": "443" if https else "80",
        "script_name": script_name,
        "get_data": {},
        "post_data": post_params,
    }


def build_login_request(*, https: bool, http_host: str, script_name: str) -> tuple[str, str]:
    """Build the IdP redirect URL and return `(url, authn_request_id)`."""
    from onelogin.saml2.auth import OneLogin_Saml2_Auth

    req = _prepare_request(https=https, http_host=http_host, script_name=script_name, post_params={})
    auth = OneLogin_Saml2_Auth(req, _settings_dict())
    url = auth.login(return_to=None)
    return url, auth.get_last_request_id()


def build_login_redirect(*, https: bool, http_host: str, script_name: str) -> str:
    """Build the redirect URL to the IdP's SSO endpoint (AuthnRequest)."""
    url, _request_id = build_login_request(https=https, http_host=http_host, script_name=script_name)
    return url


def _normalize_claims(name_id: str, attributes: dict[str, list]) -> dict[str, Any]:
    """Normalize SAML attribute statements into standard user claims."""
    if not name_id:
        raise ValueError("SAML assertion missing NameID")
    claims: dict[str, Any] = {}
    for key, values in attributes.items():
        if key == "sub":
            continue
        claims[key] = values[0] if len(values) == 1 else list(values)
    for alias, canonical in _ATTRIBUTE_ALIASES.items():
        if alias in claims and canonical not in claims:
            claims[canonical] = claims[alias]
    claims["sub"] = name_id
    return claims


def process_acs_response(
    *,
    https: bool,
    http_host: str,
    script_name: str,
    post_params: dict,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Validate SAMLResponse payload and return user claims dictionary."""
    from onelogin.saml2.auth import OneLogin_Saml2_Auth

    req = _prepare_request(https=https, http_host=http_host, script_name=script_name, post_params=post_params)
    auth = OneLogin_Saml2_Auth(req, _settings_dict())
    auth.process_response(request_id=request_id)
    errors = auth.get_errors()
    if errors:
        raise ValueError(f"SAML response invalid: {', '.join(errors)} ({auth.get_last_error_reason()})")
    if not auth.is_authenticated():
        raise ValueError("SAML response not authenticated")
    claims = _normalize_claims(auth.get_nameid(), auth.get_attributes())
    assertion_id = auth.get_last_assertion_id()
    if assertion_id:
        claims["_assertion_id"] = assertion_id
    return claims


def build_sp_metadata_xml() -> str:
    """Generate Service Provider metadata XML string."""
    from onelogin.saml2.settings import OneLogin_Saml2_Settings

    settings = OneLogin_Saml2_Settings({"strict": True, "sp": _sp_settings()}, sp_validation_only=True)
    metadata = settings.get_sp_metadata()
    errors = settings.validate_metadata(metadata)
    if errors:
        raise ValueError(f"invalid SP metadata: {', '.join(errors)}")
    return metadata
