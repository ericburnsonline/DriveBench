"""Read-only evidence scanning and controlled third-party recovery helpers.

No source-device writes are issued by this module. Found signatures are
candidates, not proof of complete or recoverable files. No user file data is
saved in DriveBench's history.
"""
from __future__ import annotations

import collections
import selectors
import sys
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

from . import diagnostics, inventory, processing, store

MIB = 1024 * 1024
CHUNK = 4 * MIB
SIGNATURES = {
    'JPEG': b'\xff\xd8\xff',
    'PNG': b'\x89PNG\r\n\x1a\n',
    'PDF': b'%PDF-',
    'ZIP/DOCX/XLSX': b'PK\x03\x04',
    'GIF': b'GIF8',
    'ELF executable': b'\x7fELF',
    'SQLite': b'SQLite format 3\x00',
    'gzip': b'\x1f\x8b\x08',
    'RAR': b'Rar!\x1a\x07',
}
TAIL = max(map(len, SIGNATURES.values())) - 1


class AnalysisError(RuntimeError):
    pass


def _source(disk: dict) -> dict:
    """Revalidate a whole disk and block protected/excluded devices.

    Unlike processing.preflight, read-only analysis tolerates mounted source
    partitions, read-only media and flash devices. The user still cannot scan
    a system disk or excluded controller via this menu.
    """
    inventory_data = inventory.discover()
    found = [d for d in inventory_data['disks'] if d.get('path') == disk.get('path')]
    if len(found) != 1 or not processing._same(disk, found[0]):
        raise AnalysisError('Drive disappeared or changed. Return to Scan and reselect it.')
    current = found[0]
    # Preserve only a previously operator-confirmed, in-session manual binding.
    if disk.get('operator_bound_session') and disk.get('manual_record_id') and not current.get('identity'):
        try:
            store.confirm_manual_attachment(current, disk['manual_record_id'])
        except ValueError as exc:
            raise AnalysisError(f'Manual drive record no longer matches: {exc}') from exc
        current['operator_bound_session'] = True
        current['manual_record_id'] = disk['manual_record_id']
        current['record_id'] = disk['manual_record_id']
    elif disk.get('record_id') and disk.get('identity') and current.get('identity') == disk['identity']:
        current['record_id'] = disk['record_id']
    cfg = store.read_config()
    if current.get('system_reasons'):
        raise AnalysisError('SYSTEM disk is protected from raw analysis')
    if current.get('identity') and current['identity'] in cfg.get('ignored_drives', []):
        raise AnalysisError('Disk excluded in configuration')
    if current.get('slot') and current['slot'] in cfg.get('ignored_slots', []):
        raise AnalysisError('Connection slot excluded in configuration')
    if current.get('controller_id') and current['controller_id'] in cfg.get('ignored_controllers', []):
        raise AnalysisError('Controller excluded in configuration')
    if any('Suspicious SCSI enumeration:' in w for w in inventory_data.get('warnings', [])) and current.get('hctl'):
        raise AnalysisError('Suspicious SCSI enumeration; resolve possible ID conflict first')
    if int(current.get('size') or 0) <= 0:
        raise AnalysisError('Drive has unknown or zero capacity')
    try:
        diagnostics.checked_device(current['path'])
    except (OSError, diagnostics.DiagnosticError) as exc:
        raise AnalysisError(str(exc)) from exc
    return current


