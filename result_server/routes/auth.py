"""Authentication routes for login, TOTP setup, and logout."""

import logging

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.exceptions import TooManyRequests

from utils.audit_logging import audit_event
from utils.rate_limit import enforce_rate_limit
from utils.totp_manager import (
    check_code_reuse,
    clear_failed_attempts,
    generate_qr_base64,
    generate_secret,
    MAX_LOGIN_ATTEMPTS,
    record_failed_attempt,
    verify_code,
)
from utils.user_store import get_user_store

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


def _add_no_store_headers(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


def _render_no_store_template(template_name, **context):
    return _add_no_store_headers(make_response(render_template(template_name, **context)))


def _redis_ping_ok(redis_conn):
    """Return whether the configured Redis connection is currently usable."""
    if not redis_conn:
        return False
    try:
        redis_conn.ping()
        return True
    except Exception:
        current_app.logger.exception("Redis ping failed during authentication")
        audit_event(
            "redis_unavailable",
            result="failure",
            level=logging.ERROR,
            details={"component": "auth", "reason": "ping_failed"},
        )
        return False


def _get_redis_or_fail():
    """Return Redis for auth tracking, failing closed when configured to require it."""
    redis_conn = current_app.config.get("SECURITY_STATE", current_app.config.get("REDIS_CONN"))
    requires_redis = current_app.config.get("AUTH_REQUIRES_REDIS", False)

    if not redis_conn:
        if requires_redis:
            current_app.logger.error("Redis unavailable; refusing login")
            audit_event(
                "redis_unavailable",
                result="failure",
                level=logging.ERROR,
                details={"component": "auth", "reason": "missing_connection"},
            )
            abort(503, description="Authentication service temporarily unavailable.")
        return None

    if _redis_ping_ok(redis_conn):
        return redis_conn

    if requires_redis:
        current_app.logger.error("Redis unavailable; refusing login")
        audit_event(
            "redis_unavailable",
            result="failure",
            level=logging.ERROR,
            details={"component": "auth", "reason": "unusable_connection"},
        )
        abort(503, description="Authentication service temporarily unavailable.")

    current_app.logger.warning("Redis unavailable; continuing without auth throttling")
    audit_event(
        "redis_unavailable",
        result="degraded",
        level=logging.WARNING,
        details={"component": "auth", "reason": "continuing_without_throttling"},
    )
    return None


def _render_login_totp_step(email):
    return render_template("auth_login.html", step="totp", email=email)


def _render_setup_page(email, token, secret):
    issuer = current_app.config.get("TOTP_ISSUER", "CX Portal")
    qr_data = generate_qr_base64(secret, email, issuer=issuer)
    return _render_no_store_template(
        "auth_setup.html",
        error=False,
        qr_data=qr_data,
        secret=secret,
        email=email,
        token=token,
    )


def _login_rate_key():
    """Return the source-scoped login rate-limit key."""
    return request.remote_addr or "unknown"


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Render the login flow and validate submitted TOTP codes."""
    if request.method in ("GET", "HEAD"):
        return render_template("auth_login.html", step="email")

    email = request.form.get("email", "").strip()
    totp_code = request.form.get("totp_code", "").strip()
    redis_conn = _get_redis_or_fail()
    prefix = current_app.config.get("REDIS_PREFIX", "")

    # Step 1: email submitted -> show the TOTP entry form.
    if email and not totp_code:
        # Keep the response uniform regardless of whether the user exists.
        session["_login_email"] = email
        return _render_login_totp_step(email)

    # Step 2: validate the submitted TOTP code.
    if totp_code:
        email = email or session.pop("_login_email", "")
        if not email:
            return redirect(url_for("auth.login"))

        if redis_conn:
            try:
                enforce_rate_limit(
                    redis_conn=redis_conn,
                    key_suffix=_login_rate_key(),
                    max_per_minute=20,
                    scope="login",
                )
            except TooManyRequests:
                flash("Too many login attempts. Please wait and try again.")
                return _render_login_totp_step(email), 429

        store = get_user_store()
        user = store.get_user(email)

        if user and user["totp_secret"] and verify_code(user["totp_secret"], totp_code):
            # Reject already-consumed codes to prevent replay attacks.
            if redis_conn and check_code_reuse(redis_conn, prefix, email, totp_code):
                audit_event(
                    "login_failure",
                    actor=email,
                    result="failure",
                    level=logging.WARNING,
                    details={"reason": "totp_reuse"},
                )
                flash("This code has already been used. Please wait for a new code.")
                return _render_login_totp_step(email)

            # Successful authentication.
            from utils.session_authorization import session_authorization_stamp
            stamp = session_authorization_stamp(user)
            if redis_conn:
                clear_failed_attempts(redis_conn, prefix, email)
            session.clear()
            session["authenticated"] = True
            session["user_email"] = email
            session["user_affiliations"] = user["affiliations"]
            session['authorization_stamp'] = stamp
            audit_event("login_success", actor=email, result="success")
            flash("Authentication successful.")
            return redirect(url_for("results.results"))

        # Failed authentication: record a short-window counter for audit/alerting.
        details = {"reason": "invalid_totp_or_user"}
        if redis_conn:
            attempts = record_failed_attempt(redis_conn, prefix, email)
            details.update(
                {
                    "failed_attempts": attempts,
                    "failed_attempt_threshold": MAX_LOGIN_ATTEMPTS,
                    "threshold_exceeded": attempts >= MAX_LOGIN_ATTEMPTS,
                }
            )
        audit_event(
            "login_failure",
            actor=email,
            result="failure",
            level=logging.WARNING,
            details=details,
        )
        flash("Authentication failed. Please check your code.")
        return _render_login_totp_step(email)

    return redirect(url_for("auth.login"))


@auth_bp.route("/setup/<token>", methods=["GET", "POST"])
def setup(token):
    """Render invitation-based TOTP setup and persist verified secrets."""
    store = get_user_store()
    invitation = store.get_invitation(token)

    if not invitation:
        flash("This invitation link is invalid or has expired.")
        return _render_no_store_template("auth_setup.html", error=True)

    email = invitation["email"]
    affiliations = invitation["affiliations"]

    if request.method == "HEAD":
        return _add_no_store_headers(make_response("", 200))

    if request.method == "GET":
        secret = generate_secret()
        session["_setup_secret"] = secret
        return _render_setup_page(email, token, secret)

    # POST: validate the confirmation TOTP code.
    totp_code = request.form.get("totp_code", "").strip()
    secret = session.get("_setup_secret", "")

    if not secret:
        flash("Session expired. Please use the invitation link again.")
        return redirect(url_for("auth.setup", token=token))

    if verify_code(secret, totp_code):
        register = getattr(store, 'register_invited_user', None)
        if register:
            if not register(token, email, secret, affiliations):
                flash("This invitation link is invalid or has expired.")
                return redirect(url_for("auth.login"))
        else:
            store.create_user(email, secret, affiliations)
            store.delete_invitation(token)
        session.pop("_setup_secret", None)
        audit_event("setup_complete", actor=email, result="success")
        flash("TOTP registration complete. You can now log in.")
        return redirect(url_for("auth.login"))

    audit_event(
        "setup_failure",
        actor=email,
        result="failure",
        level=logging.WARNING,
        details={"reason": "invalid_totp"},
    )
    flash("Invalid code. Please try again.")
    return _render_setup_page(email, token, secret)


@auth_bp.route("/logout")
def logout():
    """Clear the session and return to the public results page."""
    session.clear()
    flash("You have been logged out.")
    return redirect(url_for("results.results"))
