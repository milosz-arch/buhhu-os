"""Use only disposable loopback launchers; never the owner's panel or providers."""
import json
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

from buhhu.bd import panel_control as pc


LAUNCHER = '''import argparse, http.server, pathlib, secrets, sys, time
p = argparse.ArgumentParser()
p.add_argument('--port', type=int)
p.add_argument('--access-file')
a = p.parse_args()
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        print('postgresql://secret-user:secret-password@localhost/private', flush=True)
        print('RuntimeError: secret-token http://127.0.0.1/?access=secret', file=sys.stderr, flush=True)
        self.send_response(403)
        self.end_headers()
    def log_message(self, *args): pass
server = http.server.HTTPServer(('127.0.0.1', a.port), Handler)
pathlib.Path(a.access_file).write_text('http://127.0.0.1:%s/?access=%s' % (a.port, secrets.token_urlsafe(32)))
server.serve_forever()
'''


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@pytest.fixture
def control(tmp_path):
    launcher = tmp_path / 'launcher with spaces.py'
    launcher.write_text(LAUNCHER, encoding='utf-8')
    value = pc.PanelControl(port=free_port(), launcher=launcher,
        access_file=tmp_path / 'access.txt', log_dir=tmp_path / 'logs', timeout=30)
    yield value
    if value.status()['state'] == 'running':
        value.stop()


