"""Local panel process control. No provider, database or private-file discovery.

A launcher is a Python script accepting --port and --access-file. It must serve
in its own process (not detach another server) and write the one-time URL only
to the supplied file. See docs/components/PANEL_CONTROL.md.
"""

import argparse
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
import webbrowser


class ControlError(Exception):
    """Only fixed, public diagnostic messages may be displayed."""


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    argv: tuple[str, ...]
    started_at: str
    birth: str


def _run_windows(script):
    flags = subprocess.CREATE_NO_WINDOW
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
        capture_output=True, timeout=15, creationflags=flags,
        encoding='utf-8', errors='replace',
    )
    if result.returncode:
        raise ControlError('Nie można sprawdzić procesów i portów Windows.')
    try:
        return json.loads(result.stdout.lstrip('\ufeff').strip() or '[]')
    except (ValueError, TypeError):
        raise ControlError('Nie można odczytać informacji o procesach Windows.') from None


def _windows_argv(command):
    argc = ctypes.c_int()
    shell = ctypes.WinDLL('shell32', use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    ptr = shell.CommandLineToArgvW(command, ctypes.byref(argc))
    if not ptr:
        raise ControlError('Nie można sprawdzić polecenia procesu.')
    try:
        return tuple(ptr[i] for i in range(argc.value))
    finally:
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree(ctypes.cast(ptr, ctypes.c_void_p))


def _windows_birth(pid):
    # CIM timestamps round away FILETIME precision. Use the native value for
    # both inspection and termination so a reused PID cannot be accepted.
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.c_void_p] * 4
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        times = [ctypes.c_uint64() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return str(times[0].value)
    finally:
        kernel.CloseHandle(handle)


def inspect_process(pid):
    """Small OS seam: command line and birth identity, never environment."""
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == 'nt':
        before = _windows_birth(pid)
        if before is None:
            return None
        result = _run_windows(
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
            f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}'; "
            "if ($p) { @{pid=[int]$p.ProcessId; command=$p.CommandLine; "
            "started=$p.CreationDate.ToUniversalTime().ToString('o'); "
            "birth=$p.CreationDate.ToFileTimeUtc().ToString()} | ConvertTo-Json -Compress }"
        )
        if not isinstance(result, dict) or not result.get('command'):
            return None
        birth = _windows_birth(pid)
        if birth is None or birth != before:
            return None
        return ProcessInfo(pid, _windows_argv(result['command']), result['started'], birth)
    try:
        proc = Path('/proc') / str(pid)
        before = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        argv = tuple(x.decode('utf-8', errors='replace') for x in
                     (proc / 'cmdline').read_bytes().split(b'\0') if x)
        stat = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        if stat[0] == 'Z' or before[19] != stat[19]:
            return None
        ticks = int(stat[19])
        boot = next(int(line.split()[1]) for line in Path('/proc/stat').read_text().splitlines()
                    if line.startswith('btime '))
        started = datetime.fromtimestamp(boot + ticks / os.sysconf('SC_CLK_TCK'), timezone.utc).isoformat()
        return ProcessInfo(pid, argv, started, str(ticks))
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def inspect_listeners(port):
    """Return (bind address, PID). Refuse inspection failures, not guesswork."""
    if os.name == 'nt':
        result = _run_windows(
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
            f"@(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object LocalPort -eq {port} "
            "| ForEach-Object { @{address=$_.LocalAddress; pid=[int]$_.OwningProcess} }) "
            '| ConvertTo-Json -Compress'
        )
        if isinstance(result, dict):
            result = [result]
        return [(row['address'], int(row['pid'])) for row in result]
    if not Path('/proc/net/tcp').exists():
        raise ControlError('Ten system nie udostępnia obsługiwanej kontroli portów.')
    inodes = {}
    for name in ('tcp', 'tcp6'):
        try:
            lines = (Path('/proc/net') / name).read_text().splitlines()[1:]
        except FileNotFoundError:
            continue
        for line in lines:
            fields = line.split()
            address, raw_port = fields[1].split(':')
            if fields[3] != '0A' or int(raw_port, 16) != port:
                continue
            ip = (socket.inet_ntoa(bytes.fromhex(address)[::-1]) if name == 'tcp'
                  else '::' if int(address, 16) == 0 else 'IPv6')
            inodes[fields[9]] = ip
    owners = {}
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():
            continue
        try:
            for fd in (proc / 'fd').iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if target.startswith('socket:[') and target[8:-1] in inodes:
                    owners[target[8:-1]] = int(proc.name)
        except OSError:
            continue
    return [(address, owners.get(inode)) for inode, address in inodes.items()]


