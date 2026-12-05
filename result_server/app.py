import os
import sys
from datetime import timedelta

from flask import Flask, jsonify, render_template
from cachelib import FileSystemCache
from flask_session import Session
from werkzeug.middleware.proxy_fix import ProxyFix

from routes.api import api_bp
from routes.runner_observation_ingest import runner_observation_ingest_bp, register_runner_observation_ingest
from routes.execution_tracking import tracking_bp
from routes.estimated import estimated_bp
from routes.home import register_home_routes
from routes.results import results_bp
from utils.admin_policy import parse_allowed_affiliations
from utils.audit_logging import configure_audit_logging
from utils.auth import parse_ingest_keys
from utils.csrf import init_csrf
from utils.portal_access import is_public_portal_mode, register_public_portal_guard
from utils.portal_version import portal_version_info
from utils.estimate_version_view import configure_estimate_version_check
from utils.preflight import validate_production_config
from utils.instance_config import resolve_instance_settings
from utils.public_site_info import configure_public_site_info


DEFAULT_MAX_UPLOAD_MB = 512
DEFAULT_MAX_ARCHIVE_MEMBER_MB = 1024
DEFAULT_MAX_ARCHIVE_TOTAL_MB = 1024
DEFAULT_MAX_ARCHIVE_MEMBER_COUNT = 4096


def _configure_session(app, base_dir):
    """Configure secure filesystem-backed sessions."""
    session_dir = os.path.join(base_dir, "flask_session")
    app.config.update(
        SESSION_TYPE="cachelib",
        SESSION_PERMANENT=True,
        SESSION_USE_SIGNER=True,
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
    )
    if not os.environ.get("RESULT_SERVER_PERSISTENCE_DB"):
        app.config["SESSION_CACHELIB"] = FileSystemCache(session_dir, threshold=500, mode=0o600)
        Session(app)


def _configure_proxy_fix(app):
    """Trust the single nginx reverse proxy in front of production gunicorn."""
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)


def _configure_redis(app, prefix, instance_settings=None):
    """Attach Redis connection settings and the key prefix to app config."""
    import redis

    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    app.config["REDIS_CONN"] = redis.from_url(redis_url, decode_responses=True)
    default_prefix = "dev:" if prefix == "/dev" else "main:"
    default_cookie = "session_dev" if prefix == "/dev" else "session_main"
    app.config["REDIS_PREFIX"] = os.environ.get(
        "RESULT_SERVER_REDIS_PREFIX",
        instance_settings.redis_prefix if instance_settings else default_prefix,
    )
    app.config["SESSION_COOKIE_NAME"] = os.environ.get(
        "RESULT_SERVER_SESSION_COOKIE_NAME",
        instance_settings.session_cookie_name if instance_settings else default_cookie,
    )
    app.config["AUTH_REQUIRES_REDIS"] = True


def _configure_user_store(app):
    """Create and attach the shared UserStore instance."""
    from utils.user_store import UserStore

    app.config["USER_STORE"] = UserStore(app.config["REDIS_CONN"], app.config["REDIS_PREFIX"])


def _configure_totp_issuer(app, prefix, instance_settings=None):
    """Set the issuer label shown by authenticator apps."""
    base_issuer = os.environ.get("TOTP_ISSUER", "Benchkit")
    app.config["TOTP_ISSUER"] = (
        instance_settings.totp_issuer if instance_settings
        else f"{base_issuer}-Dev" if prefix == "/dev" else base_issuer
    )


def _configure_result_directories(app, base_dir):
    """Create and register the runtime data directories."""
    dir_map = {
        "RECEIVED_DIR": os.path.join(base_dir, "received"),
        "RECEIVED_PADATA_DIR": os.path.join(base_dir, "received_padata"),
        "RECEIVED_MEASUREMENT_ARTIFACTS_DIR": os.path.join(base_dir, "received_padata"),
        "RECEIVED_ESTIMATION_ARTIFACTS_DIR": os.path.join(base_dir, "received_estimation_artifacts"),
        "ESTIMATED_DIR": os.path.join(base_dir, "estimated_results"),
    }
    for path in dir_map.values():
        os.makedirs(path, exist_ok=True)
    app.config.update(dir_map)


