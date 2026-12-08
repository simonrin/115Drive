"""Run on Windows NTFS with a local test backend and real Win32 sharing modes."""
import contextlib
import ctypes
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
import uuid

project = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(project))
from task_backend import LocalBackend
from task_engine import TaskEngine


@contextlib.contextmanager
def opened(kernel, path, access, share=1):
    handle = kernel.CreateFileW(str(path), access, share, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        kernel.CloseHandle(handle)


def edit(path, data):
    with path.open('r+b') as stream:
        stream.write(data)
        stream.truncate()


def verify(directory):
    local = directory/'local'
    local.mkdir()
    backend = LocalBackend(directory/'remote')
    task = dict(id=uuid.uuid4().hex, name='sharing', local_path=str(local), cloud_path='/sharing',
                policy='always_keep', cache_hours=24, overrides={})
    engine = TaskEngine(task, directory/'state', backend)
    writer, reader = 0xC0000000, 0x80000000
    book = local/'a-公告.xls'
    sibling = local/'b-附件.txt'
    book.write_bytes(b'original')
    sibling.write_bytes(b'old sibling')
    try:
        engine.cycle()
        engine.cycle()
        edit(book, b'edited workbook')
        edit(sibling, b'new sibling')
        with patch.object(backend, 'upload', wraps=backend.upload) as upload:
            with opened(engine.native.kernel, book, writer):
                for _ in range(2):
                    engine.cycle()
                    assert engine._last_status['state'] == 'waiting_file', engine._last_status
                    assert engine._last_status['file'] == book.name
                    assert backend.path(book.name).read_bytes() == b'original'
                    assert backend.path(sibling.name).read_bytes() == b'new sibling'
                    assert engine.state['pending'] is None
                    assert not (engine.native.state(book) or {}).get('insync')
                assert [call.args[0] for call in upload.call_args_list] == [sibling.name]
            engine.cycle()
            assert backend.path(book.name).read_bytes() == b'edited workbook'
            assert engine.native.state(book)['insync']
            assert [call.args[0] for call in upload.call_args_list] == [sibling.name, book.name]
        print('Writer deferred before upload, sibling synced, closed workbook resumed.', flush=True)

        viewed = local/'c-正在阅读.txt'
        viewed.write_bytes(b'read-only view')
        with opened(engine.native.kernel, viewed, reader):
            engine.cycle()
            assert engine.native.state(viewed)['insync']
            assert backend.path(viewed.name).read_bytes() == viewed.read_bytes()
            assert engine._last_status['state'] == 'idle'
        print('File synchronized while a read-sharing viewer kept it open.', flush=True)

        edit(viewed, b'updated contents with a locked range')
        kernel = engine.native.kernel
        kernel.LockFile.argtypes = [ctypes.c_void_p] + [ctypes.c_uint32] * 4
        with opened(kernel, viewed, reader) as handle:
            assert kernel.LockFile(handle, 8, 0, 4, 0)
            engine.cycle()
            assert engine._last_status['state'] == 'waiting_file' and engine._last_status['file'] == viewed.name
            assert backend.path(viewed.name).read_bytes() == b'read-only view'
            assert engine.state['pending'] is None
        engine.cycle()
        assert backend.path(viewed.name).read_bytes() == viewed.read_bytes() and engine.native.state(viewed)['insync']
        print('Byte-range lock deferred the file and released cleanly.', flush=True)

        edit(book, b'verified remote receipt')
        with contextlib.ExitStack() as editors, patch.object(backend, 'upload', wraps=backend.upload) as upload:
            def open_after_commit(point):
                if point == 'remote_uploaded':
                    editors.enter_context(opened(engine.native.kernel, book, writer))
            engine.fault = open_after_commit
            engine.cycle()
            assert engine._last_status['state'] == 'waiting_file'
            assert engine.state['pending'] is None and not engine.native.state(book)['insync']
            old_stamp = engine.state['items'][book.name]['remote']
            assert old_stamp == backend.snapshot()[book.name]
            engine.close()
            engine = TaskEngine(task, directory/'state', backend)
            edit(sibling, b'sibling after restart')
            engine.cycle()
            assert backend.path(sibling.name).read_bytes() == b'sibling after restart'
            assert engine._last_status['state'] == 'waiting_file'
            editors.close()
            engine.cycle()
            assert engine.native.state(book)['insync'] and engine._last_status['state'] == 'idle'
            assert [call.args[0] for call in upload.call_args_list] == [book.name, sibling.name]
        print('Late lock and service restart preserved the receipt without a second upload.', flush=True)
    finally:
        engine.close()
        if engine.native.registered():
            engine.native.unregister()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='115drive-sharing-') as directory:
        verify(Path(directory))