def _healthy(port):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=0.6)
    try:
        connection.request('GET', '/', headers={'Host': f'127.0.0.1:{port}'})
        response = connection.getresponse()
        return response.status == 403
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _launcher_matches(info, launcher, port, access_file=None):
    if not info or len(info.argv) < 2:
        return False
    try:
        interpreters = {Path(sys.executable).resolve(),
                        Path(getattr(sys, '_base_executable', sys.executable)).resolve()}
        if Path(info.argv[0]).resolve() not in interpreters:
            return False
        if Path(info.argv[1]).resolve() != launcher:
            return False
        expected = ['--port', str(port)]
        if list(info.argv[2:4]) != expected:
            return False
        return (access_file is None or (len(info.argv) == 6 and info.argv[4] == '--access-file'
                and Path(info.argv[5]).resolve() == access_file))
    except (OSError, ValueError):
        return False


def _public_line(line):
    # Arbitrary launcher output is untrusted and can contain secrets under any
    # spelling. Allow only exception *types*, never their message or source line.
    match = re.match(r'^(?:builtins\.)?(OSError|RuntimeError|ValueError|TypeError|'
                     r'FileNotFoundError|PermissionError|ImportError|ModuleNotFoundError|'
                     r'SyntaxError|SystemExit|AssertionError|TimeoutError|ConnectionError):', line)
    return (match.group(1) + ': [szczegóły ukryte]') if match else '[treść procesu ukryta]'


def _capture(pipe, path):
    with path.open('a', encoding='utf-8') as output:
        try:
            while True:
                chunk = pipe.readline(4096)
                if not chunk:
                    break
                output.write(_public_line(chunk.rstrip()) + '\n')
                output.flush()
        finally:
            pipe.close()


def _write_record(path, record):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(record), encoding='utf-8')
    temporary.replace(path)


def _python_process(args, **kwargs):
    # Windows venv python.exe is a redirector: its PID does not own the socket.
    # Launch the real interpreter while preserving the venv (and dependencies).
    executable = sys.executable
    if os.name == 'nt':
        executable = getattr(sys, '_base_executable', executable)
        kwargs['env'] = dict(os.environ, __PYVENV_LAUNCHER__=sys.executable)
    return subprocess.Popen([executable, *args], **kwargs)


def _supervise(control, record_path, stdout_path, stderr_path):
    """Keep sanitized pipe readers alive after the short-lived start CLI exits."""
    cancel = record_path.with_suffix('.cancel')
    if cancel.exists():
        return 1
    process = _python_process(
        [str(control.launcher), '--port', str(control.port),
         '--access-file', str(control.access_file)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', errors='replace',
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
    )
    readers = [threading.Thread(target=_capture, args=(pipe, path))
               for pipe, path in ((process.stdout, stdout_path), (process.stderr, stderr_path))]
    try:
        for reader in readers:
            reader.start()
        _write_record(record_path, {'pid': process.pid, 'exit_code': None})
        while process.poll() is None:
            if cancel.exists():
                # The Popen handle belongs to the child we created, not a PID
                # inferred from a port. Also works before publishing its record.
                process.terminate()
                break
            time.sleep(0.1)
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            code = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            code = process.wait(timeout=5)
        for reader in readers:
            if reader.ident is not None:
                reader.join(timeout=5)
    _write_record(record_path, {'pid': process.pid, 'exit_code': code})
    return 0


def _terminate(info):
    """Terminate this birth of this PID, never a reused PID or process tree."""
    if os.name == 'nt':
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.c_void_p] * 4
        kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x1000 | 0x0001 | 0x00100000, False, info.pid)
        if not handle:
            raise ControlError('Nie można bezpiecznie zatrzymać procesu.')
        try:
            times = [ctypes.c_uint64() for _ in range(4)]
            if (not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times))
                    or str(times[0].value) != info.birth):
                raise ControlError('Proces zmienił się; nie został zatrzymany.')
            if not kernel.TerminateProcess(handle, 0):
                raise ControlError('Nie można zatrzymać procesu.')
            if kernel.WaitForSingleObject(handle, 5000) != 0:
                raise ControlError('Proces nie potwierdził zatrzymania.')
        finally:
            kernel.CloseHandle(handle)
        return
    current = inspect_process(info.pid)
    if current != info:
        raise ControlError('Proces zmienił się; nie został zatrzymany.')
    if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
        raise ControlError('System nie pozwala bezpiecznie przypiąć procesu do zatrzymania.')
    fd = os.pidfd_open(info.pid)
    try:
        if inspect_process(info.pid) != info:
            raise ControlError('Proces zmienił się; nie został zatrzymany.')
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        deadline = time.monotonic() + 3
        while inspect_process(info.pid) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        if inspect_process(info.pid) is not None:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)


