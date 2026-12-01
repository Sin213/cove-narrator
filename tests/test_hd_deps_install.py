import io
import shutil
import subprocess
import sys
import threading
import types
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtCore import QCoreApplication, QEvent

from src.tabs import clone_tab as tabmod
from src.engine import clone_tts as engine


@pytest.fixture
def setup(monkeypatch, tmp_path, app):
    monkeypatch.setattr(tabmod.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000, raising=False)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'Cove.exe'))
    (tmp_path / 'portable.marker').touch()
    monkeypatch.setattr(tabmod, '_hd_log', lambda msg: None)
    monkeypatch.setattr(QMessageBox, 'exec', lambda self: QMessageBox.Ok)
    monkeypatch.setattr(tabmod, '_ensure_hd_deps_on_path', lambda: None)
    for name in ('torch', 'transformers', 'huggingface_hub'):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    widget = tabmod.CloneTab(None, tabmod.AudioPlayer())
    original_start = tabmod.QThread.start
    def start(worker):
        worker.results = []
        worker.succeeded.connect(lambda: worker.results.append('success'))
        worker.error.connect(lambda msg: worker.results.append(msg))
        original_start(worker)
    for cls in (tabmod._HDDepsInstallWorker, tabmod._HDDownloadWorker):
        monkeypatch.setattr(cls, 'start', start)
    yield app, widget, tmp_path
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.fixture(scope='session')
def app():
    application = QApplication.instance() or QApplication([])
    yield application


class Process:
    def __init__(self, code=0):
        self.returncode = code

    def poll(self):
        return self.returncode

    def wait(self, **kwargs):
        return self.returncode


def complete(app, worker):
    assert worker.wait(5000), 'worker failed to terminate'
    for _ in range(10):
        app.processEvents()
    assert worker.isFinished()
    return worker.results


@pytest.mark.parametrize('failure', ['bootstrap', 'pip', 'imports', 'missing', 'success'])
def test_install_terminal_status(setup, monkeypatch, failure):
    app, widget, root = setup
    def find(self):
        if failure == 'bootstrap':
            raise RuntimeError('runtime download failed: offline')
        if failure == 'missing':
            return None
        return ['controlled-pip']
    monkeypatch.setattr(tabmod._HDDepsInstallWorker, '_find_pip', find)
    commands = []
    def popen(cmd, **kwargs):
        commands.append(cmd)
        return Process(3 if failure == 'pip' else 0)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    if failure == 'imports':
        monkeypatch.setitem(sys.modules, 'torch', None)
    widget._offer_hd_deps_install(['torch'])
    results = complete(app, widget._hd_deps_worker)
    status = widget._hd_status.text()
    if failure == 'success':
        assert results == ['success']
        assert status.startswith('Dependencies installed.')
        assert commands[0][commands[0].index('--target') + 1] == str(tabmod._hd_deps_dir())
        assert commands[0][-len(tabmod._HDDepsInstallWorker.HD_PACKAGES):] == tabmod._HDDepsInstallWorker.HD_PACKAGES
    else:
        assert status.startswith('Install failed:'), status
        assert 'Dependencies installed' not in status
        assert len(results) == 1 and results[0] != 'success', results
        assert 'hd_install.log' in status and 'hd_pip_install.log' in status


def test_download_error_does_not_become_success(setup, monkeypatch):
    app, widget, root = setup
    monkeypatch.setattr(engine.QwenCloneEngine, 'is_downloaded', lambda self: False)
    def fail(*a, **k):
        raise RuntimeError('model offline')
    monkeypatch.setattr(engine.QwenCloneEngine, 'download', fail)
    widget._on_hd_action(_after_install=True)
    results = complete(app, widget._hd_download_worker)
    assert widget._hd_status.text() == 'Download failed: model offline'
    assert results == ['model offline']


def runtime(root):
    path = root / 'cove-app-data' / 'cove-narrator' / '_python'
    path.mkdir(parents=True, exist_ok=True)
    return path


def fake_run(monkeypatch, *, pip=0, getpip=0, version=None, build=0):
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        code, out = 0, str(sys.version_info[:2]) if version is None else version
        if '--version' in cmd:
            code, out = pip, 'pip probe'
        elif str(cmd[-1]).endswith('get-pip.py'):
            code, out = getpip, 'get-pip diagnostic'
        elif 'wheel' in cmd:
            code, out = build, 'build diagnostic'
        return subprocess.CompletedProcess(cmd, code, out, 'controlled stderr')
    monkeypatch.setattr(subprocess, 'run', run)
    return calls


