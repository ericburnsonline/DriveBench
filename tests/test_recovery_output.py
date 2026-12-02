        except BaseException:
            # Ctrl+C normally reaches PhotoRec through the terminal too.
            # Terminate only the launched process, never the terminal group.
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            raise
        finally:
            proc.stdout.close()
            proc.stderr.close()
            if sys.stdout.isatty() and last_status:
                print()
        print(f'PhotoRec finished (exit code {rc}); error messages captured: {total:,}')
        print('Complete output and error files remain on the archive destination.')
        return {'exit_code': rc, 'error_count': total,
                'error_log': str(error_path),
                'stdout_log': str(stdout_path), 'stderr_log': str(stderr_path)}


def _run_recovery(disk: dict, dest: str, *, image: bool) -> dict:
    disk = _source(disk)
    tool = 'ddrescue' if image else 'photorec'
    package = 'gddrescue' if image else 'testdisk'
    if not shutil.which(tool):
        raise AnalysisError(f'{tool} missing. Install with: sudo apt install {package}')
    destination = _destination_directory(disk, dest)
    _sudo_ready()
    stem = f'{disk.get("record_id") or "unknown-drive"}-{time.strftime("%Y%m%d-%H%M%S")}'
    base = destination / stem
    if image:
        path = base.with_suffix('.img')
        mapfile = base.with_suffix('.map')
        if path.exists() or mapfile.exists():
            raise AnalysisError('Imaging output already exists; choose a fresh destination')
        argv = ['sudo', '-n', 'ddrescue', '-n', str(disk['path']), str(path), str(mapfile)]
    else:
        # CGSecurity adds .1 or later to this base directory automatically.
        if base.exists():
            raise AnalysisError('Recovery output directory already exists')
        argv = ['sudo', '-n', 'photorec', '/d', str(base), '/cmd', str(disk['path']),
                'partition_none,wholespace,search']
    print(f'Writing recovery output ONLY to: {base}')
    if input('Type RECOVER to run the external tool: ').strip() != 'RECOVER':
        raise AnalysisError('Cancelled before starting recovery')
    # Repeat both checks immediately before invoking the external program.
    disk = _source(disk)
    _destination_directory(disk, dest)
    event = store.start_analysis(disk, 'disk_image' if image else 'file_recovery',
                                 {'tool': tool, 'destination': str(base)})
    try:
        if image:
            # Preserve existing interactive ddrescue progress reporting.
            rc = subprocess.run(argv, check=False).returncode
            output = {}
        else:
            output = _run_photorec_captured(argv, base)
            rc = output['exit_code']
        result = {'tool': tool, 'exit_code': rc, 'destination': str(base),
                  'mapfile': str(mapfile) if image else None, **output}
        store.finish_analysis(event, report=result, success=rc == 0)
        if not image and result['error_count']:
            print(f'Captured {result["error_count"]:,} possible error messages. '
                  'These are messages, not necessarily unique disk defects.')
            if sys.stdin.isatty() and input('View captured errors now? (y/N): ').strip().lower() == 'y':
                _show_recovery_errors(Path(result['error_log']))
        return result
    except BaseException as exc:
        store.finish_analysis(event, report={'error': str(exc)[:500], 'destination': str(base)}, success=False)
        raise


def create_image(disk: dict, dest: str) -> dict:
    return _run_recovery(disk, dest, image=True)


def recover_files(disk: dict, dest: str) -> dict:
    return _run_recovery(disk, dest, image=False)


def history_for(disk: dict) -> list[dict]:
    state = store.read_state()
    rid = disk.get('record_id')
    if rid:
        return list(state.get('records', {}).get(rid, {}).get('raw_analysis', []))
    return []  # Anonymous drives need confirmed reattachment; do not guess by /dev/sdX.


def format_summary(result: dict) -> str:
    out = [f'Assessment: {result.get("assessment", "INCOMPLETE / CHECK DETAILS")}',
           f'Examined bytes: {result.get("bytes_examined", 0):,}',
           f'Entire surface read: {"yes" if result.get("fully_scanned") else "no"}',
           f'Zero-filled fraction in examined data: {result.get("zero_fraction_in_examined_bytes")}',
           f'Entropy (sample estimate): {result.get("sample_entropy_bits_per_byte")}',
           'Possible filesystem/partition markers: ' + (', '.join(result.get('structural_markers', [])) or 'none')]
    uniform = result.get('uniform_byte_pattern')
    if uniform:
        status = uniform.get('status')
        pattern = uniform.get('byte_hex')
        if status == 'VERIFIED_FULL_SURFACE':
            out.append(f'Uniform byte pattern: {pattern} - VERIFIED across the entire '
                       f'{uniform.get("bytes_checked", 0):,}-byte readable logical surface')
        elif status == 'SAMPLED_OR_PARTIAL_ONLY':
            out.append(f'Uniform byte pattern: {pattern} in examined data ONLY '
                       '(not verified across the entire disk)')
        elif status == 'NOT_UNIFORM':
            out.append('Uniform byte pattern: NOT UNIFORM across examined data')
        else:
            out.append('Uniform byte pattern: unavailable (no data read)')
    for kind, amount in result.get('file_signature_candidates', {}).items():
        out.append(f'  {kind}: {amount} candidate header(s)')
    out.append(result.get('limitations', 'No findings do not prove a drive has never been used.'))
    return '\n'.join(out)
