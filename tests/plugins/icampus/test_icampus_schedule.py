import contextlib
import io
import runpy
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml


class ScheduleInstallTests(unittest.TestCase):
    def test_reinstall_produces_runnable_wrapper_without_executable_bit(self):
        script = Path(__file__).resolve().parents[3] / 'plugins/icampus/schedule.py'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            home = root / 'home'
            home.mkdir()
            (home / 'config.yaml').write_text('cron: {}\n')
            project = root / 'project with spaces'
            interpreter = project / 'run'
            interpreter.parent.mkdir(parents=True)
            interpreter.write_text('#!/bin/bash\nprintf "%s\\n" "$PWD" "$@"\n')
            interpreter.chmod(0o700)
            jobs = types.ModuleType('cron.jobs')
            jobs.get_job = Mock(return_value={'id': '9ac94e057587'})
            jobs.update_job = Mock(side_effect=lambda job_id, values: {'id': job_id, **values})
            jobs.trigger_job = Mock()
            constants = types.ModuleType('hermes_constants')
            constants.get_hermes_home = lambda: home
            with patch.dict(sys.modules, {'cron.jobs': jobs, 'hermes_constants': constants}), \
                 patch.object(sys, 'path', sys.path.copy()), \
                 patch.object(sys, 'argv', [str(script), '--install']), \
                 contextlib.redirect_stdout(io.StringIO()):
                namespace = runpy.run_path(str(script))
                namespace['main'].__globals__['PROJECT'] = project
                namespace['main'].__globals__['ROOT'] = project
                namespace['main'].__globals__['LAUNCHER'] = interpreter
                namespace['main']()
            wrapper = home / 'scripts/icampus-daily.sh'
            self.assertEqual(wrapper.stat().st_mode & 0o111, 0)
            executed = subprocess.run(['bash', str(wrapper)], check=True, capture_output=True, text=True)
            self.assertEqual(executed.stdout.splitlines(), [str(project), '-m', 'plugins.icampus.icampus_briefing'])
            self.assertEqual(yaml.safe_load((home / 'config.yaml').read_text())['cron']['script_timeout_seconds'], 2400)
            self.assertTrue(jobs.update_job.call_args.args[1]['no_agent'])
            jobs.trigger_job.assert_not_called()
