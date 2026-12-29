"""Local Windows user-bound DPAPI storage. No plaintext token files or logs."""

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import tempfile

from .attio import check_attio, read_attio_objects

TOKEN_PATH = Path(__file__).resolve().parents[3] / '.local' / 'attio-token.win'
RESULT_PATH = TOKEN_PATH.parent / 'attio-last-check.json'


class DataBlob(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_ubyte))]


def _transform(data, *, decrypt=False):
    if os.name != 'nt':
        raise OSError('Windows DPAPI is required')
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                         ctypes.POINTER(DataBlob)]
    function.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(data)
    source = DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = DataBlob()
    try:
        # UI_FORBIDDEN only; LOCAL_MACHINE is intentionally never enabled.
        if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
            raise OSError('Windows credential protection failed')
        if target.cbData > 65536:
            raise OSError('Invalid protected credential size')
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if target.pbData:
            ctypes.memset(target.pbData, 0, target.cbData)
            kernel.LocalFree(ctypes.cast(target.pbData, ctypes.c_void_p))


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def expected_attio_workspace(value=None):
    return (os.environ.get('INDAVIO_ATTIO_WORKSPACE_SLUG', '') if value is None else value).strip()


def store_verified_token(token, workspace=None, *, path=TOKEN_PATH):
    workspace = expected_attio_workspace(workspace)
    if not workspace:
        return {'provider': 'attio', 'ready': False, 'status': 'not_configured'}
    result = check_attio({'INDAVIO_ATTIO_TOKEN': token,
                          'INDAVIO_ATTIO_WORKSPACE_SLUG': workspace})
    if result.get('ready') is not True or result.get('status') != 'identity_verified':
        return result
    payload = json.dumps({'token': token.strip(), 'workspace': workspace}).encode('utf-8')
    encrypted = _transform(payload)
    _atomic_write(path, encrypted)
    return dict(result, credential_storage='saved_windows_dpapi')


def check_saved_token(workspace=None, *, path=TOKEN_PATH, read_objects=False):
    workspace = expected_attio_workspace(workspace)
    if not workspace:
        return {'provider': 'attio', 'ready': False, 'status': 'not_configured'}
    try:
        if path.stat().st_size > 65536:
            raise ValueError('Invalid credential size')
        payload = json.loads(_transform(path.read_bytes(), decrypt=True))
        if not isinstance(payload, dict) or payload.get('workspace') != workspace:
            raise ValueError('Wrong workspace')
        if not isinstance(payload.get('token'), str):
            raise ValueError('Invalid credential')
        env = {'INDAVIO_ATTIO_TOKEN': payload['token'],
               'INDAVIO_ATTIO_WORKSPACE_SLUG': workspace}
        return read_attio_objects(env) if read_objects else check_attio(env)
    except (OSError, ValueError, UnicodeError):
        return {'provider': 'attio', 'ready': False, 'status': 'saved_credential_unavailable'}


def setup_window(*, provider, title, label, store, result_path, success_text):
    import threading
    import tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    root.title(title)
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=24)
    frame.grid()
    ttk.Label(frame, text=label).grid(row=0, column=0, columnspan=2, sticky='w', pady=(0, 12))
    entry = ttk.Entry(frame, show='*', width=58)
    entry.grid(row=1, column=0, sticky='ew', padx=(0, 8))
    paste = ttk.Button(frame, text='Wklej', command=lambda: entry.event_generate('<<Paste>>'))
    paste.grid(row=1, column=1)
    status = tk.StringVar(value='Zapis lokalny, zaszyfrowany dla Twojego konta Windows.')
    ttk.Label(frame, textvariable=status, wraplength=460).grid(row=3, column=0, columnspan=2, sticky='w', pady=(14, 0))
    busy = False

    def finish(result):
        nonlocal busy
        busy = False
        try:
            _atomic_write(result_path, json.dumps(result, sort_keys=True).encode('utf-8'))
        except OSError:
            pass
        if result.get('credential_storage') == 'saved_windows_dpapi':
            status.set(success_text)
            submit.configure(text='Gotowe', state='disabled')
            paste.configure(state='disabled')
        else:
            status.set('Nie zapisano tokenu. Wynik: ' + result.get('status', 'storage_failed'))
            submit.configure(state='normal')
            entry.configure(state='normal')

    def worker(token):
        try:
            result = store(token)
        except Exception:
            result = {'provider': provider, 'ready': False, 'status': 'storage_failed'}
        root.after(0, lambda: finish(result))

    def submit_token():
        nonlocal busy
        if busy:
            return
        token = entry.get()
        entry.delete(0, 'end')
        if not token.strip():
            status.set('Pole jest puste. Wklej token przyciskiem Wklej.')
            return
        busy = True
        entry.configure(state='disabled')
        submit.configure(state='disabled')
        status.set('Sprawdzam konto i zapisuję zaszyfrowany klucz…')
        threading.Thread(target=worker, args=(token,), daemon=True).start()

    submit = ttk.Button(frame, text='Sprawdź i zapisz', command=submit_token)
    submit.grid(row=2, column=0, columnspan=2, sticky='w', pady=(14, 0))
    root.protocol('WM_DELETE_WINDOW', lambda: None if busy else root.destroy())
    entry.focus_set()
    root.mainloop()
    return 0


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Windows-local Attio credential check')
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--check', action='store_true')
    commands.add_argument('--objects', action='store_true', help='Read Attio object configuration only')
    parser.add_argument('--workspace', help='Expected Attio workspace slug (or INDAVIO_ATTIO_WORKSPACE_SLUG)')
    args = parser.parse_args()
    workspace = expected_attio_workspace(args.workspace)
    if not workspace:
        print(json.dumps({'provider': 'attio', 'ready': False, 'status': 'not_configured'}))
        return 2
    if args.check or args.objects:
        result = check_saved_token(workspace, read_objects=args.objects)
        print(json.dumps(result, sort_keys=True))
        return 0 if result['ready'] else 2
    return setup_window(provider='attio', title='Indavio - podłączenie Attio',
                        label='Token Attio tylko do odczytu konfiguracji',
                        store=lambda token: store_verified_token(token, workspace), result_path=RESULT_PATH,
                        success_text='Gotowe: konto Attio potwierdzone. Token zapisany i zaszyfrowany.')


if __name__ == '__main__':
    raise SystemExit(main())
