"""Flask application factory for the campus time-of-use tariff trial tool."""
from __future__ import annotations

import os

from flask import Flask

from .config import STATIC_DIR, TEMPLATE_DIR, default_db_path
from .db import init_app as init_db_app
from .pricing import delta_text, kwh_text, money
from .recon_routes import bp as recon_bp
from .routes import bp


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(TEMPLATE_DIR),
        static_folder=str(STATIC_DIR),
    )
    app.config.update(
        DB_PATH=str(default_db_path()),
        SECRET_KEY=os.environ.get("SECRET_KEY", "energy-trial-local-secret"),
        MAX_CONTENT_LENGTH=32 * 1024 * 1024,  # 32 MiB upload cap
    )
    if test_config:
        app.config.update(test_config)

    # Emit raw Chinese in JSON responses instead of \uXXXX escapes.
    app.json.ensure_ascii = False

    init_db_app(app)

    app.jinja_env.filters["money"] = money
    app.jinja_env.filters["kwh"] = kwh_text
    app.jinja_env.filters["delta"] = delta_text
    app.jinja_env.filters["wh"] = wh_text
    app.jinja_env.filters["swh"] = signed_wh

    app.register_blueprint(bp)
    app.register_blueprint(recon_bp)
    return app


def wh_text(value) -> str:
    """Integer Wh with thousands separators; None -> em dash."""
    if value is None:
        return "—"
    return f"{int(value):,}"


def signed_wh(value) -> str:
    """Signed integer Wh with thousands separators (e.g. +1,234 / -56)."""
    if value is None:
        return "—"
    number = int(value)
    return ("+" if number > 0 else "") + f"{number:,}"