def downloads(monkeypatch):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('python.exe', 'runtime')
        z.writestr('python312._pth', '#import site\n')
    urls = []
    def fetch(url, *args, **kwargs):
        urls.append(url)
        assert kwargs.get('timeout', 0) > 0
        return io.BytesIO(archive.getvalue() if url.endswith('.zip') else b'# get pip')
    monkeypatch.setattr(urllib.request, 'urlopen', fetch)
    return urls


def test_bootstrap_download_failure_is_actionable(setup, monkeypatch):
    app, widget, root = setup
    def fail(*args, **kwargs):
        raise urllib.error.URLError('offline')
    monkeypatch.setattr(urllib.request, 'urlopen', fail)
    worker = tabmod._HDDepsInstallWorker(tabmod._hd_deps_dir())
    with pytest.raises(RuntimeError, match='https://www.python.org.*offline'):
        worker._bootstrap_windows_pip()


def test_bootstrap_checks_getpip_failure(setup, monkeypatch):
    app, widget, root = setup
    downloads(monkeypatch)
    calls = fake_run(monkeypatch, getpip=7)
    original = subprocess.run
    def run(cmd, **kwargs):
        result = original(cmd, **kwargs)
        if '--version' in cmd and sum('--version' in c for c in calls) == 1:
            result.returncode = 1
        return result
    monkeypatch.setattr(subprocess, 'run', run)
    worker = tabmod._HDDepsInstallWorker(tabmod._hd_deps_dir())
    with pytest.raises(RuntimeError, match=r'get-pip.py bootstrap failed \(exit 7\)'):
        worker._bootstrap_windows_pip()
    assert not any('wheel' in cmd for cmd in calls)


def test_bootstrap_checks_build_failure(setup, monkeypatch):
    downloads(monkeypatch)
    fake_run(monkeypatch, build=9)
    with pytest.raises(RuntimeError, match=r'build tools.*failed \(exit 9\)'):
        tabmod._HDDepsInstallWorker(tabmod._hd_deps_dir())._bootstrap_windows_pip()


def test_existing_runtime_without_pip_is_repaired(setup, monkeypatch):
    app, widget, root = setup
    py = runtime(root)
    (py / 'python.exe').touch()
    urls = downloads(monkeypatch)
    calls = fake_run(monkeypatch, pip=1)
    original = subprocess.run
    def run(cmd, **kwargs):
        result = original(cmd, **kwargs)
        if '--version' in cmd and any(str(c[-1]).endswith('get-pip.py') for c in calls):
            result.returncode = 0
        return result
    monkeypatch.setattr(subprocess, 'run', run)
    tabmod._HDDepsInstallWorker(tabmod._hd_deps_dir())._bootstrap_windows_pip()
    assert any(str(c[-1]).endswith('get-pip.py') for c in calls), calls
    assert not any(u.endswith('.zip') for u in urls)


@pytest.mark.parametrize('portable,compatible', [(True, True), (False, True), (True, False)])
def test_restart_discovery_and_model_download(setup, monkeypatch, portable, compatible):
    app, widget, root = setup
    if not portable:
        (root / 'portable.marker').unlink()
    py = runtime(root) if portable else root / 'dependencies' / '_python'
    py.mkdir(parents=True, exist_ok=True)
    (py / 'python.exe').touch()
    monkeypatch.setattr(shutil, 'which', lambda name: None)
    fake_run(monkeypatch, version=str(sys.version_info[:2]) if compatible else '(2, 7)')
    expected = [str(py / 'python.exe')] if compatible else None
    assert engine.find_matching_python() == expected
    if compatible:
        seen = []
        def popen(cmd, **kwargs):
            seen.append(cmd)
            (engine.QwenCloneEngine.model_dir() / 'model.safetensors').touch()
            return Process()
        monkeypatch.setattr(subprocess, 'Popen', popen)
        engine.QwenCloneEngine()._download_subprocess()
        assert seen[0][0] == expected[0]
        if portable:
            assert f"sys.path.insert(0, {str(tabmod._hd_deps_dir())!r})" in seen[0][-1]