def _sudo_ready():
    if not shutil.which('sudo'):
        raise AnalysisError('sudo missing: sudo apt install sudo')
    try:
        rc = subprocess.run(['sudo', '-v'], timeout=45, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AnalysisError(f'Unable to authorize read-only access: {exc}') from exc
    if rc:
        raise AnalysisError('sudo authentication failed; scan not started')


def _ensure_dd():
    if not shutil.which('dd'):
        raise AnalysisError('dd missing. Install with: sudo apt install coreutils')


def _dd_read(device: str, start: int, length: int) -> bytes:
    """Read a bounded slice of the raw device with root *read* permissions."""
    argv = ['sudo', '-n', 'dd', 'if=' + device, 'bs=1M',
            f'skip={start}', f'count={length}', 'iflag=skip_bytes,count_bytes', 'status=none']
    try:
        cp = subprocess.run(argv, capture_output=True, check=False, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AnalysisError(f'Raw sample read failed at byte {start}: {exc}') from exc
    if cp.returncode or len(cp.stdout) != length:
        raise AnalysisError(f'Sample read incomplete at byte {start}: {cp.stderr.decode(errors="replace")[-250:]}')
    return cp.stdout


def sample_spans(size: int, length: int = CHUNK) -> list[tuple[int, int]]:
    """Spread samples across the surface; don't overlap on tiny drives."""
    if size <= 0:
        return []
    n = min(size, length)
    offsets = {round((size - n) * f) for f in (0, .25, .5, .75, 1)}
    spans = []
    for p in sorted(offsets):
        if spans and p < spans[-1][0] + spans[-1][1]:
            # Already covered, or partly covered, by a prior sample.
            left = spans[-1][0] + spans[-1][1]
            if left >= p + n:
                continue
            spans.append((left, p + n - left))
        else:
            spans.append((p, n))
    return spans


def _structures(prefix: bytes) -> list[str]:
    findings = []
    if len(prefix) >= 512 and prefix[510:512] == b'\x55\xaa':
        table = prefix[446:510]
        entries = [table[i:i + 16] for i in range(0, 64, 16)]
        if any(x[4] != 0 and int.from_bytes(x[12:16], 'little') > 0 for x in entries):
            findings.append('Possible MBR partition entries')
    if len(prefix) >= 520 and prefix[512:520] == b'EFI PART':
        findings.append('GPT header at LBA 1')
    if len(prefix) >= 1082 and prefix[1080:1082] == b'\x53\xef':
        findings.append('Possible ext2/3/4 superblock (whole-device)')
    if len(prefix) >= 1030 and prefix[1024:1026] in (b'H+', b'HX', b'BD'):
        findings.append('Possible Apple HFS/HFS+ signature (whole-device)')
    if len(prefix) >= 90:
        if prefix[3:11] == b'NTFS    ':
            findings.append('NTFS boot-sector marker (whole-device)')
        if prefix[3:11] == b'EXFAT   ':
            findings.append('exFAT boot-sector marker (whole-device)')
        if b'FAT32' in prefix[82:90] or b'FAT16' in prefix[54:62] or b'FAT12' in prefix[54:62]:
            findings.append('FAT boot-sector marker (whole-device)')
    return findings


class EvidenceCounter:
    def __init__(self):
        self.counts = collections.Counter()
        self.zero_bytes = 0
        self.bytes_read = 0
        self.frequency = collections.Counter()
        self._tail = b''
        self.first_offsets: dict[str, list[int]] = {}
        # Track one constant byte across *every* byte passed to feed().
        # A quick scan can only establish uniformity in its sampled regions;
        # a completed full scan can verify the entire readable logical disk.
        self._uniform_byte: int | None = None
        self._uniform_possible = True

    def feed(self, data: bytes, start: int, *, contiguous: bool):
        previous = self._tail if contiguous else b''
        merged = previous + data
        base = start - len(previous)
        for name, sig in SIGNATURES.items():
            # Include signatures spanning a read boundary, but don't recount
            # those entirely within the previous block.
            from_index = max(0, len(previous) - len(sig) + 1)
            at = merged.find(sig, from_index)
            while at != -1:
                self.counts[name] += 1
                off = base + at
                first = self.first_offsets.setdefault(name, [])
                if len(first) < 8:
                    first.append(off)
                at = merged.find(sig, at + 1)
        self._tail = merged[-TAIL:] if TAIL else b''
        self.zero_bytes += data.count(b'\0')
        # bytes.count() does the byte-comparison work in C; unlike testing
        # sampled sectors, this checks every byte of each streamed block.
        if data and self._uniform_possible:
            if self._uniform_byte is None:
                self._uniform_byte = data[0]
            if data.count(bytes((self._uniform_byte,))) != len(data):
                self._uniform_possible = False
        self.bytes_read += len(data)
        self.frequency.update(data)

    def result(self, size: int, mode: str, coverage: list[list[int]], structures: list[str], complete: bool) -> dict:
        entropy = 0.0
        if self.bytes_read:
            for count in self.frequency.values():
                p = count / self.bytes_read
                entropy -= p * math.log2(p)
        has_evidence = bool(structures or self.counts)
        fully_scanned = bool(complete and mode == 'full' and size > 0 and self.bytes_read == size)
        if not self.bytes_read:
            uniform = {'status': 'NO_DATA', 'byte_hex': None, 'bytes_checked': 0}
        elif not self._uniform_possible:
            uniform = {'status': 'NOT_UNIFORM', 'byte_hex': None, 'bytes_checked': self.bytes_read}
        else:
            uniform = {
                'status': 'VERIFIED_FULL_SURFACE' if fully_scanned else 'SAMPLED_OR_PARTIAL_ONLY',
                'byte_hex': f'0x{self._uniform_byte:02X}',
                'bytes_checked': self.bytes_read,
            }
        return {
            'mode': mode, 'disk_size_bytes': size,
            'bytes_examined': self.bytes_read,
            'coverage_ranges': coverage,
            'fully_scanned': fully_scanned,
            'uniform_byte_pattern': uniform,
            'zero_fraction_in_examined_bytes': round(self.zero_bytes / self.bytes_read, 6) if self.bytes_read else None,
            'sample_entropy_bits_per_byte': round(entropy, 3),
            'file_signature_candidates': dict(sorted(self.counts.items())),
            'first_signature_offsets_bytes': self.first_offsets,
            'structural_markers': structures,
            'assessment': ('EVIDENCE_DETECTED' if has_evidence else
                           'NO_RECOGNIZABLE_EVIDENCE_DETECTED' if fully_scanned else 'INCONCLUSIVE_SAMPLED_ONLY'),
            'limitations': ('Signature candidates can be false positives, fragments, or embedded content; '
                            'not necessarily complete files. No matches cannot prove unused/erased. '
                            'High entropy alone cannot prove encryption or wiping. '
                            'A uniform byte pattern does not establish how or why the data was written, '
                            'nor certify that the disk was securely sanitized.'),
        }


def _run_full_scan(device: str, size: int, sink: EvidenceCounter, on_progress=None) -> tuple[int, str, bytes]:
    argv = ['sudo', '-n', 'dd', 'if=' + device, 'bs=4M', 'status=none']
    with __import__('tempfile').TemporaryFile(mode='w+b') as errors:
        # Keep the same login session/controlling TTY as `sudo -v` in
        # _sudo_ready(). Creating a new session here can make sudo -n lose
        # access to the already-authenticated sudo timestamp.
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=errors)
        assert p.stdout is not None
        pos = 0
        progress_mark = 0
        prefix = b''
        try:
            while True:
                block = p.stdout.read(CHUNK)
                if not block:
                    break
                if pos == 0:
                    prefix = block[:2048]
                sink.feed(block, pos, contiguous=True)
                pos += len(block)
                if pos // (256 * MIB) > progress_mark:
                    progress_mark = pos // (256 * MIB)
                    if on_progress:
                        on_progress(pos)
                    print(f'  Read {pos / (1024 ** 3):.2f} GiB of {size / (1024 ** 3):.2f} GiB', flush=True)
            rc = p.wait()
        except BaseException:
            # The process is NOT in its own group; killpg() would risk
            # terminating DriveBench and the invoking terminal too.
            # sudo forwards termination to its child on supported systems.
            if p.poll() is None:
                p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            raise
        finally:
            p.stdout.close()
        errors.seek(0)
        err = errors.read(2048).decode('utf-8', 'replace')
        return rc, err, prefix


def scan(disk: dict, *, full: bool) -> dict:
    disk = _source(disk)
    _ensure_dd()
    _sudo_ready()
    record = store.start_analysis(disk, 'full_scan' if full else 'quick_scan',
                                  {'disk_size_bytes': int(disk['size'])})
    count = EvidenceCounter()
    regions: list[list[int]] = []
    size = int(disk['size'])
    try:
        if full:
            print('Read-only full-surface scan started. Ctrl+C interrupts; unfinished scans stay marked incomplete.')
            rc, err, prefix = _run_full_scan(disk['path'], size, count,
                on_progress=lambda pos: store.update_analysis(record, {'bytes_examined_so_far': pos}))
            regions = [[0, count.bytes_read]]
            if rc or count.bytes_read != size:
                raise AnalysisError(f'Full scan incomplete; read {count.bytes_read} of {size} bytes; dd: {err[:300]}')
        else:
            print('Quick scan samples five regions only; no findings is NOT proof of unused media.')
            prefix = b''
            previous_end = -1
            for off, n in sample_spans(size):
                part = _dd_read(disk['path'], off, n)
                if off == 0:
                    prefix = part[:2048]
                count.feed(part, off, contiguous=(off == previous_end))
                previous_end = off + n
                regions.append([off, n])
        # A USB bridge could have re-enumerated while the read was running.
        _source(disk)
        report = count.result(size, 'full' if full else 'quick', regions, _structures(prefix), full)
        store.finish_analysis(record, report=report, success=True)
        return report
    except BaseException as exc:
        store.finish_analysis(record, report={'bytes_examined': count.bytes_read,
                              'error': str(exc)[:500]}, success=False)
        raise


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


def _destination_directory(disk: dict, dest: str) -> Path:
    """Fail closed unless dest is on a mounted *different* block device.

    The mount source's lsblk ancestor chain must not include the source disk.
    This deliberately excludes tmpfs/overlay/network destinations in v0.4.2.
    """
    base = Path(dest).expanduser().resolve(strict=True)
    if not base.is_dir() or not os.access(base, os.W_OK | os.X_OK):
        raise AnalysisError('Destination must be an existing writable directory')
    if not shutil.which('findmnt') or not shutil.which('lsblk'):
        raise AnalysisError('Destination safety checks need util-linux (findmnt and lsblk)')
    cp = subprocess.run(['findmnt', '-T', str(base), '-n', '-o', 'SOURCE'],
                        capture_output=True, text=True, check=False, timeout=10)
    mount_source = cp.stdout.strip().splitlines()[0] if cp.stdout.strip() else ''
    mount_source = mount_source.split('[', 1)[0]
    if cp.returncode or not mount_source.startswith('/dev/'):
        raise AnalysisError('Cannot verify a local block-device destination; choose another mounted disk')
    origin = diagnostics.checked_device(disk['path'])
    destination_block = diagnostics.checked_device(mount_source)
    ancestry = subprocess.run(['lsblk', '-rn', '-s', '-o', 'MAJ:MIN', destination_block],
                              capture_output=True, text=True, check=False, timeout=10)
    if ancestry.returncode or not ancestry.stdout.strip():
        raise AnalysisError('Unable to verify destination device ancestry')
    source_dev = os.stat(origin).st_rdev
    source_id = f'{os.major(source_dev)}:{os.minor(source_dev)}'
    if source_id in set(ancestry.stdout.split()):
        raise AnalysisError('Destination resides on the source disk! Choose a different physical disk.')
    return base


# PhotoRec may send errors to stdout as well as stderr. Capture both in
# private files rather than allowing its control sequences and diagnostics to
# repaint the DriveBench terminal. Counts are diagnostic *messages*, not a
# count of damaged sectors or files: a tool can report one fault many times.
_RECOVERY_ERROR = re.compile(
    r"\b(?:error|failed|failure|cannot|can't|unable|i/o|unreadable|"
    r"corrupt(?:ed|ion)?|permission denied|timed out)\b", re.IGNORECASE)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _error_message(text: str) -> bool:
    """Identify likely diagnostics, excluding repeated '0 errors' status lines."""
    if re.search(r"\b(?:no|zero|0)\s+(?:read\s+)?errors?\b", text, re.IGNORECASE):
        return False
    if re.search(r"\b(?:read\s+)?errors?\s*:\s*0\b", text, re.IGNORECASE):
        return False
    # An updating progress counter is not one new error event per redraw.
    if re.fullmatch(r".*\b(?:read\s+)?errors?\s*:\s*[0-9]+\s*", text,
                    re.IGNORECASE):
        return False
    return bool(_RECOVERY_ERROR.search(text))


def _show_recovery_errors(error_path: Path, *, max_lines: int = 60) -> None:
    """Use a pager for long logs instead of flooding the terminal again."""
    if shutil.which('less') and sys.stdin.isatty():
        subprocess.run(['less', '--', str(error_path)], check=False)
        return
    with error_path.open('r', encoding='utf-8', errors='replace') as stream:
        for index, line in enumerate(stream):
            if index >= max_lines:
                print(f'... further messages in {error_path}')
                break
            print(line.rstrip('\n'))


def _run_photorec_captured(argv: list[str], base: Path) -> dict:
    """Stream PhotoRec output to files, updating one terminal status line.

    Neither child output stream is inherited by the terminal. Pipes are drained
    concurrently to prevent PhotoRec from blocking on a full pipe, and output
    is written incrementally to avoid unbounded memory growth on long runs.
    """
    stdout_path = base.parent / f'{base.name}-photorec-output.log'
    stderr_path = base.parent / f'{base.name}-photorec-stderr.log'
    error_path = base.parent / f'{base.name}-photorec-errors.txt'
    paths = (stdout_path, stderr_path, error_path)
    if any(path.exists() for path in paths):
        raise AnalysisError('Recovery logs already exist; choose a fresh output location')

    import contextlib
    with contextlib.ExitStack() as stack:
        out_file = stack.enter_context(stdout_path.open('xb'))
        err_file = stack.enter_context(stderr_path.open('xb'))
        matched = stack.enter_context(error_path.open('x', encoding='utf-8'))
        for path in paths:
            path.chmod(0o600)  # Recovery logs may include private filenames.
        print('PhotoRec messages are being saved, not printed to the terminal.')
        print('Full output:', stdout_path)
        print('Diagnostic output:', stderr_path)
        print('Filtered error messages:', error_path)

        start = time.monotonic()
        total = 0
        last_status = ''
        pending = {'stdout': bytearray(), 'stderr': bytearray()}

        def show_status(force: bool = False) -> None:
            nonlocal last_status
            if not sys.stdout.isatty():
                return
            secs = int(time.monotonic() - start)
            status = (f'PhotoRec running | {secs // 3600:02d}:'
                      f'{secs % 3600 // 60:02d}:{secs % 60:02d} elapsed | '
                      f'Error messages: {total:,}')
            if force or status != last_status:
                # Erase only this status line, never the entire terminal.
                print('\r' + status + ' ' * max(0, len(last_status) - len(status)),
                      end='', flush=True)
                last_status = status

        def handle_record(which: str, raw_line: bytes) -> None:
            nonlocal total
            if not raw_line.strip():
                return
            text = raw_line.decode('utf-8', errors='replace')
            text = _ANSI_ESCAPE.sub('', text)
            text = ''.join(ch if ch == '\t' or ch.isprintable() else ' ' for ch in text)
            if _error_message(text):
                total += 1
                # Truncate one extremely long message, not the entire output.
                matched.write(f'[{which}] {text[:4096]}\n')
                matched.flush()
                show_status(force=True)

        # This process remains in the user's sudo-authenticated terminal
        # session, matching the established behavior of the raw scan path.
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                bufsize=0)
        assert proc.stdout is not None and proc.stderr is not None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ, ('stdout', out_file))
                selector.register(proc.stderr, selectors.EVENT_READ, ('stderr', err_file))
                show_status(force=True)
                while selector.get_map():
                    for key, _ in selector.select(timeout=1):
                        stream, destination = key.data
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        destination.write(chunk)
                        destination.flush()
                        buffered = pending[stream]
                        # Both CR and LF are record separators: PhotoRec uses
                        # CR for progress updates, sometimes interleaved with errors.
                        buffered.extend(chunk)
                        segments = re.split(br'[\r\n]', buffered)
                        pending[stream] = bytearray(segments.pop())
                        for entry in segments:
                            handle_record(stream, entry)
                        # Bound per-stream memory even if a program emits a
                        # giant record with no newline or carriage return.
                        if len(pending[stream]) > 65536:
                            handle_record(stream, pending[stream])
                            pending[stream].clear()
                    show_status()
            for stream, buffered in pending.items():
                if buffered:
                    handle_record(stream, buffered)
            rc = proc.wait()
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
