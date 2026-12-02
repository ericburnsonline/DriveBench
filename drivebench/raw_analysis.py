
def _diagnostic_excerpt(text, limit: int) -> str:
    """Handle both str and bytes; TimeoutExpired may return bytes."""
    if text is None:
        return ''
    if isinstance(text, bytes):
        text = text.decode('utf-8', errors='replace')
    return str(text)[:limit]


def _run_diagnostic_command(disk: dict, program: str, args: list[str],
                            *, timeout: int | None = 1800) -> dict:
    disk = _source(disk)
    if not shutil.which(program):
        raise AnalysisError(f'{program} missing. Install: sudo apt install testdisk')
    _sudo_ready()
    op = store.start_analysis(disk, 'partition_search',
                              {'tool': program, 'timeout_seconds': timeout})
    try:
        # Commands specified by DriveBench do NOT include partition table writes.
        # An unlimited deep search may take hours; Ctrl+C is still available.
        if timeout is None:
            print('TestDisk deep search has no automatic time limit. '
                  'Press Ctrl+C to interrupt; unfinished work stays INCOMPLETE.', flush=True)
        cp = subprocess.run(['sudo', '-n', program] + args, capture_output=True,
                            text=True, errors='replace', check=False, timeout=timeout)
        result = {'tool': program, 'exit_code': cp.returncode,
                  'output_excerpt': cp.stdout[:12000],
                  'stderr_excerpt': cp.stderr[:1000],
                  'timed_out': False, 'interrupted': False}
        store.finish_analysis(op, report=result, success=cp.returncode == 0)
        return result
    except subprocess.TimeoutExpired as exc:
        # A timeout is an incomplete attempt, not a disk-test failure.
        # subprocess.run has already terminated the invoked process; check
        # for stray TestDisk children before starting another scan.
        result = {'tool': program, 'exit_code': None, 'timed_out': True,
                  'interrupted': False, 'timeout_seconds': timeout,
                  'output_excerpt': _diagnostic_excerpt(exc.stdout, 12000),
                  'stderr_excerpt': (
                      f'{program} exceeded its {timeout}-second limit. '
                      'Search INCOMPLETE; check for remaining TestDisk processes '
                      'before restarting. ' + _diagnostic_excerpt(exc.stderr, 700))[:1000]}
        store.finish_analysis(op, report=result, success=False)
        return result
    except KeyboardInterrupt:
        result = {'tool': program, 'exit_code': None, 'timed_out': False,
                  'interrupted': True, 'output_excerpt': '',
                  'stderr_excerpt': ('Search interrupted by operator. Results '
                                     'INCOMPLETE; check for remaining TestDisk '
                                     'processes before restarting.')}
        store.finish_analysis(op, report=result, success=False)
        print('\nTestDisk search interrupted. Returning to DriveBench menu.', flush=True)
        return result
    except BaseException as exc:
        store.finish_analysis(op, report={'error': str(exc)[:500]}, success=False)
        raise


def search_partitions(disk: dict, *, deep: bool = False) -> dict:
    if deep:
        return _run_diagnostic_command(disk, 'testdisk',
                                       ['/cmd', disk['path'], 'analyze,search'], timeout=None)
    return _run_diagnostic_command(disk, 'testdisk', ['/list', disk['path']], timeout=120)