def test_partial_runtime_recovery_preserves_user_files(setup, monkeypatch):
    app, widget, root = setup
    py = runtime(root)
    (py / 'python.zip.part').write_text('interrupted')
    (py / 'user.txt').write_text('keep')
    tabmod._hd_deps_dir().mkdir()
    urls = downloads(monkeypatch)
    fake_run(monkeypatch)
    result = tabmod._HDDepsInstallWorker(tabmod._hd_deps_dir())._bootstrap_windows_pip()
    assert result == [str(py / 'python.exe'), '-m', 'pip']
    assert (py / 'user.txt').read_text() == 'keep'
    assert not (py / 'python.zip.part').exists()
    assert 'import site' in (py / 'python312._pth').read_text().splitlines()


def test_find_pip_rejects_interpreter_without_pip(setup, monkeypatch):
    app, widget, root = setup
    fake_run(monkeypatch, pip=1)
    monkeypatch.setattr(engine, 'find_matching_python', lambda: ['system-python'])
    repaired = []
    def bootstrap(self):
        repaired.append(True)
        return ['repaired-python', '-m', 'pip']
    monkeypatch.setattr(tabmod._HDDepsInstallWorker, '_bootstrap_windows_pip', bootstrap)
    assert tabmod._HDDepsInstallWorker(tabmod._hd_deps_dir())._find_pip() == ['repaired-python', '-m', 'pip']
    assert repaired


@pytest.mark.parametrize('broken', ['wrong-version', 'cannot-run', 'ssl-missing'])
def test_broken_runtime_is_reextracted(setup, monkeypatch, broken):
    app, widget, root = setup
    py = runtime(root)
    (py / 'python.exe').write_text('broken')
    urls = downloads(monkeypatch)
    fake_run(monkeypatch)
    original = subprocess.run
    def run(cmd, **kwargs):
        if '-c' in cmd and (py / 'python.exe').read_text() == 'broken':
            if broken == 'cannot-run':
                raise OSError('bad executable')
            if broken == 'ssl-missing':
                return subprocess.CompletedProcess(cmd, int('import sys, ssl;' in cmd[-1]), str(sys.version_info[:2]), 'ssl import failed')
            return subprocess.CompletedProcess(cmd, 0, '(2, 7)', '')
        return original(cmd, **kwargs)
    monkeypatch.setattr(subprocess, 'run', run)
    result = tabmod._HDDepsInstallWorker(tabmod._hd_deps_dir())._bootstrap_windows_pip()
    assert result[0] == str(py / 'python.exe')
    assert any(url.endswith('.zip') for url in urls)
    assert (py / 'python.exe').read_text() == 'runtime'


def test_bootstrap_never_returns_without_working_pip(setup, monkeypatch):
    app, widget, root = setup
    downloads(monkeypatch)
    fake_run(monkeypatch, pip=4)
    with pytest.raises(RuntimeError, match='pip verification failed.*exit 4'):
        tabmod._HDDepsInstallWorker(tabmod._hd_deps_dir())._bootstrap_windows_pip()


@pytest.mark.parametrize('embedded', [True, False])
def test_embedded_precedes_competing_path_python(setup, monkeypatch, embedded):
    app, widget, root = setup
    py = runtime(root) / 'python.exe'
    if embedded:
        py.touch()
    monkeypatch.setattr(shutil, 'which', lambda name: 'path-python' if name == 'python' else None)
    fake_run(monkeypatch)
    assert engine.find_matching_python() == [str(py) if embedded else 'path-python']


def test_matching_output_with_failed_probe_is_rejected(setup, monkeypatch):
    app, widget, root = setup
    (runtime(root) / 'python.exe').touch()
    monkeypatch.setattr(shutil, 'which', lambda name: None)
    monkeypatch.setattr(subprocess, 'run', lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, str(sys.version_info[:2]), 'ssl failed'))
    assert engine.find_matching_python() is None


