"""Copy into the WSGI file linked from PythonAnywhere's Web tab.

Create the web app with Manual configuration / Python 3.12 and select the
project's .venv. The project .env is loaded by config.settings.
"""
import os
import sys
from pathlib import Path

project = Path.home() / "AI-Manager-backend"
sys.path.insert(0, str(project))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from django.core.wsgi import get_wsgi_application

application = get_wsgi_application()