def _configure_upload_limits(app):
    """Configure request and archive size limits for ingest endpoints."""
    max_upload_mb = int(os.environ.get("RESULT_SERVER_MAX_UPLOAD_MB", DEFAULT_MAX_UPLOAD_MB))
    max_member_mb = int(
        os.environ.get("RESULT_SERVER_MAX_ARCHIVE_MEMBER_MB", DEFAULT_MAX_ARCHIVE_MEMBER_MB)
    )
    max_total_mb = int(
        os.environ.get("RESULT_SERVER_MAX_ARCHIVE_TOTAL_MB", DEFAULT_MAX_ARCHIVE_TOTAL_MB)
    )
    max_member_count = int(
        os.environ.get("RESULT_SERVER_MAX_ARCHIVE_MEMBER_COUNT", DEFAULT_MAX_ARCHIVE_MEMBER_COUNT)
    )
    app.config["MAX_CONTENT_LENGTH"] = max_upload_mb * 1024 * 1024
    app.config["MAX_ARCHIVE_MEMBER_SIZE"] = max_member_mb * 1024 * 1024
    app.config["MAX_ARCHIVE_TOTAL_EXTRACTED_SIZE"] = max_total_mb * 1024 * 1024
    app.config["MAX_ARCHIVE_MEMBER_COUNT"] = max_member_count

    @app.errorhandler(413)
    def payload_too_large(_error):
        return jsonify(
            error="Payload too large",
            limit_mb=app.config["MAX_CONTENT_LENGTH"] // 1024 // 1024,
        ), 413


def _configure_admin_policy(app):
    """Configure admin-route policy settings."""
    app.config["ALLOWED_AFFILIATIONS"] = parse_allowed_affiliations(
        os.environ.get("RESULT_SERVER_ALLOWED_AFFILIATIONS")
    )


def _configure_api_auth(app):
    """Configure API authentication modes accepted behind the reverse proxy."""
    app.config["TRUSTED_PROXY_AUTH"] = os.environ.get(
        "RESULT_SERVER_TRUSTED_PROXY_AUTH",
        "",
    ).strip()


def _configure_public_portal_mode(app):
    """Configure whether browser routes expose only the public surface."""
    app.config["PUBLIC_PORTAL_MODE"] = is_public_portal_mode(
        os.environ.get("RESULT_SERVER_PUBLIC_PORTAL_MODE")
    )


def _configure_execution_profiles(app, base_dir):
    """Configure the site-local execution profile database path."""
    app.config["EXECUTION_PROFILE_DB_PATH"] = os.environ.get(
        "RESULT_SERVER_DB_PATH",
        os.path.join(base_dir, "cx_portal.sqlite3"),
    )


def _register_portal_blueprints(app, prefix, *, enable_runner_api=True):
    """Register all portal blueprints using the given URL prefix."""
    from routes.admin import admin_bp, profile_requests_bp
    from routes.auth import auth_bp
    from routes.security_metadata import register_security_metadata_routes
    from routes.budget_registry import register_budget_registry
    from routes.runner_monitor import register_runner_monitor

    register_security_metadata_routes(app, prefix=prefix)
    if enable_runner_api:
        app.register_blueprint(api_bp, url_prefix=prefix)
    app.register_blueprint(results_bp, url_prefix=f"{prefix}/results")
    app.register_blueprint(estimated_bp, url_prefix=f"{prefix}/estimated")
    app.register_blueprint(auth_bp, url_prefix=f"{prefix}/auth")
    app.register_blueprint(
        profile_requests_bp,
        url_prefix=f"{prefix}/execution-profile-requests",
    )
    app.register_blueprint(admin_bp, url_prefix=f"{prefix}/admin")
    register_budget_registry(app, prefix)
    register_runner_monitor(app, prefix)
    register_runner_observation_ingest(app, prefix)
    from routes.execution_tracking import register_execution_tracking
    register_execution_tracking(app, prefix)


