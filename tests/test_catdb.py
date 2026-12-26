# -*- coding: utf-8 -*-
"""豆包喵喵 / CatDB 回归测试（v2.3.0 重写）。

设计约束：
* 只用 Python 标准库，CI 在 `pip install` 之前即可运行；
* 不依赖 GUI、网络、管理员权限，也不修改真实用户配置；
* 每个用例对应一处已修复的 bug 或一条新行为，失败即阻断打包。

运行：python -m unittest discover -s tests -v
"""
import asyncio
import importlib.util
import inspect
import io
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, 'server.py')


def read(rel):
    with io.open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


# --------------------------------------------------------------------------
# 用最小 stub 载入 server.py（CI 装依赖前 / 本机未装依赖时都不会 ImportError）
# --------------------------------------------------------------------------
def _load_server():
    if importlib.util.find_spec('aiohttp') is None:
        aiohttp = types.ModuleType('aiohttp')
        web = types.ModuleType('aiohttp.web')

        class _Stub:
            def __init__(self, *a, **kw):
                self.args, self.kw = a, kw

        for name in ('WebSocketResponse', 'Response', 'Application', 'AppRunner', 'TCPSite'):
            setattr(web, name, _Stub)
        web.json_response = lambda *a, **kw: None
        aiohttp.web = web
        aiohttp.WSMsgType = types.SimpleNamespace(TEXT=1, ERROR=2, BINARY=3, CLOSE=4)
        sys.modules['aiohttp'] = aiohttp
        sys.modules['aiohttp.web'] = web
    if importlib.util.find_spec('pyperclip') is None:
        pc = types.ModuleType('pyperclip')
        pc.paste = lambda: ''
        pc.copy = lambda text: None
        sys.modules['pyperclip'] = pc
    spec = importlib.util.spec_from_file_location('catdb_under_test', SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


srv = _load_server()


class FakeReq:
    def __init__(self, query=None, remote='127.0.0.1', headers=None, body=None):
        self.query = query or {}
        self.remote = remote
        self.headers = headers if headers is not None else {}
        self.body = body

    async def json(self):
        return self.body


class CatDBTestCase(unittest.TestCase):
    """统一保存/恢复被用例修改的全局状态，避免顺序依赖。"""

    def setUp(self):
        self._saved = {
            'AUTH_TOKEN': srv.AUTH_TOKEN,
            'CONFIG': dict(srv.CONFIG),
            'synced_text': srv.synced_text,
            'pending_strip_punctuation': srv.pending_strip_punctuation,
            'rebase_triggered': srv.rebase_triggered,
            'touchpad_enabled': srv.touchpad_enabled,
            '_allow_exit': srv._allow_exit,
            'LOG_VERSION': srv.LOG_VERSION,
            'live_typing_text': srv.live_typing_text,
            'live_typing_ts': srv.live_typing_ts,
            '_live_entry': srv._live_entry,
            '_live_start_ts': srv._live_start_ts,
            '_injected_input_until': srv._injected_input_until,
            '_unicode_fallback_warned': srv._unicode_fallback_warned,
            'INPUT_HISTORY': list(srv.INPUT_HISTORY),
            '_history_loaded': srv._history_loaded,
            'INPUT_HISTORY_VERSION': srv.INPUT_HISTORY_VERSION,
            '_TITLEBAR_STATE': dict(srv._TITLEBAR_STATE),
        }
        self._saved_logs = list(srv.LOG_BUFFER)
        self._history_tmp = tempfile.mkdtemp(prefix='catdb-history-test-')
        self._history_patch = mock.patch.object(
            srv, 'input_history_path',
            side_effect=lambda: os.path.join(self._history_tmp, 'input_history.json'))
        self._history_patch.start()
        srv.INPUT_HISTORY = []
        srv._history_loaded = False
        srv.INPUT_HISTORY_VERSION = 0
        srv.AUTH_TOKEN = 'test-token-123'   # 固定测试连接码，不触碰真实 %APPDATA%
        srv.CONFIG['hotkey'] = None
        srv.CONFIG['port'] = 5000

    def tearDown(self):
        self._history_patch.stop()
        shutil.rmtree(self._history_tmp, ignore_errors=True)
        for k, v in self._saved.items():
            setattr(srv, k, dict(v) if k == 'CONFIG' else v)
        with srv.LOG_BUFFER_LOCK:
            srv.LOG_BUFFER.clear()
            srv.LOG_BUFFER.extend(self._saved_logs)


# ==========================================================================
# 一、版本 / 工程结构 / 语法
# ==========================================================================
class TestProjectIntegrity(CatDBTestCase):

    def test_all_python_files_compile(self):
        """所有 .py 必须可编译（旧版 6 个 UTF-16 辅助脚本已清理）。"""
        checked = 0
        for base, _dirs, files in os.walk(ROOT):
            if '.git' in base or '__pycache__' in base:
                continue
            for fn in files:
                if not fn.endswith('.py'):
                    continue
                p = os.path.join(base, fn)
                with io.open(p, encoding='utf-8') as f:
                    compile(f.read(), p, 'exec')
                checked += 1
        self.assertGreaterEqual(checked, 3)

    def test_version_is_consistent_everywhere(self):
        ver = srv.__version__
        self.assertRegex(ver, r'^\d+\.\d+\.\d+$')
        self.assertEqual(json.loads(read('package.json'))['version'], ver)
        desk = read('www/desktop.html')
        self.assertIn("version: '%s'" % ver, desk)
        self.assertIn("|| '%s'" % ver, desk)
        self.assertIn('v%s</span>' % ver, desk)
        self.assertIn('__version__ = "%s"' % ver, read('server.py'))

    def test_android_client_is_gone(self):
        for rel in ('android', 'capacitor.config.json', 'www/vendor',
                    'generate_icons.js', '豆包喵喵.spec'):
            self.assertFalse(os.path.exists(os.path.join(ROOT, rel)), '%s 仍存在' % rel)
        self.assertNotIn('src="vendor/', read('www/index.html'))
        self.assertNotIn('capacitor.config.json', read('tools/bump_version.py'))
        self.assertNotIn('android/app/build.gradle', read('tools/bump_version.py'))
        self.assertIn('不再提供安卓原生 App', read('README.md'))

    def test_single_packaging_entry_and_ci_gate(self):
        self.assertIn("('www', 'www')", read('CatDB.spec'))
        self.assertIn('pyinstaller CatDB.spec', read('build_portable.bat'))
        yml = read('.github/workflows/build.yml')
        self.assertIn('unittest discover -s tests', yml)
        self.assertLess(yml.index('unittest discover -s tests'),
                        yml.index('pyinstaller CatDB.spec'), '测试必须在打包之前')


# ==========================================================================
# 二、已修复 bug 的回归
# ==========================================================================
class TestBugFixes(CatDBTestCase):

    def test_persisted_hotkey_is_restored_on_startup(self):
        with mock.patch.object(srv, 'load_catdb_config',
                               return_value={'hotkey': 'f8', 'touchpad_enabled': False}):
            srv.CONFIG['hotkey'] = None
            srv.load_persisted_prefs()
        self.assertEqual(srv.CONFIG['hotkey'], 'f8')

    def test_explicit_cli_hotkey_still_wins(self):
        with mock.patch.object(srv, 'load_catdb_config', return_value={'hotkey': 'f8'}):
            srv.CONFIG['hotkey'] = 'f6'
            srv.load_persisted_prefs()
        self.assertEqual(srv.CONFIG['hotkey'], 'f6')

    def test_hide_window_resets_global_exit_flag(self):
        self.assertNotIn('_allow_exit', srv.WebviewAPI.hide_window.__code__.co_varnames)
        srv._allow_exit = True
        srv.WebviewAPI().hide_window()
        self.assertFalse(srv._allow_exit)

    def test_port_scan_never_exceeds_firewall_range(self):
        self.assertEqual(srv.PORT_SCAN_ATTEMPTS,
                         srv.FIREWALL_PORT_HI - srv.FIREWALL_PORT_LO + 1)
        with mock.patch.object(srv, 'check_port_available',
                               side_effect=lambda host, port: port > srv.FIREWALL_PORT_HI):
            self.assertIsNone(srv.find_available_port(5000, max_attempts=20),
                              '旧实现会返回 5011，越过已放行的 5000-5010')

    def test_elevated_netsh_command_is_well_formed(self):
        cmd = srv.elevated_netsh_command()
        toks = shlex.split(cmd)
        self.assertEqual(toks[0], 'advfirewall', 'lpParameters 不能重复传 exe 名 netsh')
        self.assertIn('name=CatDB Desktop (5000-5010)', toks, '规则名必须是一个完整参数')
        self.assertIn('profile=private,domain', cmd)
        self.assertNotIn('profile=any', cmd)

    def test_firewall_detection_is_language_independent(self):
        cases = [
            ('Rule Name:              CatDB Desktop (5000-5010)\nEnabled: Yes', True),
            ('规则名称:              CatDB Desktop (5000-5010)\n已启用: 是', True),
            ('No rules match the specified criteria.', False),
            ('没有匹配指定标准的规则。', False),
        ]
        for out, expected in cases:
            r = types.SimpleNamespace(returncode=0, stdout=out, stderr='')
            with mock.patch.object(srv, '_run_netsh', return_value=r):
                self.assertEqual(srv.firewall_rule_exists(), expected, out[:30])

    def test_netsh_mixed_encoding_does_not_crash(self):
        """stdout UTF-8 可解、stderr 是 GBK 中文：旧实现会二次 decode 抛 AttributeError。"""
        r = types.SimpleNamespace(
            stdout=b'Rule Name: CatDB\n',
            stderr='请求的操作需要提升'.encode('gbk'),
            returncode=0)
        with mock.patch.object(srv.subprocess, 'run', return_value=r):
            out = srv._run_netsh(['netsh'])
        self.assertIsInstance(out.stdout, str)
        self.assertIsInstance(out.stderr, str)
        self.assertIn('请求的操作需要提升', out.stderr)

    def test_compute_diff_cases(self):
        cases = [
            ('', 'abc', 0, 'abc'),
            ('abc', 'abcd', 0, 'd'),
            ('abcd', 'abc', 1, ''),
            ('abc', 'ac', 1, ''),
            ('abc', 'xbc', 1, 'x'),
            ('abc', 'abc', 0, ''),
            ('你好', '你好吗', 0, '吗'),
        ]
        for old, new, dele, add in cases:
            self.assertEqual(srv.compute_diff(old, new), (dele, add), (old, new))

    def test_punctuation_strip_keeps_state_in_sync(self):
        """剪掉句首标点后，synced_text 必须等于屏幕上的文本，否则下一帧会误删正文。"""
        calls = {'backspaces': 0, 'typed': []}
        with mock.patch.object(srv, 'send_backspaces',
                               side_effect=lambda n: calls.__setitem__('backspaces', calls['backspaces'] + n)), \
             mock.patch.object(srv, 'type_text', side_effect=lambda t: calls['typed'].append(t)), \
             mock.patch.object(srv, 'update_live_typing', lambda t: None):
            srv.synced_text = ''
            srv.pending_strip_punctuation = True
            srv.rebase_triggered = False
            srv.apply_text_diff('，你好')
            self.assertEqual(calls['typed'], ['你好'])
            self.assertEqual(srv.synced_text, '你好')
            srv.apply_text_diff('你好')  # 手机把标点删掉
            self.assertEqual(calls['backspaces'], 0, '不应删除屏幕上的正文')

    def test_private_ip_detection_is_narrow(self):
        self.assertTrue(srv._is_private_ip('192.168.1.5'))
        self.assertTrue(srv._is_private_ip('10.0.0.1'))
        self.assertTrue(srv._is_private_ip('172.20.1.1'))
        self.assertFalse(srv._is_private_ip('192.0.2.1'))
        self.assertFalse(srv._is_private_ip('198.18.0.1'))


# ==========================================================================
# 三、v2.3.0 安全加固
# ==========================================================================
class TestSecurity(CatDBTestCase):

    def test_ws_requires_valid_connection_key(self):
        self.assertTrue(srv.ws_authorized(FakeReq({'k': 'test-token-123'})))
        self.assertFalse(srv.ws_authorized(FakeReq({'k': 'wrong'})))
        self.assertFalse(srv.ws_authorized(FakeReq({})))

    def test_http_control_api_is_loopback_only(self):
        self.assertTrue(srv.is_loopback_request(FakeReq(remote='127.0.0.1')))
        self.assertTrue(srv.is_loopback_request(FakeReq(remote='::1')))
        self.assertFalse(srv.is_loopback_request(FakeReq(remote='192.168.1.9')))
        self.assertFalse(srv.is_loopback_request(FakeReq(remote='')))

    def test_no_wildcard_cors(self):
        self.assertNotIn('Access-Control-Allow-Origin', srv.LOCAL_ONLY_HEADERS)
        self.assertNotIn('Access-Control-Allow-Origin: *', read('server.py'))

    def test_no_shell_launch_from_phone(self):
        self.assertNotIn('cmd', srv.ALLOWED_COMMANDS)
        self.assertNotIn('powershell', srv.ALLOWED_COMMANDS)
        self.assertLessEqual(len(srv.ALLOWED_COMMANDS), 3)

    def test_key_combo_whitelist(self):
        self.assertTrue(srv.validate_key_combo(['ctrl', 's']))
        self.assertTrue(srv.validate_key_combo(['alt', 'tab']))
        self.assertFalse(srv.validate_key_combo(['ctrl', 'rm', '-rf']))
        self.assertFalse(srv.validate_key_combo([]))
        self.assertFalse(srv.validate_key_combo(['f13']))

    def test_mobile_url_carries_key_and_host_is_sanitized(self):
        url = srv.mobile_url('192.168.1.5', 5000)
        self.assertIn('?k=test-token-123', url)
        self.assertTrue(url.startswith('http://192.168.1.5:5000/'))
        self.assertEqual(srv.safe_host('192.168.1.5'), '192.168.1.5')
        self.assertEqual(srv.safe_host('<script>alert(1)</script>'), '')
        self.assertEqual(srv.safe_host('a' * 500), '')


# ==========================================================================
# 四、事件循环 / 健壮性 / 新增易用性
# ==========================================================================
class TestRuntimeAndUsability(CatDBTestCase):

    def test_blocking_gui_ops_run_in_executor(self):
        src = inspect.getsource(srv.handle_websocket)
        self.assertIn('run_in_executor', src)
        self.assertNotIn('type_text(', src, '不得在事件循环里直接调用 type_text')
        self.assertNotIn('send_backspaces(', src, '不得在事件循环里直接调用 send_backspaces')
        self.assertIn('apply_text_diff', src)

    def test_bad_messages_are_isolated_not_fatal(self):
        src = inspect.getsource(srv.handle_websocket)
        self.assertIn('except (ValueError, TypeError)', src)
        self.assertIn('isinstance(new_txt, str)', src)
        self.assertIn('4401', src)

    def test_status_payload_has_diagnostics(self):
        with mock.patch.object(srv, 'get_local_ip', return_value='192.168.1.5'), \
             mock.patch.object(srv, 'list_ips', return_value=['192.168.1.5']), \
             mock.patch.object(srv, 'service_is_running', return_value=True), \
             mock.patch.object(srv, 'load_catdb_config', return_value={}):
            p = srv.build_status_payload()
        self.assertIn('?k=test-token-123', p['connect_url'])
        self.assertEqual(p['port_range'], [5000, 5010])
        self.assertIn('clients', p)
        self.assertEqual(p['version'], srv.__version__)

    def test_connect_page_renders_address_key_and_copy_button(self):
        class Capture:
            def __init__(self, *a, **kw):
                self.kw = kw

        with mock.patch.object(srv, '_make_qr_png', return_value=b'PNG'), \
             mock.patch.object(srv, 'get_local_ip', return_value='192.168.1.5'), \
             mock.patch.object(srv.web, 'Response', Capture):
            resp = asyncio.run(srv.handle_connect_page(FakeReq({'ip': '192.168.1.5'})))
        body = resp.kw['text']
        self.assertIn('?k=test-token-123', body)
        self.assertIn('连接码', body)
        self.assertIn('复制完整地址', body)
        self.assertIn('同一 Wi-Fi', body)

    def test_connect_page_escapes_host_input(self):
        class Capture:
            def __init__(self, *a, **kw):
                self.kw = kw

        with mock.patch.object(srv, '_make_qr_png', return_value=b'PNG'), \
             mock.patch.object(srv, 'get_local_ip', return_value='192.168.1.5'), \
             mock.patch.object(srv.web, 'Response', Capture):
            resp = asyncio.run(srv.handle_connect_page(
                FakeReq({'ip': '"><img src=x onerror=alert(1)>'})))
        self.assertNotIn('onerror=alert', resp.kw['text'])

    def test_startup_logs_and_tray_expose_full_address(self):
        src = read('server.py')
        self.assertIn('手机连接地址（含连接码）', src)
        self.assertIn('on_tray_copy_url', src)
        self.assertIn("/connect'", src)


# ==========================================================================
# 五、前端静态回归
# ==========================================================================
class TestFrontend(CatDBTestCase):

    def test_newline_check_uses_real_linefeed(self):
        html = read('www/index.html')
        lines = [l for l in html.splitlines() if 'input.value.includes' in l]
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("includes('\\n')", line)
        self.assertEqual(line.count('\\'), 1, '只能是单个反斜杠转义，不能是字面 \\\\n')

    def test_phone_ws_url_carries_key(self):
        html = read('www/index.html')
        self.assertIn('connectionKey()', html)
        self.assertIn('/ws?k=', html)
        self.assertIn('e.code === 4401', html)
        self.assertIn('connectionKey', html)

    def test_phone_accepts_pasted_full_address(self):
        html = read('www/index.html')
        self.assertIn("searchParams.get('k')", html)
        self.assertIn('粘贴', html)

    def test_desktop_shows_key_and_client_count(self):
        html = read('www/desktop.html')
        self.assertIn('S.auth_token', html)
        self.assertIn('?k=', html)
        self.assertIn('台已连接', html)
        self.assertIn('S.clients', html)

    def test_no_native_statusbar_bridge_left(self):
        html = read('www/index.html')
        self.assertNotIn('syncNativeStatusBar', html)
        self.assertNotIn('CatDBStatusBar', html)
        self.assertIn("name=\"theme-color\"", html)  # PWA 主题仍保留


# ==========================================================================
# 五、输入链路隔离（v2.3.1：修复全局鼠标钩子拖慢系统鼠标）
# ==========================================================================
class TestInputPipelineIsolation(CatDBTestCase):

    def test_no_global_mouse_hook_is_installed(self):
        """pynput.mouse.Listener == SetWindowsHookEx(WH_MOUSE_LL)，绝不能再用。"""
        src = read('server.py')
        self.assertNotIn('mouse.Listener', src)
        self.assertNotIn('from pynput import keyboard, mouse', src)
        self.assertIn('GetAsyncKeyState', src)
        self.assertIn('_mouse_click_poll', src)

    def test_hook_callback_never_does_blocking_work(self):
        """钩子回调只允许投递事件；加锁 / 日志 / 广播 / 上屏一律挪到工作线程。"""
        src = inspect.getsource(srv.setup_hotkey)
        self.assertIn('_enqueue_input', src)
        for forbidden in ('reset_synced_text(', 'get_detect_keyboard_enabled(',
                          'run_coroutine_threadsafe', 'mouse.Listener', 'pyautogui'):
            self.assertNotIn(forbidden, src,
                             '钩子线程里出现阻塞操作 %r 会拖慢全系统输入' % forbidden)

    def test_blocking_work_lives_in_worker_thread(self):
        worker = inspect.getsource(srv._process_input_events)
        self.assertIn('reset_synced_text()', worker)
        self.assertIn('get_detect_keyboard_enabled()', worker)
        self.assertIn('run_coroutine_threadsafe', worker)
        # 上屏期间 _text_lock 被持有，此时注入的按键不能误判为「电脑介入」
        self.assertIn('_text_lock.acquire(blocking=False)', worker)

    def test_mouse_polling_is_hook_free_and_edge_triggered(self):
        poll = inspect.getsource(srv._mouse_click_poll)
        self.assertIn('GetAsyncKeyState', poll)
        self.assertIn('down and not prev_down', poll)
        self.assertNotIn('SetWindowsHookEx', poll)
        self.assertNotIn('Listener', poll)


# ==========================================================================
# 六、v2.4.0：无剪贴板 Unicode 直输 / 安全 / 性能 / UI 回归
# ==========================================================================
class TestV240Fixes(CatDBTestCase):

    def test_windows_typing_uses_unicode_without_touching_clipboard(self):
        """核心回归：默认上屏不得读写剪贴板（旧剪贴板内容被提前粘出的根因）。"""
        calls = {'segments': [], 'enter': 0}

        def fake_press(k):
            if k == 'enter':
                calls['enter'] += 1

        fake_pyautogui = types.SimpleNamespace(press=fake_press, hotkey=lambda *a: None)
        with mock.patch.object(srv.platform, 'system', return_value='Windows'), \
             mock.patch.object(srv, '_send_unicode_windows',
                               side_effect=lambda s: calls['segments'].append(s)), \
             mock.patch.object(srv.pyperclip, 'copy',
                               side_effect=AssertionError('不得写入剪贴板')), \
             mock.patch.object(srv.pyperclip, 'paste',
                               side_effect=AssertionError('不得读取剪贴板')), \
             mock.patch.object(srv, 'release_alt', lambda: None), \
             mock.patch.object(srv, 'pyautogui', fake_pyautogui), \
             mock.patch.object(srv, '_mark_injected_input', lambda *a, **k: None):
            srv.type_text('你好\n世界')
        self.assertEqual(calls['segments'], ['你好', '世界'])
        self.assertEqual(calls['enter'], 1)
        self.assertFalse(srv.typing_in_progress)

    def test_unicode_failure_falls_back_to_protected_clipboard(self):
        fb = []
        fake_pyautogui = types.SimpleNamespace(press=lambda k: None, hotkey=lambda *a: None)
        with mock.patch.object(srv.platform, 'system', return_value='Windows'), \
             mock.patch.object(srv, '_send_unicode_windows',
                               side_effect=srv._TextInjectionError('blocked')), \
             mock.patch.object(srv, '_paste_text_via_clipboard',
                               side_effect=lambda seg, **kw: fb.append(seg)), \
             mock.patch.object(srv, 'release_alt', lambda: None), \
             mock.patch.object(srv, 'pyautogui', fake_pyautogui), \
             mock.patch.object(srv, '_mark_injected_input', lambda *a, **k: None):
            srv.type_text('测试文本')
        self.assertEqual(fb, ['测试文本'])

    def test_type_text_source_no_default_clipboard_paste(self):
        src = inspect.getsource(srv.type_text)
        self.assertIn('_send_unicode_windows', src)
        self.assertNotIn('pyperclip', src)
        self.assertNotIn("hotkey('ctrl', 'v')", src)

    def test_utf16_units_cover_chinese_and_emoji_surrogates(self):
        units = srv._utf16_units('A中😀')
        self.assertEqual(units, [0x41, 0x4E2D, 0xD83D, 0xDE00])
        self.assertEqual(len(srv._utf16_units('你好🙂')), 4)

    @unittest.skipUnless(sys.platform.startswith('win'), '仅 Windows 校验 Win32 INPUT 布局')
    def test_sendinput_struct_layout_matches_win32(self):
        import ctypes
        INPUT, _KEYBDINPUT, _INPUTUNION, _send = srv._get_windows_input_api()
        expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        self.assertEqual(ctypes.sizeof(INPUT), expected)

    def test_clipboard_fallback_restores_only_if_unchanged(self):
        clip = {'text': 'orig', 'seq': 10}
        events = []

        def fake_copy(t):
            clip['text'] = t
            clip['seq'] += 1

        def fake_sleep(_):
            # 模拟等待期间用户自己复制了新内容
            clip['text'] = 'user-new'
            clip['seq'] = 99

        fake_gui = types.SimpleNamespace(hotkey=lambda *a: events.append(a))
        with mock.patch.object(srv.platform, 'system', return_value='Windows'), \
             mock.patch.object(srv, '_clipboard_has_text_windows', return_value=True), \
             mock.patch.object(srv.pyperclip, 'paste', side_effect=lambda: clip['text']), \
             mock.patch.object(srv.pyperclip, 'copy', side_effect=fake_copy), \
             mock.patch.object(srv, '_clipboard_sequence_windows', side_effect=lambda: clip['seq']), \
             mock.patch.object(srv, 'pyautogui', fake_gui), \
             mock.patch.object(srv.time, 'sleep', side_effect=fake_sleep):
            srv._paste_text_via_clipboard('synced')
        self.assertEqual(clip['text'], 'user-new', '不能覆盖用户期间复制的内容')
        self.assertEqual(events, [('ctrl', 'v')])

    def test_clipboard_fallback_restores_original_when_untouched(self):
        clip = {'text': 'orig', 'seq': 10}

        def fake_copy(t):
            clip['text'] = t
            clip['seq'] += 1

        fake_gui = types.SimpleNamespace(hotkey=lambda *a: None)
        with mock.patch.object(srv.platform, 'system', return_value='Windows'), \
             mock.patch.object(srv, '_clipboard_has_text_windows', return_value=True), \
             mock.patch.object(srv.pyperclip, 'paste', side_effect=lambda: clip['text']), \
             mock.patch.object(srv.pyperclip, 'copy', side_effect=fake_copy), \
             mock.patch.object(srv, '_clipboard_sequence_windows', side_effect=lambda: clip['seq']), \
             mock.patch.object(srv, 'pyautogui', fake_gui), \
             mock.patch.object(srv.time, 'sleep', lambda *_: None):
            srv._paste_text_via_clipboard('synced')
        self.assertEqual(clip['text'], 'orig')

    def test_sensitive_local_pages_reject_lan_clients(self):
        class Capture:
            def __init__(self, *a, **kw):
                self.kw = kw

        with mock.patch.object(srv.web, 'Response', Capture):
            r1 = asyncio.run(srv.handle_connect_page(FakeReq(remote='192.168.1.9')))
            r2 = asyncio.run(srv.handle_qr(FakeReq(remote='192.168.1.9')))
        self.assertEqual(r1.kw.get('status'), 403)
        self.assertEqual(r2.kw.get('status'), 403)

    def test_local_request_guard_blocks_csrf_and_dns_rebinding(self):
        ok = FakeReq(headers={'Host': '127.0.0.1:5000', 'Origin': 'http://127.0.0.1:5000'})
        self.assertTrue(srv.is_trusted_local_request(ok))
        self.assertTrue(srv.is_trusted_local_request(FakeReq()))
        self.assertFalse(srv.is_trusted_local_request(FakeReq(remote='192.168.1.9')))
        self.assertFalse(srv.is_trusted_local_request(FakeReq(headers={'Host': 'evil.example:5000'})))
        self.assertFalse(srv.is_trusted_local_request(FakeReq(headers={'Origin': 'https://evil.example'})))
        self.assertFalse(srv.is_trusted_local_request(FakeReq(headers={'Origin': 'http://127.0.0.1:9999'})))
        self.assertFalse(srv.is_trusted_local_request(FakeReq(headers={'Sec-Fetch-Site': 'cross-site'})))
        self.assertTrue(srv.is_trusted_local_request(FakeReq(headers={'Host': 'localhost:5000', 'Sec-Fetch-Site': 'same-origin'})))
        # 桌面 pywebview 用 file:// 页面加载本机二维码图片时可能是 cross-site，展示页仍应放行
        self.assertTrue(srv.is_local_page_request(FakeReq(headers={'Host': '127.0.0.1:5000', 'Sec-Fetch-Site': 'cross-site'})))
        self.assertFalse(srv.is_local_page_request(FakeReq(remote='192.168.1.9')))
        self.assertFalse(srv.is_local_page_request(FakeReq(headers={'Host': 'evil.example:5000'})))

    def test_api_action_rejects_non_json_and_cross_origin(self):
        def fake_json(data, status=200):
            return ('json', data, status)

        with mock.patch.object(srv, '_json', side_effect=fake_json):
            r1 = asyncio.run(srv.handle_api_action(FakeReq(
                headers={'Host': '127.0.0.1:5000', 'Content-Type': 'text/plain'},
                body={'action': 'stop'})))
            r2 = asyncio.run(srv.handle_api_action(FakeReq(
                headers={'Host': '127.0.0.1:5000', 'Origin': 'https://evil.example',
                         'Content-Type': 'application/json'},
                body={'action': 'stop'})))
        self.assertEqual(r1[2], 415)
        self.assertEqual(r2[2], 403)

    def test_config_write_is_atomic_and_updates_preserve_keys(self):
        import tempfile
        import shutil
        tmp = tempfile.mkdtemp(prefix='catdb-test-')
        try:
            with mock.patch.object(srv, 'catdb_config_dir', return_value=tmp):
                srv.save_catdb_config({'a': 1})
                srv.update_catdb_config(b=2)
                cfg = srv.load_catdb_config()
                self.assertEqual(cfg, {'a': 1, 'b': 2})
                self.assertFalse(os.path.exists(os.path.join(tmp, 'config.json.tmp')))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_hotkey_clear_resets_context_even_without_clients(self):
        srv.synced_text = 'abc'
        srv.rebase_triggered = True
        srv.update_live_typing('abc')
        srv.clear_synced_text_state()
        self.assertEqual(srv.synced_text, '')
        self.assertTrue(srv.pending_strip_punctuation)
        self.assertEqual(srv.live_typing_text, '')
        src = inspect.getsource(srv._process_input_events)
        self.assertIn('clear_synced_text_state()', src)
        self.assertIn('_injected_input_until', src)

    def test_log_version_bumps_when_live_line_updates_in_place(self):
        before = srv.LOG_VERSION
        srv.update_live_typing('字')
        v1 = srv.LOG_VERSION
        p1 = srv.get_logs_payload()
        srv.update_live_typing('字字')
        v2 = srv.LOG_VERSION
        p2 = srv.get_logs_payload()
        self.assertGreater(v1, before)
        self.assertGreater(v2, v1)
        self.assertEqual(p1['version'], v1)
        self.assertEqual(p1['logs'][-1]['msg'], '📱 正在输入：字', '返回的是副本，不被后续更新篡改')
        self.assertEqual(p2['logs'][-1]['msg'], '📱 正在输入：字字')
        self.assertEqual(p2['version'], v2)

    def test_status_reports_input_mode(self):
        with mock.patch.object(srv.platform, 'system', return_value='Windows'), \
             mock.patch.object(srv, 'get_local_ip', return_value='192.168.1.5'), \
             mock.patch.object(srv, 'list_ips', return_value=['192.168.1.5']), \
             mock.patch.object(srv, 'service_is_running', return_value=True):
            self.assertEqual(srv.build_status_payload()['input_mode'], 'unicode')
        with mock.patch.object(srv.platform, 'system', return_value='Linux'), \
             mock.patch.object(srv, 'get_local_ip', return_value='192.168.1.5'), \
             mock.patch.object(srv, 'list_ips', return_value=['192.168.1.5']), \
             mock.patch.object(srv, 'service_is_running', return_value=True):
            self.assertEqual(srv.build_status_payload()['input_mode'], 'clipboard')

    def test_hotkey_allowlist_and_as_bool(self):
        self.assertTrue(srv.validate_hotkey('f9'))
        self.assertFalse(srv.validate_hotkey('f13'))
        self.assertFalse(srv.validate_hotkey('; calc'))
        self.assertEqual(srv.WebviewAPI().set_hotkey('f13')['success'], False)
        self.assertFalse(srv._as_bool('false', True))
        self.assertTrue(srv._as_bool('true'))
        self.assertFalse(srv._as_bool(0))

    def test_phone_reachable_192_168_ip_preferred_over_172_virtual(self):
        """172.28.*（VPN/WSL 虚拟网卡）不能排在 192.168.* 前面，否则默认二维码手机扫了连不上。"""
        self.assertLess(srv._ip_priority('192.168.9.11'), srv._ip_priority('172.28.176.1'))
        self.assertLess(srv._ip_priority('10.0.0.5'), srv._ip_priority('172.28.176.1'))
        self.assertLess(srv._ip_priority('172.20.1.1'), srv._ip_priority('8.8.8.8'))
        with mock.patch.dict(sys.modules, {'netifaces': None}), \
             mock.patch.object(srv.socket, 'gethostbyname_ex',
                               return_value=('h', [], ['172.28.176.1', '192.168.9.11'])):
            srv._IPS_CACHE.update(ts=0.0, ips=[])
            ips = srv._detect_list_ips()
        self.assertEqual(ips[0], '192.168.9.11')

    def test_material3_design_tokens_and_components_present(self):
        """v2.5.0：桌面端与手机端按官方 MCU tokens 与 M3 规范实现。"""
        for rel in ('www/desktop.html', 'www/index.html'):
            html = read(rel)
            for token in ('--md-primary:', '--md-on-primary-container:', '--md-secondary-container:',
                          '--md-surface-container:', '--md-outline-variant:', '--md-shape-xl:', '--md-ease:'):
                self.assertIn(token, html, '%s 缺少 M3 token %s' % (rel, token))
            self.assertIn('color-scheme', html)
            self.assertIn('Generated by @material/material-color-utilities', html, '配色必须由官方 MCU 生成')
            for palette in ('blue', 'violet', 'green', 'rose'):
                self.assertIn('data-palette="%s"' % palette, html, '%s 缺少官方配色 %s' % (rel, palette))
            for old in ('#855500', '#ffdcbe', '#fff8f4', '#fceee5', '#1a120d'):
                self.assertNotIn(old, html, '%s 仍残留手写暖橙色 %s' % (rel, old))
        desk = read('www/desktop.html')
        self.assertIn('--md-elev-2', desk)
        self.assertIn('cat_icon.svg', desk)
        self.assertNotIn('backdrop-filter', desk, 'M3 不再使用模糊玻璃材质')
        self.assertIn('Supporting pane', desk)
        self.assertIn('flex: 0 0 360px; width: 360px;', desk, 'Expanded 支持下辅助窗格固定 360dp')
        self.assertIn('.filled-btn {', desk)
        self.assertIn('height: 40px; min-width: 104px;', desk, 'M3 Filled button 高 40dp')
        self.assertEqual(desk.count('class="palette-chip'), 4)
        phone = read('www/index.html')
        self.assertIn('100dvh', phone)
        self.assertIn('border-radius: var(--md-shape-xl) var(--md-shape-xl) 0 0', phone, '手机弹窗应为 M3 Bottom Sheet')
        self.assertIn('/cat_icon.svg', phone)
        self.assertIn('type="range" id="debounceDelay"', phone, '同步间隔应为 M3 Slider')
        self.assertIn('type="range" id="autoClearDelay"', phone, '自动清空应为 M3 Slider')
        self.assertIn('class="switch"><input type="checkbox" id="detectKeyboard"', phone, '无法原生 checkbox，应为 M3 Switch')
        self.assertIn('height: 40px; padding: 0 14px;', phone, '手机端 chips 需保证 40dp 易点按高度')
        self.assertIn('font-size: 18px; line-height: 30px;', phone, '手机输入框需保持 18px 可读字号')
        self.assertIn('--cat: #5D4037', phone) if '--cat:' in phone else self.assertIn('#5D4037', phone, '必须保留原棕色猫猫')
        self.assertIn('font-size: 26px;', phone, '手机端品牌标题需保持 26px')
        self.assertIn('width: 56px; height: 56px; border: none; border-radius: var(--md-shape-lg);', phone, 'M3 FAB 56dp/16dp 圆角')
        self.assertEqual(phone.count('class="palette-chip'), 4)
        self.assertIn('class="logo">🐱</span>', desk, '桌面品牌喵喵保持原样')
        self.assertIn('width: 30px; height: 30px; border-radius: 9px;', desk, '保留原橙色品牌标识容器')
        self.assertIn('/cat_icon.svg', read('server.py'))
        self.assertIn('handle_icon', read('server.py'))

    def test_default_palette_is_blue(self):
        """v2.5.5：默认主题颜色改为远山蓝（未选择时浅色/深色均以蓝色为 :root/默认 token，山茶仍可手动选择）。"""
        desk = read('www/desktop.html')
        phone = read('www/index.html')
        self.assertIn(':root,\n    html[data-palette="blue"] {', desk)
        self.assertIn(':root,\n    html[data-palette="blue"] {', phone)
        self.assertIn('html[data-theme="dark"],\n    html[data-theme="dark"][data-palette="blue"] {', desk)
        self.assertIn('html[data-theme="dark"],\n    html[data-theme="dark"][data-palette="blue"] {', phone)
        self.assertIn("apply(getL() || 'blue');", desk)
        self.assertIn("applyPalette(localStorage.getItem(KEY) || 'blue');", phone)
        self.assertIn('class="palette-chip selected" data-palette="blue"', desk)
        self.assertIn('class="palette-chip selected" data-palette="blue"', phone)
        self.assertIn('html[data-palette="rose"] {', desk)
        self.assertIn('html[data-palette="rose"] {', phone)
        manifest = read('www/manifest.json')
        self.assertIn('"theme_color": "#f6fafe"', manifest)
        self.assertIn('"background_color": "#f6fafe"', manifest)
        self.assertIn('--p:#236488', read('server.py'))

    def test_dark_theme_snackbar_and_shared_draft_removed(self):
        """v2.5.6：深色模式 Snackbar 改用深色容器表面；共享草稿功能已移除。"""
        desk = read('www/desktop.html')
        phone = read('www/index.html')
        srv = read('server.py')
        for name, page in (('desktop', desk), ('phone', phone)):
            self.assertIn('html[data-theme="dark"] #toast {', page, name)
            block = page[page.index('html[data-theme="dark"] #toast {'):]
            self.assertIn('background: var(--md-surface-container-highest);', block[:400], name)
            self.assertIn('color: var(--md-on-surface);', block[:400], name)
        self.assertIn('html[data-theme="dark"] #toast .toast-act { color: var(--md-primary); }', phone)
        # 共享草稿入口、弹窗、协议和替换 API 不应再存在
        for token in ('draft_get', 'draft_update', 'draft_apply', '/ws/desktop',
                      'replace_foreground_with_text', 'shared_draft.json'):
            self.assertNotIn(token, srv, token)
        for token in ('id="draftBtn"', 'id="draftModal"', 'draftApplyBtn'):
            self.assertNotIn(token, phone, token)
        for token in ('id="draftEntry"', 'id="draftModal"', 'id="draftDeskInput"'):
            self.assertNotIn(token, desk, token)

    def test_port_probe_excludes_reuseaddr_on_windows(self):
        src = inspect.getsource(srv.check_port_available)
        self.assertIn('SO_EXCLUSIVEADDRUSE', src)
        self.assertIn("platform.system() == 'Windows'", src)

    def test_logging_uses_rotation(self):
        src = read('server.py')
        self.assertIn('RotatingFileHandler', src)
        self.assertIn('maxBytes=2 * 1024 * 1024', src)

    def test_frontend_v240_perf_and_clear_regressions(self):
        desk = read('www/desktop.html')
        self.assertNotIn('setInterval(refresh, 5000)', desk)
        self.assertIn('lastLogVersion', desk)
        self.assertIn('statusSignature', desk)
        self.assertIn('document.hidden', desk)
        self.assertIn('inputModeText', desk)
        self.assertIn('if (document.activeElement !==', desk)
        phone = read('www/index.html')
        self.assertIn('performClearWithBlur(false)', phone)
        self.assertIn('performClearWithBlur(true)', phone)
        self.assertIn('compositionstart', phone)
        self.assertIn('compositionend', phone)
        self.assertIn('image_result', phone)

    def test_interaction_layout_and_edge_case_regressions(self):
        """v2.5.0 交互/布局审计：分割栏、弹窗遮罩、底部抽屉、撤销、XSS、响应式。"""
        desk = read('www/desktop.html')
        phone = read('www/index.html')
        srv_src = read('server.py')

        # 桌面：只有一条分割线，无原生 resize 手柄；记忆布局使用版本迁移；顶部卡片不被挤压出滚动条
        self.assertNotIn('resize: vertical', desk)
        self.assertIn('LOG_LAYOUT_VERSION = \'3\'', desk)
        self.assertIn('MIN_LOG = 96, DEFAULT_LOG = 132, MIN_PANES = 420', desk)
        self.assertIn('role="separator"', desk)
        self.assertIn("drag.addEventListener('dblclick'", desk)
        self.assertIn("drag.addEventListener('keydown'", desk)
        self.assertIn('max-height: 720px', desk, '矮窗口应切换为工作区整体滚动，而不是压扁卡片')
        self.assertIn('scrollbar-width: none', desk)
        self.assertIn('--md-scrim: rgba(0, 0, 0, .32)', desk)
        self.assertIn("e.key !== 'Escape'", desk)

        # 手机：M3 底部抽屉真实拖拽手柄（吸顶、任意滚动位置可拖）、Snackbar 撤销、转义、无原生 alert
        self.assertIn('--md-scrim: rgba(0, 0, 0, .32)', phone)
        self.assertNotIn('alert(', phone, '手机端不应再使用破坏 M3 观感与流程的原生 alert')
        self.assertIn('position: sticky; top: 0; z-index: 3;', phone)
        self.assertNotIn("if (modal.scrollTop > 0) return;", phone)
        self.assertIn('escHtml(item.name)', phone)
        self.assertIn('HK_ICONS', phone)
        self.assertIn("iconKey: 'switch'", phone)
        self.assertNotIn("!(h.type === 'action' && h.action === 'enter')", phone, '自定义回车动作快捷键不能在重载时被静默删除')
        self.assertIn('Array.isArray(list)', phone)
        self.assertIn("showToast('已清空', '撤销'", phone)
        self.assertIn('max-width: 560px', phone, '网页端在平板/桌面浏览器应保持限宽手机壳居中')
        self.assertIn('width: min(100vw, 560px)', phone)
        self.assertIn('position: absolute; z-index: 20;', phone, '触控板/拍照按钮应锚定在纸卡内部而不是视口边缘')
        self.assertIn('.tp-fab { left: 14px; bottom: 14px;', phone)
        self.assertIn('scrollbar-width: none', phone)
        self.assertIn('默认 <span class="key-cap">F9</span>', phone)

        # 桌面窗口自适应放大，避免靠压缩间距硬塞
        self.assertIn('min(1040', srv_src)
        self.assertIn('min(780', srv_src)
        self.assertIn('background_color=_window_bg', srv_src)
        self.assertIn('_window_bg = TITLEBAR_PALETTE_COLORS', srv_src)

    def test_low_latency_sync_scheduler_and_injection(self):
        """低延迟同步：默认 120ms 节流+尾沿；语音听写 composition 可流式；拼音不泄露；退格批量化；TCP_NODELAY。"""
        phone = read('www/index.html')
        self.assertIn('min="50" max="1000" step="10" value="120"', phone)
        self.assertIn('同步间隔', phone)
        self.assertIn('function syncIntervalMs()', phone)
        self.assertIn('function isDictationComposition(text)', phone)
        self.assertIn("addEventListener('compositionupdate'", phone)
        self.assertIn('composingStreamable', phone)
        self.assertIn('flushTextNow()', phone)
        self.assertIn('lastSyncAt', phone)
        self.assertIn("syncSchedulerV2", phone)
        self.assertNotIn('debounceDelayInput.value = \'500\'', phone)
        self.assertIn("let lastSyncAt = -1e9", phone)

        srv_src = read('server.py')
        self.assertIn('def _send_backspaces_windows(count)', srv_src)
        self.assertIn('def _disable_nagle_for_request(req)', srv_src)
        self.assertIn('TCP_NODELAY', srv_src)

        # _disable_nagle_for_request 调用 setsockopt
        calls = []
        class FakeSock:
            def setsockopt(self, level, opt, val):
                calls.append((level, opt, val))
        class FakeTransport:
            def get_extra_info(self, name):
                return FakeSock() if name == 'socket' else None
        class FakeReq:
            transport = FakeTransport()
        self.assertTrue(srv._disable_nagle_for_request(FakeReq()))
        self.assertEqual(calls, [(srv.socket.IPPROTO_TCP, srv.socket.TCP_NODELAY, 1)])
        self.assertFalse(srv._disable_nagle_for_request(object()))

        # _send_backspaces_windows 批量构建 SendInput 事件（不再逐键 40ms sleep）
        class FakeMeta(type):
            def __mul__(cls, n):
                return lambda *items: list(items)
        class FakeKi(metaclass=FakeMeta):
            def __init__(self, *args):
                self.args = args
        class FakeInput(metaclass=FakeMeta):
            def __init__(self, type=0, u=None):
                self.type = type
                self.u = u
        sent_calls = []
        def fake_send_input(n, events, size):
            sent_calls.append((n, len(events), events[0]))
            return n
        fake_api = (FakeInput, FakeKi, lambda *a, **k: a[0] if a else k.get('ki'), fake_send_input)
        with mock.patch.object(srv, '_get_windows_input_api', return_value=fake_api), \
             mock.patch('ctypes.sizeof', return_value=40), \
             mock.patch.object(srv.time, 'sleep') as sleep_mock:
            self.assertTrue(srv._send_backspaces_windows(3))
            self.assertEqual(sent_calls[-1][:2], (6, 6))
            self.assertEqual(sent_calls[-1][2].u.args[0], 0x08)  # VK_BACK
            sleep_mock.assert_not_called()
            sent_calls.clear()
            srv._send_backspaces_windows(70)
            self.assertEqual([c[0] for c in sent_calls], [128, 12])  # 64 键 + 6 键
            sleep_mock.assert_called_once_with(0.002)

        # apply_text_diff 增量：被替换部分只退格 2 个并补新字
        old_synced = srv.synced_text
        try:
            srv.synced_text = ''
            srv.rebase_triggered = False
            srv.pending_strip_punctuation = False
            with mock.patch.object(srv, 'type_text') as tt, \
                 mock.patch.object(srv, 'send_backspaces') as sb, \
                 mock.patch.object(srv, 'update_live_typing'):
                srv.apply_text_diff('你好世界')
                self.assertEqual(sb.call_count, 0)
                self.assertEqual(tt.call_args[0][0], '你好世界')
                srv.apply_text_diff('你好朋友')
                sb.assert_called_once_with(2)
                self.assertEqual(tt.call_args[0][0], '朋友')
        finally:
            srv.synced_text = old_synced

    def test_autostart_launcher_pins_runtime_temp(self):
        """v2.5.1：开启自启时生成安全 VBS 包装（TEMP/TMP 固定 + 隐藏窗口），不能退回裸 exe 启动。"""
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(srv.platform, 'system', return_value='Windows'), \
             mock.patch.object(srv.sys, 'frozen', True, create=True), \
             mock.patch.object(srv.sys, 'executable', r'C:\Apps\CatDB.exe'), \
             mock.patch.object(srv, 'catdb_config_dir', return_value=td):
            cmd = srv.autostart_command()
            vbs = os.path.join(td, 'start-catdb.vbs')
            self.assertEqual(cmd, 'wscript.exe "%s"' % vbs)
            self.assertTrue(os.path.isfile(vbs))
            self.assertTrue(os.path.isdir(os.path.join(td, 'runtime')))
            with open(vbs, 'rb') as f:
                raw = f.read()
            self.assertTrue(raw.startswith(b'\xff\xfe'), 'VBS 应为 UTF-16 LE + BOM，兼容中文路径')
            text = raw.decode('utf-16')
            self.assertIn('env("TEMP") = "%s"' % os.path.join(td, 'runtime'), text)
            self.assertIn('env("TMP") = "%s"' % os.path.join(td, 'runtime'), text)
            self.assertIn('sh.Run """C:\\Apps\\CatDB.exe"" --minimized", 0, False', text)
            self.assertNotIn('cmd.exe', text.lower())

    def test_autostart_launcher_refreshes_to_current_exe_on_upgrade(self):
        """v2.5.2：升级换 exe 文件名后启动时刷新自启 VBS，不再指向旧版本；未开自启不生成。"""
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(srv.platform, 'system', return_value='Windows'), \
             mock.patch.object(srv.sys, 'frozen', True, create=True), \
             mock.patch.object(srv.sys, 'executable', r'C:\Apps\CatDB_Windows_v2.5.2.exe'), \
             mock.patch.object(srv, 'catdb_config_dir', return_value=td), \
             mock.patch.dict(srv.CONFIG, {'auto_start': False}):
            self.assertIsNone(srv.refresh_autostart_launcher_if_enabled())
            self.assertFalse(os.path.exists(os.path.join(td, 'start-catdb.vbs')))
            srv.CONFIG['auto_start'] = True
            vbs = srv.refresh_autostart_launcher_if_enabled()
            self.assertEqual(vbs, os.path.join(td, 'start-catdb.vbs'))
            with open(vbs, 'rb') as f:
                text = f.read().decode('utf-16')
            self.assertIn(r'C:\Apps\CatDB_Windows_v2.5.2.exe', text)
            self.assertNotIn('v2.5.1', text)

    def test_shortcut_flushes_pending_text_before_execution(self):
        """v2.5.1：点击快捷键前先补齐尾沿文字，避免「先复制/全选、后上屏」的顺序竞态。"""
        phone = read('www/index.html')
        self.assertIn('if (!isClearAction && debounceTimer) flushTextNow();', phone)
        snippet = phone[phone.index('function onHotkeyClick'):phone.index('function renderHotkeyList')]
        self.assertLess(
            snippet.index('if (!isClearAction && debounceTimer) flushTextNow();'),
            snippet.index("ws.send(JSON.stringify({ type: 'shortcut'"))
        self.assertIn("const isClearAction = item.type === 'action' && item.action === 'clear';", snippet)


class TestInputHistory(CatDBTestCase):
    """v2.5.2：输入历史（清空后仍可找回，持久化并与手机端同步）。"""

    def test_clear_records_history_and_persists(self):
        srv.update_live_typing('第一句话')
        srv.clear_synced_text_state()
        hist = srv.get_input_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]['text'], '第一句话')
        self.assertTrue(hist[0]['id'])
        # 日志仍保留原有「输入完成」记录，行为兼容
        logs = srv.get_logs_payload()['logs']
        self.assertTrue(any('输入完成' in x['msg'] and '第一句话' in x['msg'] for x in logs))
        # 已持久化到配置目录
        path = srv.input_history_path()
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding='utf-8') as f:
            saved = json.load(f)
        self.assertEqual(saved['items'][0]['text'], '第一句话')
        # 模拟重启：清空内存后从文件恢复
        srv.INPUT_HISTORY = []
        srv._history_loaded = False
        self.assertEqual(srv.get_input_history()[0]['text'], '第一句话')

    def test_second_clear_and_blank_text_do_not_duplicate(self):
        srv.clear_live_typing()
        srv.update_live_typing('   ')
        srv.clear_live_typing()
        self.assertEqual(srv.get_input_history(), [])
        srv.update_live_typing('只记一次')
        srv.clear_synced_text_state()
        srv.clear_synced_text_state()
        self.assertEqual([x['text'] for x in srv.get_input_history()], ['只记一次'])

    def test_history_is_bounded_clearable_and_corrupt_file_recovers(self):
        for i in range(srv.MAX_INPUT_HISTORY + 5):
            srv.record_input_history('第%d条' % i, start_ts=1000 + i, end_ts=1001 + i)
        hist = srv.get_input_history()
        self.assertEqual(len(hist), srv.MAX_INPUT_HISTORY)
        self.assertEqual(hist[0]['text'], '第104条')
        self.assertEqual(hist[-1]['text'], '第5条')
        self.assertEqual(hist[0]['duration'], 1)
        srv.clear_input_history()
        self.assertEqual(srv.get_input_history(), [])
        with open(srv.input_history_path(), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['items'], [])
        # 损坏文件不能让页面/WS 崩溃
        with open(srv.input_history_path(), 'w', encoding='utf-8') as f:
            f.write('{broken json')
        srv.INPUT_HISTORY = []
        srv._history_loaded = False
        self.assertEqual(srv.get_input_history(), [])

    def test_phone_history_upsert_dedupes_with_server_and_keeps_distinct_phone_entries(self):
        # 手机清空时先本地记录并上报，随后服务端自动归档同一会话 -> 只留手机那条
        saved, added = srv.upsert_input_history({
            'id': 'm-1', 'text': '手机本地记录', 'startTs': 1000, 'endTs': 1002, 'duration': 2,
        })
        self.assertTrue(added)
        self.assertEqual(saved['source'], 'phone')
        dup = srv.record_input_history('手机本地记录', start_ts=1000, end_ts=1003)
        self.assertEqual(dup['id'], 'm-1')
        hist = srv.get_input_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]['id'], 'm-1')
        self.assertEqual(hist[0]['source'], 'phone')
        # 断线重连后同 id 重传不重复
        saved2, added2 = srv.upsert_input_history({
            'id': 'm-1', 'text': '手机本地记录', 'startTs': 1000, 'endTs': 1002, 'duration': 2,
        })
        self.assertFalse(added2)
        self.assertEqual(saved2['id'], 'm-1')
        self.assertEqual(len(srv.get_input_history()), 1)
        # 用户确实在手机端两次输入了相同文案（不同 id）-> 两次都保留
        _saved3, added3 = srv.upsert_input_history({
            'id': 'm-2', 'text': '手机本地记录', 'startTs': 1010, 'endTs': 1012, 'duration': 2,
        })
        self.assertTrue(added3)
        self.assertEqual(len(srv.get_input_history()), 2)
        # 电脑端先自动归档，手机稍后补传同一会话 -> 复用既有记录，不重复
        srv.record_input_history('电脑先记录', start_ts=2000, end_ts=2001)
        before = len(srv.get_input_history())
        saved4, added4 = srv.upsert_input_history({
            'id': 'm-3', 'text': '电脑先记录', 'startTs': 2000, 'endTs': 2001, 'duration': 1,
        })
        self.assertFalse(added4)
        self.assertEqual(saved4['source'], 'server')
        self.assertEqual(len(srv.get_input_history()), before)

    def test_ws_history_protocol_and_mobile_controls_present(self):
        server_src = read('server.py')
        self.assertIn("dtype == 'history_list'", server_src)
        self.assertIn("dtype == 'history_clear'", server_src)
        self.assertIn("dtype == 'history_add'", server_src)
        self.assertIn("'type': 'history_update'", server_src)
        self.assertIn("'type': 'history_ack'", server_src)
        self.assertNotIn('MAX_INPUT_HISTORY_ENTRY', server_src)
        phone = read('www/index.html')
        for token in ('id="historyBtn"', 'id="historyModal"', 'id="historyList"',
                      'id="historyClearBtn"', "type: 'history_list'", 'history_update',
                      "type: 'history_clear'", "type: 'history_add'", 'history_ack',
                      '填回输入框', 'textEl.textContent = item.text',
                      "id=\"historyBadge\"", 'inputHistoryPending', 'recordMobileHistory(clearingText)',
                      'flushPendingHistory', 'pendingHistory', 'source: \'phone\'',
                      'trimHistoryItems', 'HISTORY_MAX_TOTAL_CHARS', 'persistHistoryList'):
            self.assertTrue(token in phone, '手机端缺少输入历史相关实现: %s' % token)
        # 清空动作必须先本地记录再发 reset，且本地记录不依赖 WS 连接
        self.assertIn("if (clearingText && clearingText.trim()) recordMobileHistory(clearingText);", phone)
        self.assertNotIn('historyList.innerHTML = item.text', phone)

    def test_long_prompt_is_not_truncated(self):
        """v2.5.3：单条超长提示词不截断（旧的 20000 字符硬截断已移除），磁盘同样完整保存。"""
        long_text = '长提示词' * 10000  # 40000 字符
        self.assertEqual(len(long_text), 40000)
        saved = srv.record_input_history(long_text, start_ts=100, end_ts=101)
        self.assertEqual(saved['text'], long_text)
        hist = srv.get_input_history()
        self.assertEqual(len(hist[0]['text']), 40000)
        self.assertEqual(hist[0]['text'], long_text)
        with open(srv.input_history_path(), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['items'][0]['text'], long_text)
        # 手机端 history_add 路径同样不截断
        phone_text = '手机长提示词' * 7000  # 42000 字符
        item, added = srv.upsert_input_history({
            'id': 'm-long', 'text': phone_text, 'startTs': 200, 'endTs': 201, 'duration': 1,
        })
        self.assertTrue(added)
        self.assertEqual(item['text'], phone_text)
        self.assertEqual(len(srv.get_input_history()[0]['text']), 42000)

    def test_history_total_budget_trims_oldest_and_always_keeps_newest_whole(self):
        """v2.5.3：不限制单条长度，改为按总字符预算频繁清理更旧记录（最新一条始终完整保留）。"""
        with mock.patch.object(srv, 'MAX_INPUT_HISTORY_TOTAL_CHARS', 50000):
            a = 'A' * 30000
            b = 'B' * 30000
            c = 'C' * 60000  # 单条本身超过总预算
            srv.record_input_history(a, start_ts=1000, end_ts=1001)
            srv.record_input_history(b, start_ts=2000, end_ts=2001)
            hist = srv.get_input_history()
            self.assertEqual([x['text'][:1] for x in hist], ['B'])
            self.assertEqual(len(hist[0]['text']), 30000)
            with open(srv.input_history_path(), encoding='utf-8') as f:
                self.assertEqual(len(json.load(f)['items']), 1)
            # 新的一条自身超预算：完整保留新条目，其余旧记录立即清掉
            srv.record_input_history(c, start_ts=3000, end_ts=3001)
            hist = srv.get_input_history()
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]['text'], c)
            self.assertEqual(len(hist[0]['text']), 60000)
            with open(srv.input_history_path(), encoding='utf-8') as f:
                saved = json.load(f)['items']
            self.assertEqual(len(saved), 1)
            self.assertEqual(len(saved[0]['text']), 60000)

    def test_loading_legacy_oversized_history_file_cleans_up_immediately(self):
        """v2.5.3：启动/首次加载旧版本遗留的超量历史时立即裁剪并回写，不等待下次输入。"""
        with mock.patch.object(srv, 'MAX_INPUT_HISTORY_TOTAL_CHARS', 50000):
            old_item = {'id': 'a', 'text': 'A' * 30000, 'startTs': 100, 'endTs': 101, 'duration': 1, 'source': 'server'}
            new_item = {'id': 'b', 'text': 'B' * 30000, 'startTs': 200, 'endTs': 201, 'duration': 1, 'source': 'server'}
            with open(srv.input_history_path(), 'w', encoding='utf-8') as f:
                json.dump({'version': 1, 'items': [old_item, new_item]}, f, ensure_ascii=False)
            srv.INPUT_HISTORY = []
            srv._history_loaded = False
            hist = srv.get_input_history()
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]['id'], 'b')
            with open(srv.input_history_path(), encoding='utf-8') as f:
                saved = json.load(f)['items']
            self.assertEqual([x['id'] for x in saved], ['b'])

    def test_minimized_start_keeps_hidden_native_window(self):
        """v2.5.4：--minimized 开机静默启动仍预创建隐藏原生窗口，托盘打开面板/再次双击桌面图标唤起原生窗口，不变成浏览器页。"""
        src = read('server.py')
        self.assertIn('def run_gui_mode(minimized=False):', src)
        self.assertIn('hidden=bool(minimized)', src)
        self.assertIn('focus=not bool(minimized)', src)
        self.assertIn('return run_gui_mode(minimized=True)', src)
        self.assertIn('def _run_tray_only_mode():', src)
        self.assertIn("action == 'show_window'", src)
        self.assertIn('_notify_existing_show_window()', src)


