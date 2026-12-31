import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def run_python(tmp_path):
    def _run(*args):
        config = {
            'SECRET_KEY': 'test',
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///{0:s}/test.sqlite'.format(str(tmp_path)),
            'MIGRATION_FOLDER': str(tmp_path / 'migrations'),
        }

        config_file = tmp_path / 'flask.json'
        config_file.write_text(json.dumps(config))

        env = dict(
            os.environ,
            PYTHONPATH=str(REPO),
            FLASK_APP='indi_allsky.flask:create_app()',
            INDI_ALLSKY_FLASK_CONFIG=str(config_file),
            GUNICORN_ERROR_LOG_HANDLER='wsgi',
        )
        return subprocess.run(
            [sys.executable, *args],
            cwd=str(tmp_path),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )

    return _run


def test_alembic_is_only_imported_by_flask_command(run_python):
    result = run_python('-c', 'import sys; from indi_allsky.flask import create_app; create_app(); print("alembic" in sys.modules)')
    assert result.returncode == 0, result.stdout
    assert result.stdout.splitlines()[-1] == 'False'


def test_flask_db_commands(run_python):
    # same commands as setup.sh
    for args in (['init'], ['revision', '--autogenerate'], ['upgrade', 'head'], ['current'], ['check']):
        result = run_python('-m', 'flask', 'db', *args)
        assert result.returncode == 0, result.stdout
