
"""TestDisk runs safely without a one-hour deep search limit."""
import io
from contextlib import redirect_stdout
import subprocess
import unittest
from unittest.mock import patch

from drivebench import raw_analysis as raw


class TestdiskRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.disk = {'path': '/dev/sdz', 'identity': 'TEST-HW'}

    def test_deep_search_no_automatic_one_hour_timeout(self):
        with patch.object(raw, '_run_diagnostic_command', return_value={'exit_code': 0}) as cmd:
            raw.search_partitions(self.disk, deep=True)
        self.assertIsNone(cmd.call_args.kwargs['timeout'])
        self.assertNotIn('write', ','.join(cmd.call_args.args[2]))

    def test_quick_list_keeps_bounded_timeout(self):
        with patch.object(raw, '_run_diagnostic_command', return_value={'exit_code': 0}) as cmd:
            raw.search_partitions(self.disk, deep=False)
        self.assertEqual(120, cmd.call_args.kwargs['timeout'])

    def test_timeout_marks_incomplete_instead_of_crashing(self):
        timeout = subprocess.TimeoutExpired(['sudo','testdisk'], 120,
                                            output=b'Partial result', stderr=b'no reply')
        with patch.object(raw, '_source', return_value=self.disk), \
             patch.object(raw.shutil, 'which', return_value='/usr/bin/testdisk'), \
             patch.object(raw, '_sudo_ready'), \
             patch.object(raw.store, 'start_analysis', return_value={'event_id':'TEST'}), \
             patch.object(raw.store, 'finish_analysis') as finish, \
             patch.object(raw.subprocess, 'run', side_effect=timeout):
            result = raw._run_diagnostic_command(self.disk, 'testdisk', ['/list', '/dev/sdz'], timeout=120)
        self.assertIsNone(result['exit_code'])
        self.assertTrue(result['timed_out'])
        self.assertIn('Partial result', result['output_excerpt'])
        self.assertIn('no reply', result['stderr_excerpt'])
        self.assertFalse(finish.call_args.kwargs['success'])

    def test_ctrl_c_marks_incomplete_and_returns_to_menu(self):
        with patch.object(raw, '_source', return_value=self.disk), \
             patch.object(raw.shutil, 'which', return_value='/usr/bin/testdisk'), \
             patch.object(raw, '_sudo_ready'), \
             patch.object(raw.store, 'start_analysis', return_value={'event_id':'TEST'}), \
             patch.object(raw.store, 'finish_analysis') as finish, \
             patch.object(raw.subprocess, 'run', side_effect=KeyboardInterrupt), \
             redirect_stdout(io.StringIO()):
            result = raw._run_diagnostic_command(self.disk, 'testdisk', ['/cmd','/dev/sdz','analyze,search'], timeout=None)
        self.assertTrue(result['interrupted'])
        self.assertFalse(finish.call_args.kwargs['success'])

    def test_completed_search_preserves_success_status(self):
        with patch.object(raw, '_source', return_value=self.disk), \
             patch.object(raw.shutil, 'which', return_value='/usr/bin/testdisk'), \
             patch.object(raw, '_sudo_ready'), \
             patch.object(raw.store, 'start_analysis', return_value={'event_id':'TEST'}), \
             patch.object(raw.store, 'finish_analysis') as finish, \
             patch.object(raw.subprocess, 'run', return_value=subprocess.CompletedProcess([],0,'OK','')), \
             redirect_stdout(io.StringIO()):
            result = raw._run_diagnostic_command(self.disk, 'testdisk', ['/cmd','/dev/sdz','analyze,search'], timeout=None)
        self.assertEqual(0, result['exit_code'])
        self.assertFalse(result['timed_out'])
        self.assertTrue(finish.call_args.kwargs['success'])
