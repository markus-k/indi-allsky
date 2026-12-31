import json
import os
import subprocess
import sys
from importlib.machinery import PathFinder
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def run_python(tmp_path):
    def _run(code):
        config_file = tmp_path / 'flask.json'
        config_file.write_text(json.dumps({
            'SECRET_KEY': 'test',
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///{0:s}/test.sqlite'.format(str(tmp_path)),
            'MIGRATION_FOLDER': str(tmp_path / 'migrations'),
        }))

        env = dict(
            os.environ,
            PYTHONPATH=str(REPO),
            INDI_ALLSKY_FLASK_CONFIG=str(config_file),
            GUNICORN_ERROR_LOG_HANDLER='wsgi',
        )
        result = subprocess.run(
            [sys.executable, '-c', code],
            cwd=str(tmp_path),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout
        return result.stdout.splitlines()

    return _run


@pytest.mark.parametrize('module', ['allsky', 'capture', 'image', 'video', 'sensor', 'uploader', 'config'])
def test_capture_processes_do_not_import_web_ui(run_python, module):
    # sys.modules contains a mock of PyIndi, which is not available in the new process
    if module == 'capture' and not PathFinder.find_spec('PyIndi'):
        pytest.skip('PyIndi not installed')

    lines = run_python(
        'import sys, indi_allsky.{0:s}\n'
        'names = ("views", "auth_views", "syncapi_views", "actionapi_views", "forms", "oidc")\n'
        'print([n for n in names if "indi_allsky.flask." + n in sys.modules])'.format(module)
    )
    assert lines[-1] == '[]'


def test_database_and_web_app_work_in_same_process(run_python):
    # the web ui imports some of the capture modules
    lines = run_python(
        'from indi_allsky.flask import create_app, db\n'
        'from indi_allsky.flask.models import IndiAllSkyDbStateTable as State\n'
        'app = create_app(web=False)\n'
        'with app.app_context():\n'
        '    db.create_all()\n'
        '    print(State.query.count(), db.session.execute(db.text("PRAGMA busy_timeout")).scalar(), len(app.blueprints))\n'
        'web = create_app()\n'
        'with web.app_context():\n'
        '    print(State.query.count(), web.jinja_env.filters["basename"]("/a/b.jpg"), len(web.blueprints))\n'
    )
    assert lines[-2:] == ['0 20000 0', '0 b.jpg 4']
