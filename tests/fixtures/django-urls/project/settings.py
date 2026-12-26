"""Settings of the url fixture: only what the url resolver needs."""
SECRET_KEY = "fixture"
ROOT_URLCONF = "project.urls"
INSTALLED_APPS = ["django.contrib.contenttypes", "django.contrib.auth", "rest_framework"]