def cli(control, command):
    env = dict(os.environ, PYTHONPATH=str(Path(pc.__file__).resolve().parents[2]))
    return subprocess.run([sys.executable, '-m', 'buhhu.bd.panel_control', command,
        '--port', str(control.port), '--launcher', str(control.launcher),
        '--access-file', str(control.access_file), '--log-dir', str(control.log_dir)],
        capture_output=True, text=True, encoding='utf-8', errors='replace', env=env, timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


def assert_private_absent(text):
    for private in ('secret-token', 'secret-user', 'secret-password', 'postgresql://', '?access=', 'http://'):
        assert private not in text


def test_start_status_idempotent_stop_and_actual_process_identity(control):
    assert control.status()['state'] == 'stopped'
    first = control.start()
    assert first['state'] == 'running' and type(first['pid']) is int and first['started_at']
    info = pc.inspect_process(first['pid'])
    assert pc._launcher_matches(info, control.launcher, control.port, control.access_file)
    assert pc.inspect_listeners(control.port) == [('127.0.0.1', first['pid'])]
    assert control.start() == first
    assert control.stop()['state'] == 'stopped'
    assert pc.inspect_process(first['pid']) is None
    assert not control.access_file.exists()
    assert control.stop()['state'] == 'stopped'


def test_cli_supervisor_keeps_sanitizing_after_start_command_exits(control):
    result = cli(control, 'start')
    assert result.returncode == 0, result.stderr
    assert 'PID:' in result.stdout
    # The start CLI has exited; a later request still produces sanitized logs.
    assert control.status()['state'] == 'running'
    result2 = cli(control, 'status')
    assert result2.returncode == 0
    assert_private_absent(result.stdout + result.stderr + result2.stdout + result2.stderr)
    assert cli(control, 'stop').returncode == 0
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        records = list(control.log_dir.glob('*.process.json'))
        if records and json.loads(records[0].read_text())['exit_code'] is not None:
            break
        time.sleep(0.05)
    assert records and json.loads(records[0].read_text())['exit_code'] is not None
    logs = '\n'.join(path.read_text(encoding='utf-8') for path in control.log_dir.iterdir())
    assert_private_absent(logs)
    assert 'RuntimeError' in logs


def test_foreign_port_is_never_started_over_or_stopped(control):
    # Separate real socket owned by this test process, not by our launcher.
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', control.port))
        sock.listen()
        with pytest.raises(pc.ControlError):
            control.start()
        with pytest.raises(pc.ControlError):
            control.stop()
        assert sock.getsockname()[1] == control.port
        assert pc.inspect_process(os.getpid()) is not None
        assert not control.log_dir.exists()


def test_stop_refuses_different_launcher_and_leaves_server_alive(control, tmp_path):
    first = control.start()
    other = tmp_path / 'different.py'
    other.write_text(LAUNCHER)
    impostor = pc.PanelControl(port=control.port, launcher=other, access_file=control.access_file)
    with pytest.raises(pc.ControlError):
        impostor.stop()
    assert control.status()['pid'] == first['pid']


@pytest.mark.parametrize('script', [
    "raise RuntimeError('secret-token postgresql://secret-password')",
    "import time; time.sleep(60)",
])
def test_crash_or_start_timeout_has_safe_diagnostic_and_no_orphan(control, script):
    control.launcher.write_text(script)
    control.timeout = 2
    with pytest.raises(pc.ControlError) as error:
        control.start()
    assert_private_absent(str(error.value))
    assert 'Panel nie wystartował' in str(error.value)
    records = list(control.log_dir.glob('*.process.json'))
    assert len(records) == 1
    record = json.loads(records[0].read_text())
    assert record['exit_code'] is not None
    assert pc.inspect_process(record['pid']) is None
    assert not pc.inspect_listeners(control.port)
    assert_private_absent('\n'.join(path.read_text() for path in control.log_dir.iterdir()))


def test_open_passes_url_only_to_browser_and_refuses_reuse(control, monkeypatch, capsys):
    control.start()
    browser = Mock(return_value=True)
    monkeypatch.setattr(pc.webbrowser, 'open', browser)
    args = ['open', '--port', str(control.port), '--launcher', str(control.launcher),
        '--access-file', str(control.access_file), '--log-dir', str(control.log_dir)]
    assert pc.main(args) == 0
    browser.assert_called_once_with(control.access_file.read_text(), new=2)
    assert pc.main(args) == 1
    assert browser.call_count == 1
    output = capsys.readouterr()
    assert_private_absent(output.out + output.err)
    assert 'stop i start' in output.err


@pytest.mark.parametrize('value', [
    'https://127.0.0.1:1234/?access=x', 'http://example.invalid/?access=x',
    'http://user:password@127.0.0.1:1234/?access=x', 'http://127.0.0.1:1234/?access=x&extra=y',
    'http://127.0.0.1:1234/?access=x#fragment', 'http://127.0.0.1:1234/other?access=x',
    'http://127.0.0.1:1234/?access=', '{}', '[1]', 'x' * 4097,
    ' ' * 4097 + 'http://127.0.0.1:1234/?access=x',
])
def test_untrusted_access_file_is_rejected_without_disclosing_contents(tmp_path, value):
    path = tmp_path / 'access.txt'
    path.write_text(value)
    control = pc.PanelControl(port=1234, access_file=path)
    with pytest.raises(pc.ControlError) as error:
        control._read_access()
    assert_private_absent(str(error.value))


@pytest.mark.parametrize('key', ['url', 'access_url'])
def test_json_access_file_and_exact_port(tmp_path, key):
    path = tmp_path / 'access.json'
    url = 'http://127.0.0.1:1234/?access=private'
    path.write_text(json.dumps({key: url}))
    assert pc.PanelControl(port=1234, access_file=path)._read_access() == url
    with pytest.raises(pc.ControlError):
        pc.PanelControl(port=1235, access_file=path)._read_access()


@pytest.mark.parametrize('port', [True, 0, -1, 65536, '1234'])
def test_invalid_port_before_process_inspection(port, monkeypatch):
    inspect = Mock(side_effect=AssertionError('must not inspect'))
    monkeypatch.setattr(pc, 'inspect_listeners', inspect)
    with pytest.raises(pc.ControlError):
        pc.PanelControl(port=port)
    inspect.assert_not_called()


def test_missing_parameters_and_stale_access_file_fail_without_launch(control, monkeypatch):
    launch = Mock(side_effect=AssertionError('must not launch'))
    monkeypatch.setattr(pc.subprocess, 'Popen', launch)
    # Avoid Windows inspection, which itself uses a harmless PowerShell process.
    monkeypatch.setattr(pc, 'inspect_listeners', lambda port: [])
    with pytest.raises(pc.ControlError):
        pc.PanelControl(port=control.port).start()
    with pytest.raises(pc.ControlError):
        pc.PanelControl(port=control.port).stop()
    control.access_file.write_text('old private value')
    with pytest.raises(pc.ControlError):
        control.start()
    assert control.access_file.read_text() == 'old private value'
    launch.assert_not_called()


def test_changed_identity_or_port_prevents_termination(control, monkeypatch):
    info = pc.ProcessInfo(123, (sys.executable, str(control.launcher), '--port', str(control.port),
        '--access-file', str(control.access_file)), 'now', 'birth')
    monkeypatch.setattr(control, 'status', lambda: {'state': 'running', 'pid': 123})
    monkeypatch.setattr(pc, 'inspect_process', lambda pid: info)
    monkeypatch.setattr(pc, 'inspect_listeners', lambda port: [('127.0.0.1', 456)])
    terminate = Mock()
    monkeypatch.setattr(pc, '_terminate', terminate)
    with pytest.raises(pc.ControlError):
        control.stop()
    terminate.assert_not_called()


def test_unknown_pid_or_wildcard_listener_never_reports_healthy(control, monkeypatch):
    monkeypatch.setattr(pc, 'inspect_listeners', lambda port: [('0.0.0.0', 123)])
    assert control.status()['state'] == 'foreign'
    monkeypatch.setattr(pc, 'inspect_listeners', lambda port: [('127.0.0.1', 123)])
    monkeypatch.setattr(pc, 'inspect_process', lambda pid: None)
    monkeypatch.setattr(pc, '_healthy', lambda port: True)
    assert control.status()['state'] == 'foreign'


@pytest.mark.parametrize('failure', [False, RuntimeError('secret-token http://private/?access=secret')])
def test_browser_failure_is_safe_and_consumes_attempt(tmp_path, monkeypatch, capsys, failure):
    path = tmp_path / 'access.txt'
    path.write_text('http://127.0.0.1:1234/?access=secret-token')
    control = pc.PanelControl(port=1234, access_file=path, log_dir=tmp_path / 'logs')
    monkeypatch.setattr(pc.PanelControl, 'status', lambda self: {'state': 'running'})
    browser = Mock(side_effect=failure) if isinstance(failure, Exception) else Mock(return_value=False)
    monkeypatch.setattr(pc.webbrowser, 'open', browser)
    args = ['open', '--port', '1234', '--access-file', str(path), '--log-dir', str(control.log_dir)]
    assert pc.main(args) == 1
    assert pc.main(args) == 1
    assert browser.call_count == 1
    output = capsys.readouterr()
    assert_private_absent(output.out + output.err)


def test_supervisor_record_failure_still_terminates_own_child(tmp_path, monkeypatch):
    child = Mock(pid=123, stdout=io.StringIO(''), stderr=io.StringIO(''))
    child.poll.return_value = None
    child.wait.return_value = 1
    monkeypatch.setattr(pc, '_python_process', Mock(return_value=child))
    monkeypatch.setattr(pc, '_write_record', Mock(side_effect=OSError('private')))
    control = pc.PanelControl(port=1234, launcher=tmp_path / 'launcher.py', access_file=tmp_path / 'access')
    with pytest.raises(OSError):
        pc._supervise(control, tmp_path / 'record.json', tmp_path / 'stdout', tmp_path / 'stderr')
    child.terminate.assert_called_once_with()
    child.wait.assert_called_once_with(timeout=5)


def test_restart_after_killed_panel_reuses_paths_with_new_working_access(control, monkeypatch):
    first = control.start()
    old_access = control.access_file.read_text()
    # Simulate a crash: bypass stop(), leaving the access file behind.
    pc._terminate(pc.inspect_process(first['pid']))
    deadline = time.monotonic() + 5
    while pc.inspect_listeners(control.port) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert control.status()['state'] == 'stopped'
    assert control.access_file.read_text() == old_access
    second = control.start()
    assert second['state'] == 'running'
    assert control.access_file.read_text() != old_access
    browser = Mock(return_value=True)
    monkeypatch.setattr(pc.webbrowser, 'open', browser)
    control.open()
    browser.assert_called_once_with(control.access_file.read_text(), new=2)


@pytest.mark.parametrize('kind', ['garbage', 'wrong_port'])
def test_start_preserves_invalid_or_wrong_port_access_file(control, monkeypatch, kind):
    value = ('garbage secret-token' if kind == 'garbage' else
             f'http://127.0.0.1:{1 if control.port != 1 else 2}/?access=secret-token')
    control.access_file.write_text(value)
    launch = Mock(side_effect=AssertionError('must not launch'))
    monkeypatch.setattr(pc, '_python_process', launch)
    with pytest.raises(pc.ControlError):
        control.start()
    assert control.access_file.read_text() == value
    launch.assert_not_called()


def test_foreign_listener_preserves_even_valid_stale_access(control, monkeypatch):
    value = f'http://127.0.0.1:{control.port}/?access=secret-token'
    control.access_file.write_text(value)
    launch = Mock(side_effect=AssertionError('must not launch'))
    monkeypatch.setattr(pc, '_python_process', launch)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', control.port))
        sock.listen()
        with pytest.raises(pc.ControlError):
            control.start()
        assert control.access_file.read_text() == value
        assert sock.getsockname()[1] == control.port
    launch.assert_not_called()