class TestNativeTitleBarTheme(CatDBTestCase):
    """v2.5.7：Windows 原生标题栏跟随 CatDB 自己的深浅色/4 套配色。"""

    @staticmethod
    def _css_block(desk, selector):
        idx = desk.index(selector)
        start = desk.index('{', idx)
        end = desk.index('}', start)
        return desk[start:end]

    def test_titlebar_palette_colors_match_desktop_css(self):
        desk = read('www/desktop.html')
        selectors = {
            ('light', 'blue'): ':root,\n    html[data-palette="blue"] {',
            ('light', 'rose'): 'html[data-palette="rose"] {',
            ('light', 'violet'): 'html[data-palette="violet"] {',
            ('light', 'green'): 'html[data-palette="green"] {',
            ('dark', 'blue'): 'html[data-theme="dark"],\n    html[data-theme="dark"][data-palette="blue"] {',
            ('dark', 'rose'): 'html[data-theme="dark"][data-palette="rose"] {',
            ('dark', 'violet'): 'html[data-theme="dark"][data-palette="violet"] {',
            ('dark', 'green'): 'html[data-theme="dark"][data-palette="green"] {',
        }
        for (theme, palette), selector in selectors.items():
            block = self._css_block(desk, selector)
            bg = re.search(r'--md-background:\s*(#[0-9a-fA-F]{6})\s*;', block).group(1)
            fg = re.search(r'--md-on-background:\s*(#[0-9a-fA-F]{6})\s*;', block).group(1)
            self.assertEqual(
                srv.TITLEBAR_PALETTE_COLORS[palette][theme], (bg.lower(), fg.lower()),
                '标题栏配色必须与 desktop.html 的 %s/%s token 完全一致' % (theme, palette))

    def test_hex_to_colorref(self):
        self.assertEqual(srv._hex_to_colorref('#101417'), 0x00171410)
        self.assertEqual(srv._hex_to_colorref('#dfe3e7'), 0x00E7E3DF)
        self.assertEqual(srv._hex_to_colorref('f6fafe'), 0x00FEFAF6)
        for bad in ('', '#12345', 'zzzzzz', None):
            with self.assertRaises(ValueError):
                srv._hex_to_colorref(bad)

    def test_dwm_titlebar_attributes_win11_and_win10_fallback(self):
        calls = []

        def fake_set(hwnd, attr, val):
            calls.append((hwnd, attr, val))
            return 0

        res = srv._apply_dwm_titlebar_attributes(
            0x1234, 'dark', 'blue', build=26300, set_attr=fake_set)
        self.assertEqual(calls, [
            (0x1234, 20, 1),        # DWMWA_USE_IMMERSIVE_DARK_MODE
            (0x1234, 38, 1),        # DWMWA_SYSTEMBACKDROP_TYPE = NONE
            (0x1234, 35, 0x00171410),  # #101417
            (0x1234, 36, 0x00E7E3DF),  # #dfe3e7
        ])
        self.assertEqual(res, [0, 0, 0, 0])

        calls.clear()
        srv._apply_dwm_titlebar_attributes(
            0x1234, 'light', 'blue', build=26300, set_attr=fake_set)
        self.assertEqual(calls, [
            (0x1234, 20, 0),
            (0x1234, 38, 1),
            (0x1234, 35, 0x00FEFAF6),  # #f6fafe
            (0x1234, 36, 0x00201C18),  # #181c20
        ])

        calls.clear()
        srv._apply_dwm_titlebar_attributes(
            0x1234, 'dark', 'rose', build=26300, set_attr=fake_set)
        self.assertEqual(calls[2], (0x1234, 35, 0x00131119))  # #191113
        self.assertEqual(calls[3], (0x1234, 36, 0x00E0DEEF))  # #efdee0

        calls.clear()
        srv._apply_dwm_titlebar_attributes(
            0x1234, 'dark', 'blue', build=19045, set_attr=fake_set)
        self.assertEqual(calls, [(0x1234, 20, 1)], 'Windows 10 只能设置沉浸式深色，不应调用 Win11 专属属性')

    def test_native_titlebar_apply_uses_window_hwnd(self):
        with mock.patch.object(srv.platform, 'system', return_value='Windows'), \
                mock.patch.object(srv, '_gui_window', object()), \
                mock.patch.object(srv, '_get_gui_window_hwnd', return_value=0x2222), \
                mock.patch.object(srv, '_apply_dwm_titlebar_attributes',
                                  return_value=[0, 0, 0, 0]) as apply_attrs, \
                mock.patch.object(srv, '_install_titlebar_system_hook') as hook:
            self.assertTrue(srv._apply_native_titlebar_theme('dark', 'violet'))
            apply_attrs.assert_called_once_with(0x2222, 'dark', 'violet')
            hook.assert_called_once()
            self.assertEqual(srv._TITLEBAR_STATE, {'theme': 'dark', 'palette': 'violet'})
        with mock.patch.object(srv.platform, 'system', return_value='Linux'):
            self.assertFalse(srv._apply_native_titlebar_theme('dark', 'violet'))

    def test_get_gui_window_hwnd_supports_pythonnet_intptr(self):
        """pythonnet 的 System.IntPtr 不支持 int()，必须调用 ToInt64() 取 HWND。"""
        class FakeIntPtr:
            def ToInt64(self):
                return 0x4444

        class FakeNative:
            Handle = FakeIntPtr()

        class FakeWindow:
            native = FakeNative()

        with mock.patch.object(srv, '_gui_window', FakeWindow()):
            self.assertEqual(srv._get_gui_window_hwnd(), 0x4444)

    def test_sync_desktop_titlebar_api_and_theme_toggle(self):
        api = srv.WebviewAPI()
        with mock.patch.object(srv, '_apply_native_titlebar_theme', return_value=True) as apply_native:
            r = api.sync_desktop_titlebar('dark', 'violet')
            self.assertTrue(r['success'])
            self.assertEqual((r['theme'], r['palette']), ('dark', 'violet'))
            self.assertTrue(r['applied'])
            apply_native.assert_called_once_with('dark', 'violet')
            r2 = api.sync_desktop_titlebar('invalid', 'rose')
            self.assertFalse(r2['success'])
            apply_native.assert_called_once()
            r3 = api.sync_desktop_titlebar('light', 'unknown-palette')
            self.assertTrue(r3['success'])
            self.assertEqual(r3['palette'], 'blue', '未知配色回退到默认蓝色')
            self.assertEqual(apply_native.call_args_list[-1].args, ('light', 'blue'))
        with mock.patch.object(srv, 'update_catdb_config') as upd, \
                mock.patch.object(srv, '_apply_native_titlebar_theme', return_value=True) as apply_native2:
            r4 = api.set_desktop_theme('light')
            self.assertTrue(r4['success'])
            upd.assert_called_once_with(desktop_theme='light')
            apply_native2.assert_called_once_with(theme='light')

    def test_titlebar_wiring_in_desktop_and_server(self):
        desk = read('www/desktop.html')
        src = read('server.py')
        for token in ('function syncDesktopTitlebar()',
                      'sync_desktop_titlebar(theme, palette)',
                      'window.pywebview.api.sync_desktop_titlebar(theme, palette)'):
            self.assertIn(token, desk)
        self.assertGreaterEqual(desk.count('syncDesktopTitlebar();'), 4)
        self.assertIn("window.addEventListener('pywebviewready', refreshNow);", desk)
        self.assertIn('function loadServerTheme()', desk)
        self.assertIn("window.addEventListener('pywebviewready', loadServerTheme);", desk)
        self.assertIn('if (!getL() && r && r.success', desk)
        for token in ('def sync_desktop_titlebar(self, theme, palette):',
                      '_apply_dwm_titlebar_attributes(hwnd, theme, palette)',
                      '_install_titlebar_system_hook()',
                      'SystemEvents.UserPreferenceChanged +=',
                      'handle.ToInt64()',
                      '_apply_native_titlebar_theme(theme=theme)',
                      'background_color=_window_bg'):
            self.assertIn(token, src)


if __name__ == '__main__':
    unittest.main(verbosity=2)