class PanelControl:
    def __init__(self, *, port, launcher=None, access_file=None, log_dir=None, timeout=12):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ControlError('Podaj port od 1 do 65535.')
        self.port = port
        self.launcher = Path(launcher).resolve() if launcher else None
        self.access_file = Path(access_file).resolve() if access_file else None
        self.log_dir = Path(log_dir).resolve() if log_dir else None
        self.timeout = timeout

    def status(self):
        listeners = inspect_listeners(self.port)
        if not listeners:
            return {'state': 'stopped', 'pid': None, 'started_at': None}
        if len(listeners) != 1 or listeners[0][0] != '127.0.0.1' or not listeners[0][1]:
            return {'state': 'foreign', 'pid': None, 'started_at': None}
        info = inspect_process(listeners[0][1])
        healthy = _healthy(self.port)
        owned = info is not None and (self.launcher is None or
            _launcher_matches(info, self.launcher, self.port, self.access_file))
        return {'state': 'running' if healthy and owned else 'foreign',
                'pid': info.pid if info else None, 'started_at': info.started_at if info else None}

    def start(self):
        if self.launcher is None or self.access_file is None or self.log_dir is None:
            raise ControlError('Start wymaga --launcher, --access-file i --log-dir.')
        if self.launcher.suffix.lower() != '.py' or not self.launcher.is_file():
            raise ControlError('Launcher musi być istniejącym skryptem Python (.py).')
        current = self.status()
        if current['state'] == 'running':
            return current
        if current['state'] != 'stopped':
            raise ControlError('Port zajmuje inny program. Nie został zatrzymany.')
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.access_file.parent.mkdir(parents=True, exist_ok=True)
        # A validated address of a stopped server cannot grant access anymore.
        # Reject foreign/malformed files without removing them.
        if self.access_file.exists():
            self._read_access()
            # Recheck after reading: another program may have taken the port.
            if inspect_listeners(self.port):
                raise ControlError('Port zajmuje inny program. Nie został zatrzymany.')
            self.access_file.unlink()
        stamp = str(time.time_ns())
        stderr_path = self.log_dir / f'panel-{stamp}.stderr.log'
        stdout_path = self.log_dir / f'panel-{stamp}.stdout.log'
        record_path = self.log_dir / f'panel-{stamp}.process.json'
        process = _python_process(
            [str(Path(__file__).resolve()), '_supervise', '--port', str(self.port),
             '--launcher', str(self.launcher), '--access-file', str(self.access_file),
             '--log-dir', str(self.log_dir), '--record-file', str(record_path),
             '--stdout-file', str(stdout_path), '--stderr-file', str(stderr_path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        record = {}
        success = False
        try:
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                if record_path.exists():
                    record = json.loads(record_path.read_text(encoding='utf-8'))
                if process.poll() is not None:
                    break
                current = self.status()
                if current['state'] == 'running' and current['pid'] == record.get('pid'):
                    if self.access_file.is_file():
                        self._read_access()
                        success = True
                        return current
                time.sleep(0.1)
        finally:
            if not success:
                record_path.with_suffix('.cancel').touch()
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    raise ControlError('Nie potwierdzono sprzątnięcia procesu startowego. Nie uruchamiaj kolejnego.') from None
        tail = stderr_path.read_text(encoding='utf-8').splitlines()[-4:] if stderr_path.exists() else []
        diagnostic = '; '.join(tail) or '[brak stderr]'
        if record_path.exists():
            record = json.loads(record_path.read_text(encoding='utf-8'))
        raise ControlError(f"Panel nie wystartował (kod: {record.get('exit_code', process.returncode)}). Koniec stderr: {diagnostic}")

    def stop(self):
        if self.launcher is None:
            raise ControlError('Stop wymaga --launcher.')
        current = self.status()
        if current['state'] == 'stopped':
            return current
        if current['state'] != 'running':
            raise ControlError('Nie potwierdzono właściciela panelu. Żaden proces nie został zatrzymany.')
        info = inspect_process(current['pid'])
        listeners = inspect_listeners(self.port)
        if (not _launcher_matches(info, self.launcher, self.port, self.access_file)
                or listeners != [('127.0.0.1', info.pid)]):
            raise ControlError('Proces lub port zmienił się. Żaden proces nie został zatrzymany.')
        _terminate(info)
        deadline = time.monotonic() + 5
        while inspect_listeners(self.port) and time.monotonic() < deadline:
            time.sleep(0.05)
        if inspect_listeners(self.port):
            raise ControlError('Port nadal jest zajęty. Nie zatrzymano żadnego kolejnego procesu.')
        if self.access_file is not None:
            self.access_file.unlink(missing_ok=True)
        return {'state': 'stopped', 'pid': None, 'started_at': None}

    def _read_access(self):
        if self.access_file is None:
            raise ControlError('Open wymaga --access-file.')
        try:
            with self.access_file.open('r', encoding='utf-8') as handle:
                text = handle.read(4097)
            if len(text) > 4096:
                raise ValueError()
            text = text.strip()
            if text.startswith('{'):
                document = json.loads(text)
                # review_server already writes {"url": ...}; accept that
                # contract directly without modifying the server or launcher.
                if type(document) is not dict or len({'url', 'access_url'} & document.keys()) != 1:
                    raise ValueError()
                value = document.get('url', document.get('access_url'))
            else:
                value = text
            if type(value) is not str or any(ord(c) < 33 or ord(c) == 127 for c in value):
                raise ValueError()
            parsed = urlsplit(value)
            query = parse_qs(parsed.query, strict_parsing=True, max_num_fields=1)
            if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or parsed.port != self.port
                    or parsed.username or parsed.password or parsed.fragment or parsed.path != '/'
                    or set(query) != {'access'} or len(query['access']) != 1 or not query['access'][0]):
                raise ValueError()
            return value
        except (OSError, ValueError, TypeError, AttributeError):
            raise ControlError('Nieprawidłowy lub niedostępny plik dostępu. Adres nie został pokazany.') from None

    def open(self):
        if self.log_dir is None:
            raise ControlError('Open wymaga --log-dir do zapisania użycia adresu.')
        if self.status()['state'] != 'running':
            raise ControlError('Panel nie działa lub nie potwierdzono jego stanu.')
        value = self._read_access()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        marker = self.log_dir / ('opened-' + hashlib.sha256(value.encode()).hexdigest())
        try:
            with marker.open('x', encoding='ascii') as handle:
                handle.write('attempted\n')
        except FileExistsError:
            raise ControlError('Ten adres był już otwierany. Wykonaj stop i start, aby otrzymać nowy.') from None
        try:
            opened = webbrowser.open(value, new=2)
        except Exception:
            raise ControlError('Przeglądarka nie potwierdziła otwarcia. Wykonaj stop i start przed kolejną próbą.') from None
        if not opened:
            raise ControlError('Przeglądarka nie potwierdziła otwarcia. Wykonaj stop i start przed kolejną próbą.')


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    argv = list(sys.argv[1:] if argv is None else argv)
    supervisor = bool(argv and argv[0] == '_supervise')
    if supervisor:
        argv[0] = 'start'
    parser = argparse.ArgumentParser(description='Uruchamianie lokalnego panelu Indavio.')
    parser.add_argument('command', choices=('status', 'start', 'stop', 'open'))
    parser.add_argument('--port', required=True, type=int)
    parser.add_argument('--launcher')
    parser.add_argument('--access-file')
    parser.add_argument('--log-dir')
    if supervisor:
        parser.add_argument('--record-file', required=True)
        parser.add_argument('--stdout-file', required=True)
        parser.add_argument('--stderr-file', required=True)
    args = parser.parse_args(argv)
    try:
        control = PanelControl(port=args.port, launcher=args.launcher, access_file=args.access_file, log_dir=args.log_dir)
        if supervisor:
            return _supervise(control, Path(args.record_file), Path(args.stdout_file), Path(args.stderr_file))
        result = getattr(control, args.command)()
        if args.command == 'open':
            print('Przekazano prywatny adres do przeglądarki. Adres nie jest wyświetlany.')
        elif result['state'] == 'running':
            print(f"Panel działa. PID: {result['pid']}. Uruchomiono: {result['started_at']}.")
        elif result['state'] == 'foreign':
            print('Port jest zajęty, ale nie potwierdzono działającego panelu.')
            return 1
        else:
            print('Panel nie działa.')
        return 0
    except ControlError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError):
        print('Nie można wykonać polecenia. Szczegóły systemowe ukryto dla ochrony danych.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
