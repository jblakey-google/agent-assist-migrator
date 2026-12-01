"""Authentication helpers for Dialogflow and CES REST APIs."""

from __future__ import annotations

import os
import subprocess
from typing import Literal, Optional

AuthMode = Literal["auto", "adc", "user", "env"]

_ENV_TOKEN_VARS = ("GOOGLE_OAUTH_ACCESS_TOKEN", "GCP_ACCESS_TOKEN")


class AuthError(RuntimeError):
    """Raised when an OAuth 2.0 access token cannot be obtained."""


def build_ssl_env() -> dict[str, str]:
    """Builds an environment dict with macOS system CA certs configured.

    Returns:
        Copy of ``os.environ`` with ``SSL_CERT_FILE`` and
        ``REQUESTS_CA_BUNDLE`` populated when ``/etc/ssl/cert.pem`` exists.
    """
    env = os.environ.copy()
    ca_bundle = "/etc/ssl/cert.pem"
    if os.path.exists(ca_bundle):
        env.setdefault("SSL_CERT_FILE", ca_bundle)
        env.setdefault("REQUESTS_CA_BUNDLE", ca_bundle)
    return env


def _run_gcloud_token(args: list[str]) -> str:
    """Runs a ``gcloud`` command to print an OAuth 2.0 access token.

    Args:
        args: Arguments passed to ``gcloud``.

    Returns:
        Non-empty stripped access token string.

    Raises:
        AuthError: If ``gcloud`` is missing, fails, or returns empty output.
    """
    try:
        proc = subprocess.run(
            ["gcloud", *args],
            capture_output=True,
            text=True,
            check=True,
            env=build_ssl_env(),
        )
    except FileNotFoundError as err:
        raise AuthError(
            "gcloud CLI not found in PATH. Install Google Cloud SDK or set "
            "GOOGLE_OAUTH_ACCESS_TOKEN.") from err
    except subprocess.CalledProcessError as err:
        stderr = (err.stderr or "").strip()
        cmd_str = " ".join(args)
        raise AuthError(
            f"Failed to obtain token via gcloud ({cmd_str}): {stderr}") from err

    token = proc.stdout.strip()
    if not token:
        cmd_str = " ".join(args)
        raise AuthError(f"gcloud ({cmd_str}) returned an empty access token.")
    return token


def get_access_token(
    mode: AuthMode = "auto",
    explicit_token: Optional[str] = None,
) -> str:
    """Obtains an OAuth 2.0 bearer token for Google Cloud APIs.

    Args:
        mode: Token resolution mode (``'auto'``, ``'adc'``, ``'user'``,
            or ``'env'``).
        explicit_token: Optional caller-supplied token; returned verbatim if
            provided.

    Returns:
        A bearer access token string.

    Raises:
        AuthError: If no valid access token can be resolved for the chosen mode.
        ValueError: If ``mode`` is not recognized.
    """
    if explicit_token:
        return explicit_token

    if mode not in ("auto", "adc", "user", "env"):
        raise ValueError(f"Unsupported auth mode: {mode!r}")

    if mode in ("auto", "env"):
        for var in _ENV_TOKEN_VARS:
            token = os.environ.get(var, "").strip()
            if token:
                return token
        if mode == "env":
            raise AuthError(
                "Auth mode 'env' selected, but neither "
                "GOOGLE_OAUTH_ACCESS_TOKEN nor GCP_ACCESS_TOKEN is set.")

    if mode == "adc":
        return _run_gcloud_token(
            ["auth", "application-default", "print-access-token"])

    if mode == "user":
        return _run_gcloud_token(["auth", "print-access-token"])

    # mode == "auto": prefer ADC (required for gated v2beta1 endpoints like
    # companionAgentWorkflows), then fall back to user credentials.
    errors: list[str] = []
    for cmd_args in (
        ["auth", "application-default", "print-access-token"],
        ["auth", "print-access-token"],
    ):
        try:
            return _run_gcloud_token(cmd_args)
        except AuthError as err:
            errors.append(str(err))

    details = " | ".join(errors)
    raise AuthError(
        "Unable to obtain a GCP access token via env, ADC, or gcloud user "
        f"credentials. Details: {details}")
