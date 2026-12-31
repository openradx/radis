from .base import *  # noqa: F403
from .base import env

# Production settings, see
# https://docs.djangoproject.com/en/3.0/howto/deployment/checklist/

DEBUG = False

ENVIRONMENT = "production"

DATABASES["default"]["PASSWORD"] = env.str("POSTGRES_PASSWORD")  # noqa: F405

# The web service runs multiple replicas behind a load balancing proxy (no session
# stickiness), so the default per-process LocMemCache would miss on ~(N-1)/N of requests
# (e.g. a search on page 1 warms one replica, page 2 lands on another). The database
# backend shares the cache across all replicas through the Postgres they already use.
# The `django_cache` table is created by `createcachetable` in the compose init service.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "django_cache",
        # One row per cached ranking and query vector; Django's default of 300 entries
        # culls a third of the table at random once it is full, which would evict hot
        # rankings under modest traffic. The TTLs bound the table.
        "OPTIONS": {"MAX_ENTRIES": 2000},
    }
}

STATIC_ROOT = env.str("DJANGO_STATIC_ROOT")

STORAGES["staticfiles"] = {  # noqa: F405
    "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
}

SECURE_SSL_REDIRECT = env.bool("DJANGO_SECURE_SSL_REDIRECT", default=True)

# TLS is terminated by the proxy service. It always sets this header itself, so clients
# can't spoof it.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

email_config = env.dj_email_url("DJANGO_EMAIL_URL")
MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {
            "host": email_config["EMAIL_HOST"],
            "port": email_config.get("EMAIL_PORT", 25),
            "username": email_config.get("EMAIL_HOST_USER"),
            "password": email_config.get("EMAIL_HOST_PASSWORD"),
            "use_tls": email_config.get("EMAIL_USE_TLS", False),
            "use_ssl": email_config.get("EMAIL_USE_SSL", False),
            "timeout": 60,
        },
    },
}
