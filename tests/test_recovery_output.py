"""No-disk regression tests for quiet PhotoRec logging and error counts."""
from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from drivebench import raw_analysis as raw


class QuietRecoveryTests(unittest.TestCase):
    def test_captures_both_streams_without_terminal_flooding(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / 'DB-TEST-01'
            script = (
                "import sys\n"
                "sys.stdout.write('Scanning 0\\r')\n"
                "sys.stdout.write('Read error at sector 1\\n')\n"
                "sys.stdout.write('Scanning 1\\r')\n"
                "sys.stderr.write('Failed to read data\\n')\n"
                "sys.stderr.write('Normal status: done\\n')\n"
                "sys.stdout.flush(); sys.stderr.flush()\n"
            )
            console = io.StringIO()
            with redirect_stdout(console):
                result = raw._run_photorec_captured([sys.executable, '-c', script], base)
            self.assertEqual(result['exit_code'], 0)
            self.assertEqual(result['error_count'], 2)
            self.assertIn('Read error at sector 1', Path(result['stdout_log']).read_text())
            self.assertIn('Failed to read data', Path(result['stderr_log']).read_text())
            errors = Path(result['error_log']).read_text()
            self.assertIn('[stdout] Read error at sector 1', errors)
            self.assertIn('[stderr] Failed to read data', errors)
            self.assertNotIn('Normal status', errors)
            self.assertNotIn('Scanning 1', errors)
            self.assertNotIn('Read error at sector 1', console.getvalue())
            self.assertIn('error messages captured: 2', console.getvalue())

    def test_zero_errors_but_nonzero_exit_is_still_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            script = "import sys; sys.stdout.write('Processing...\\n'); sys.exit(7)"
            with redirect_stdout(io.StringIO()):
                result = raw._run_photorec_captured(
                    [sys.executable, '-c', script], Path(folder) / 'job')
            self.assertEqual(result['exit_code'], 7)
            self.assertEqual(result['error_count'], 0)
            self.assertEqual('', Path(result['error_log']).read_text())

    def test_rejects_overwriting_existing_log(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / 'job'
            path = Path(folder) / 'job-photorec-errors.txt'
            path.write_text('previous run')
            with self.assertRaisesRegex(raw.AnalysisError, 'already exist'):
                raw._run_photorec_captured([sys.executable, '-c', 'pass'], base)
            self.assertEqual('previous run', path.read_text())

    def test_progress_status_does_not_count_cumulative_error_total_as_new_events(self):
        self.assertFalse(raw._error_message('Read errors: 123'))
        self.assertFalse(raw._error_message('0 errors'))
        self.assertTrue(raw._error_message('Read error at sector 123'))

    def test_command_failure_is_recorded_in_history_and_logs_survive(self):
        with tempfile.TemporaryDirectory() as folder:
            disk = {'path': '/dev/sdz', 'record_id': 'DB-TEST'}
            fake_result = {'exit_code': 2, 'error_count': 5,
                           'error_log': str(Path(folder) / 'errors.txt'),
                           'stdout_log': str(Path(folder) / 'output.log'),
                           'stderr_log': str(Path(folder) / 'stderr.log')}
            with patch.object(raw, '_source', return_value=disk), \
                 patch.object(raw, '_destination_directory', return_value=Path(folder)), \
                 patch.object(raw, '_sudo_ready'), \
                 patch.object(raw.shutil, 'which', return_value='/usr/bin/photorec'), \
                 patch.object(raw.store, 'start_analysis', return_value={'event_id': 'T'}), \
                 patch.object(raw.store, 'finish_analysis') as finish, \
                 patch('builtins.input', return_value='RECOVER'), \
                 patch.object(raw.sys.stdin, 'isatty', return_value=False), \
                 patch.object(raw, '_run_photorec_captured', return_value=fake_result), \
                 redirect_stdout(io.StringIO()):
                result = raw.recover_files(disk, folder)
            self.assertEqual(2, result['exit_code'])
            self.assertEqual(5, result['error_count'])
            self.assertFalse(finish.call_args.kwargs['success'])
            self.assertEqual(result, finish.call_args.kwargs['report'])

    def test_view_option_uses_pager_or_limits_console_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / 'errors.txt'
            p.write_text('one\ntwo\nthree\n')
            console = io.StringIO()
            with patch.object(raw.shutil, 'which', return_value=None), \
                 redirect_stdout(console):
                raw._show_recovery_errors(p, max_lines=2)
            self.assertIn('one', console.getvalue())
            self.assertIn('two', console.getvalue())
            self.assertIn('further messages', console.getvalue())
            self.assertNotIn('three', console.getvalue())


if __name__ == '__main__':
    unittest.main()