@pytest.mark.parametrize('kind', ['install', 'download'])
def test_running_worker_blocks_reentry_then_allows_retry(setup, monkeypatch, kind):
    app, widget, root = setup
    gate, entered, workers, dialogs = threading.Event(), threading.Event(), [], []
    cls = tabmod._HDDepsInstallWorker if kind == 'install' else tabmod._HDDownloadWorker
    def run(worker):
        workers.append(worker)
        entered.set()
        gate.wait(5)
        worker.succeeded.emit()
    monkeypatch.setattr(cls, 'run', run)
    monkeypatch.setattr(QMessageBox, 'exec', lambda self: dialogs.append(True) or QMessageBox.Ok)
    monkeypatch.setattr(engine.QwenCloneEngine, 'is_downloaded', lambda self: False)
    request = (lambda: widget._offer_hd_deps_install(['torch'])) if kind == 'install' else widget._on_hd_action
    attr = '_hd_deps_worker' if kind == 'install' else '_hd_download_worker'
    request()
    first = getattr(widget, attr)
    try:
        assert entered.wait(2)
        widget._on_stop()
        request()
        second, status, dialog_count = getattr(widget, attr), widget._hd_status.text(), len(dialogs)
    finally:
        gate.set()
        for worker in (first, getattr(widget, attr)):
            complete(app, worker)
    assert second is first
    assert 'already in progress' in status.lower()
    assert dialog_count == 1
    request()
    retry = getattr(widget, attr)
    complete(app, retry)
    assert retry is not first


@pytest.mark.parametrize('landed', [True, False])
def test_model_terminal_result_verified(setup, monkeypatch, landed):
    app, widget, root = setup
    downloaded = []
    monkeypatch.setattr(engine.QwenCloneEngine, 'download', lambda *a, **kw: downloaded.append(True))
    monkeypatch.setattr(engine.QwenCloneEngine, 'is_downloaded', lambda self: bool(downloaded) and landed)
    widget._on_hd_action(_after_install=True)
    results = complete(app, widget._hd_download_worker)
    assert len(results) == 1
    if landed:
        assert results == ['success']
        assert widget._hd_status.text() == 'HD model ready. Select HD mode and press Speak.'
    else:
        assert results[0] != 'success' and 'missing' in results[0]
        assert widget._hd_status.text().startswith('Download failed:')


@pytest.mark.parametrize('failure', ['pip', 'bootstrap'])
def test_install_error_is_bounded_and_logs_once(setup, monkeypatch, failure):
    app, widget, root = setup
    logs, tail = [], ('diagnostic line ' * 200) + ' END'
    monkeypatch.setattr(tabmod, '_hd_log', logs.append)
    def find(worker):
        if failure == 'bootstrap':
            return worker._bootstrap_windows_pip()
        return ['controlled-pip']
    monkeypatch.setattr(tabmod._HDDepsInstallWorker, '_find_pip', find)
    def popen(cmd, **kw):
        kw['stdout'].write(tail)
        return Process(3)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    if failure == 'bootstrap':
        downloads(monkeypatch)
        fake_run(monkeypatch, pip=1, getpip=7)
        original = subprocess.run
        def run(cmd, **kwargs):
            result = original(cmd, **kwargs)
            if str(cmd[-1]).endswith('get-pip.py'):
                result.stdout = tail
            return result
        monkeypatch.setattr(subprocess, 'run', run)
    widget._offer_hd_deps_install(['torch'])
    complete(app, widget._hd_deps_worker)
    status = widget._hd_status.text()
    assert status.lower().count('logs:') == 1, status
    assert len(status.splitlines()) == 2
    assert len(status) < 900
    assert status.count('hd_install.log') == status.count('hd_pip_install.log') == 1
    assert any('END' in msg and len(msg) > 700 for msg in logs)


@pytest.mark.parametrize('original', ['/orig', '', None])
def test_pip_probe_and_install_share_restored_environment(setup, monkeypatch, original):
    app, widget, root = setup
    monkeypatch.setattr(tabmod.platform, 'system', lambda: 'Windows' if original is None else 'Linux')
    monkeypatch.setenv('LD_LIBRARY_PATH', '/appimage')
    if original is None:
        monkeypatch.delenv('APPIMAGE_ORIG_LD_LIBRARY_PATH', raising=False)
    else:
        monkeypatch.setenv('APPIMAGE_ORIG_LD_LIBRARY_PATH', original)
    monkeypatch.setattr(engine, 'find_matching_python', lambda: ['system-python'])
    probes, installs = [], []
    def run(cmd, **kwargs):
        probes.append((cmd, kwargs.get('env', {})))
        return subprocess.CompletedProcess(cmd, 0, 'pip verified', '')
    def popen(cmd, **kwargs):
        installs.append(kwargs['env'])
        return Process()
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    widget._offer_hd_deps_install(['torch'])
    assert complete(app, widget._hd_deps_worker) == ['success']
    assert probes[0][0] == ['system-python', '-m', 'pip', '--version']
    expected = '/appimage' if original is None else original
    assert installs[0].get('LD_LIBRARY_PATH') == expected
    assert probes[0][1].get('LD_LIBRARY_PATH') == expected
    assert probes[0][1] == installs[0]
    if original is None:
        assert probes[0][1] == dict(tabmod.os.environ)
    assert tabmod.os.environ['LD_LIBRARY_PATH'] == '/appimage'