def create_app(prefix="", base_dir=None, *, instance_settings=None, public_portal_mode=None, public_export=False):
    """Create a configured Flask application for the main or dev portal."""
    if base_dir is None:
        raise ValueError("base_dir must be specified")
    from utils.profile_storage import persistence_settings
    persistence_settings()

    if public_export:
        from utils.public_projection import validate_public_environment
        validate_public_environment()
    ingest_setting = os.environ.get("RESULT_SERVER_INGEST_ENABLED", "true").strip().lower()
    if ingest_setting not in {"true", "false"}:
        raise ValueError("RESULT_SERVER_INGEST_ENABLED must be true or false")
    ingest_enabled = not public_export and ingest_setting == "true"
    ingest_keys = parse_ingest_keys() if ingest_enabled else {}
    preflight_errors = validate_production_config(os.environ, ingest_keys, require_ingest_keys=ingest_enabled)
    if preflight_errors:
        for error in preflight_errors:
            print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)

    app = Flask(__name__, template_folder="templates", static_url_path=f"{prefix}/static")
    _configure_proxy_fix(app)

    secret_key = os.environ.get("FLASK_SECRET_KEY")
    if not secret_key:
        raise RuntimeError("FLASK_SECRET_KEY must be set in production")
    app.secret_key = secret_key
    app.config["INGEST_KEYS"] = ingest_keys
    configure_audit_logging(app)
    configure_public_site_info(app)

    _configure_session(app, os.environ["RESULT_SERVER_PUBLIC_STATE_DIR"] if public_export else base_dir)
    _configure_redis(app, prefix, instance_settings)
    _configure_user_store(app)
    _configure_totp_issuer(app, prefix, instance_settings)
    _configure_result_directories(app, base_dir)
    app.config["RESULT_CATALOG_PATH"] = os.environ.get("RESULT_SERVER_RESULT_CATALOG_PATH", "")
    _configure_upload_limits(app)
    _configure_admin_policy(app)
    _configure_api_auth(app)
    _configure_public_portal_mode(app)
    _configure_execution_profiles(app, base_dir)
    if instance_settings:
        app.config["EXECUTION_PROFILE_DB_PATH"] = instance_settings.profile_db_path
    from utils.cx_persistence import configure_persistence
    configure_persistence(app)
    if public_portal_mode is not None:
        app.config["PUBLIC_PORTAL_MODE"] = public_portal_mode
    configure_estimate_version_check(app)
    app.config["PORTAL_VERSION"] = portal_version_info()
    register_public_portal_guard(app)
    from utils.session_authorization import register_session_authorization
    register_session_authorization(app)
    init_csrf(app, exempt_blueprints=(api_bp, runner_observation_ingest_bp, tracking_bp))

    register_home_routes(app, prefix=prefix)
    _register_portal_blueprints(app, prefix, enable_runner_api=ingest_setting == "true")

    def systemlist():
        from utils.system_info import get_all_systems_info, summarize_systems_info

        systems_info = get_all_systems_info()
        return render_template(
            "systemlist.html",
            systems_info=systems_info,
            systems_summary=summarize_systems_info(systems_info),
        )

    app.add_url_rule(f"{prefix}/systems", endpoint="systemlist", view_func=systemlist)

    if public_export:
        from utils.public_projection import install_public_export_guard
        install_public_export_guard(app, base_dir)
    from utils.ingress_control import configure_ingress
    configure_ingress(app)
    return app


def create_instance_app(surface="public"):
    """Use the same instance definition for public and authenticated Console surfaces."""
    if surface not in {"public", "console"}:
        raise ValueError("surface must be public or console")
    settings = resolve_instance_settings()
    public_export = os.environ.get('RESULT_SERVER_PUBLIC_EXPORT') == '1'
    if public_export and surface != 'public':
        raise ValueError('Public export settings cannot start a Console')
    prefix = settings.url_prefix + ("/console" if surface == "console" else "")
    return create_app(
        prefix=prefix,
        base_dir=settings.data_dir,
        instance_settings=settings,
        public_portal_mode=surface == "public",
        public_export=public_export,
    )


def __getattr__(name):
    """Keep legacy WSGI names without initializing unrelated instances on import."""
    if name not in {"app", "app_dev"}:
        raise AttributeError(name)
    root = os.environ.get("BASE_PATH")
    if not root:
        raise RuntimeError("BASE_PATH must be specified for legacy WSGI applications")
    instance = "main" if name == "app" else "dev1"
    application = create_app(
        prefix="" if name == "app" else "/dev",
        base_dir=os.path.join(root, instance),
    )
    globals()[name] = application
    return application


if __name__ == "__main__":
    host = os.environ.get("RESULT_SERVER_HOST", "127.0.0.1")
    port = int(os.environ.get("RESULT_SERVER_PORT", "8800"))
    __getattr__("app").run(host=host, port=port)
