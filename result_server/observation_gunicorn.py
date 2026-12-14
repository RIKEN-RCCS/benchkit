"""TLS-only, loopback-bound hosting for observation_app:create_app()."""

from pathlib import Path

from utils.runner_observation_service import service_settings

_settings = service_settings()
bind = _settings.bind
certfile = _settings.certificate
keyfile = _settings.tls_key
workers = 1
timeout = 30
graceful_timeout = 30
preload_app = False
accesslog = None
errorlog = "-"
forwarded_allow_ips = ""
secure_scheme_headers = {}


def post_worker_init(_worker):
    from utils.runner_observations import RunnerObservations
    from utils.shared_db_access import configured_access

    access = configured_access(Path(_settings.database))
    if access is not None:
        access.authorize(readonly=False)
    RunnerObservations(_settings.database, _settings.key_file).require_delete()