def fail_torch_import(monkeypatch, error):
    import builtins
    original = builtins.__import__
    def load(name, *args, **kwargs):
        if name == 'torch':
            raise error
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', load)


def test_vc_runtime_worker_hint_survives_truncation(setup, monkeypatch):
    app, widget, root = setup
    fail_torch_import(monkeypatch, OSError('prefix ' * 80 + '[WinError 126] ' + 'tail ' * 150))
    monkeypatch.setattr(tabmod._HDDepsInstallWorker, '_find_pip', lambda self: ['controlled-pip'])
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: Process())
    widget._offer_hd_deps_install(['torch'])
    results = complete(app, widget._hd_deps_worker)
    status = widget._hd_status.text()
    assert len(results) == 1 and results[0] != 'success'
    assert status.startswith('Install failed:')
    assert status.count('https://aka.ms/vs/17/release/vc_redist.x64.exe') == 1
    assert status.count('Logs:') == 1 and len(status) < 900


@pytest.mark.parametrize('kind,after', [('dll', False), ('dll', True), ('missing', False), ('plain', False), ('wrongarch', False)])
def test_vc_runtime_tab_avoids_reinstall_loop(setup, monkeypatch, kind, after):
    app, widget, root = setup
    (tabmod._hd_deps_dir() / 'torch').mkdir(parents=True)
    if kind == 'missing':
        monkeypatch.setitem(sys.modules, 'torch', None)
    else:
        error = OSError('[WinError 126] torch_python.dll') if kind == 'dll' else ImportError('package incompatible')
        if kind == 'wrongarch':
            error = OSError('[WinError 193] wrong architecture')
        fail_torch_import(monkeypatch, error)
    dialogs = []
    def dialog(self):
        dialogs.append(True)
        assert kind != 'dll', 'DLL failure incorrectly re-offered dependency install'
        return QMessageBox.Cancel
    monkeypatch.setattr(QMessageBox, 'exec', dialog)
    widget._on_hd_action(_after_install=after)
    status = widget._hd_status.text()
    if kind == 'dll':
        assert not dialogs
        assert status.count('https://aka.ms/vs/17/release/vc_redist.x64.exe') == 1
        assert len(status) < 900
        if after:
            assert status.startswith('Still missing after install:')
        else:
            assert 'OSError:' in status
    else:
        assert dialogs == [True]
    assert getattr(widget, '_hd_deps_worker', None) is None
    assert getattr(widget, '_hd_download_worker', None) is None


@pytest.mark.parametrize('signature', ['DLL load failed', 'WinError 126', 'WinError 127', 'one of its dependencies'])
def test_vc_runtime_hint_signatures(setup, monkeypatch, signature):
    hint = tabmod._vc_runtime_hint(['unrelated', signature, signature])
    assert hint.count(tabmod._VC_REDIST_URL) == 1
    assert 'restart the app' in hint
    assert tabmod._vc_runtime_hint(['ModuleNotFoundError: torch', 'WinError 193']) == ''
    monkeypatch.setattr(tabmod.platform, 'system', lambda: 'Linux')
    assert tabmod._vc_runtime_hint([signature]) == ''


@pytest.mark.parametrize('error_type', [OSError, ImportError])
def test_startup_tolerates_optional_torch_import_failure(setup, monkeypatch, error_type):
    import runpy
    from src import portable
    app, widget, root = setup
    monkeypatch.setattr(sys, 'frozen', False)
    monkeypatch.setattr(portable, 'is_portable', lambda: True)
    monkeypatch.setattr(portable, 'portable_data_dir', lambda name: str(root))
    monkeypatch.setenv('HF_HUB_ENABLE_HF_TRANSFER', '0')
    monkeypatch.setenv('HF_HUB_DISABLE_XET', '1')
    fail_torch_import(monkeypatch, error_type('[WinError 126] torch DLL or one of its dependencies'))
    namespace = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / 'src' / 'main.py'),
        run_name='cove_main_import_test',
    )
    from src.app import MainWindow
    assert namespace['MainWindow'] is MainWindow
    assert namespace['__name__'] == 'cove_main_import_test'
