"""Connection lifecycle for a long-running bot or delivery thread."""

from django.db import DEFAULT_DB_ALIAS, connections


def configure_worker_connection():
    db = connections[DEFAULT_DB_ALIAS]
    db.settings_dict = {**db.settings_dict, "CONN_MAX_AGE": 60, "CONN_HEALTH_CHECKS": True}


def close_worker_connection():
    db = connections[DEFAULT_DB_ALIAS]
    try:
        db.close()
    finally:
        db.settings_dict = connections.settings[DEFAULT_DB_ALIAS]
