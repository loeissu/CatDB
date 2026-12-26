#!/usr/bin/env python3
"""
手机语音输入 → 电脑实时上屏（豆包喵喵·精调修正版）
UI变更：精致胡须、紧凑行距、猫咪下移、字体沉底
"""

import time as _clock
_APP_START_TS = _clock.time()  # 置于所有 import 之前：统计模块导入耗时（启动优化用）

import asyncio
import socket
import json
import platform
import sys
import threading
import time
import logging
import argparse
import queue
import secrets
import ipaddress
import hmac
import html
import re
import os
import signal
import webbrowser
from urllib.parse import urlsplit
from aiohttp import web
import aiohttp


# ---- pyautogui 懒加载：其依赖链（pyscreeze→cv2→numpy/PIL）较重，
#      冷启动时可省约 0.3-1s，只在首次模拟键鼠操作时才真正 import ----
class _LazyModule:
    def __init__(self, name, after_load=None):
        object.__setattr__(self, '_name', name)
        object.__setattr__(self, '_after', after_load)
        object.__setattr__(self, '_mod', None)

    def _load(self):
        mod = object.__getattribute__(self, '_mod')
        if mod is None:
            import importlib
            mod = importlib.import_module(object.__getattribute__(self, '_name'))
            after = object.__getattribute__(self, '_after')
            if after is not None:
                after(mod)
            object.__setattr__(self, '_mod', mod)
        return mod

    def __getattr__(self, key):
        return getattr(self._load(), key)

    def __setattr__(self, key, value):
        setattr(self._load(), key, value)


def _pyautogui_init(mod):
    mod.PAUSE = 0
    mod.FAILSAFE = False  # 远程触控板控制场景，禁用左上角安全保护（否则移动到角落会抛异常）


pyautogui = _LazyModule('pyautogui', _pyautogui_init)
import pyperclip
import subprocess

try:
    import webview  # 桌面 GUI 依赖；未安装时仍可 --minimized/纯后端运行
except ImportError:
    webview = None

__version__ = "2.5.7"

# 兼容 Windows 打包后控制台默认 GBK 编码，避免输出 emoji 时 UnicodeEncodeError
try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except Exception:
    pass

# 日志配置
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger('catdb')

# 剪贴板操作锁 / 已同步文本状态锁 / 配置文件读写锁
clipboard_lock = threading.Lock()
_text_lock = threading.Lock()
_config_lock = threading.RLock()

# 程序注入输入后的抑制截止时间（monotonic）：防止残留的注入按键被误判为「电脑介入」
_injected_input_until = 0.0
_unicode_fallback_warned = False

# ============== 全局状态 & 同步原语 ==============
connected_clients = set()
client_configs = {}
_clients_lock = threading.Lock()  # 保护 connected_clients / client_configs

def get_clients_snapshot():
    """线程安全地获取客户端快照"""
    with _clients_lock:
        return list(connected_clients), dict(client_configs)

def add_client(ws):
    with _clients_lock:
        connected_clients.add(ws)

def remove_client(ws):
    with _clients_lock:
        connected_clients.discard(ws)
        client_configs.pop(ws, None)

def set_client_config(ws, config):
    with _clients_lock:
        client_configs[ws] = config

def get_detect_keyboard_enabled():
    with _clients_lock:
        return any(c.get('detect_keyboard') for c in client_configs.values())

synced_text = ""
# 手机端实时输入预览：最新文本 + 时间戳（桌面 GUI 轮询展示，随时间过期自动消失）
live_typing_text = ""
live_typing_ts = 0.0
_live_entry = None       # 当前输入会话对应的运行日志条目（LOG_BUFFER 内的 dict 引用）
_live_start_ts = 0.0     # 当前输入会话开始时间
# 输入历史：每次「一次输入」结束（手机清空、回车、自动清空、电脑清屏/介入）时归档一条。
# 独立于运行日志环，持久化到配置目录 input_history.json；手机端「历史」按钮与所有已连接客户端同步。
INPUT_HISTORY = []
INPUT_HISTORY_LOCK = threading.RLock()
INPUT_HISTORY_VERSION = 0
_history_loaded = False
MAX_INPUT_HISTORY = 100
# 单条文本不做截断（方便保存很长的 AI 提示词）；每次写入/加载时按总字符预算
# 频繁淘汰最旧记录，始终完整保留最新一条。30 万字符约 0.9 MB UTF-8 / 0.6 MB UTF-16。
MAX_INPUT_HISTORY_TOTAL_CHARS = 300000
main_loop = None
typing_in_progress = False
rebase_triggered = False  # 标记是否已触发增量模式，避免重复触发
pending_strip_punctuation = False  # 标记下次输入是否需要去除开头标点

# 系统托盘/桌面窗口相关
zeroconf_instance = None  # 保持 Zeroconf 引用，防止 GC 导致服务注销

AUTH_TOKEN = ''  # 连接码（懒加载，见 get_auth_token）

# 切换窗口（Alt+Tab 连续切换）状态：按住 Alt 保持 1 秒，期间再次触发只按 Tab
hotkey_alt_held = False
hotkey_alt_timer = None
hotkey_alt_lock = threading.Lock()

# 触控板模式开关（默认开；GUI 开关会持久化到配置）
touchpad_enabled = True

# pynput 键盘监听器句柄（热键变更时先停旧的再重建，避免重复监听）
HOTKEY_LISTENERS = []

# 全局输入事件队列：钩子回调只做 O(1) 投递，立即返回。
# WH_KEYBOARD_LL / WH_MOUSE_LL 挂在 Windows 系统输入链上，回调线程一旦被
# 锁 / 日志 / 输入注入卡住，全系统输入消息都会被延迟 → 鼠标迟滞 + 拖影。
# 所有加锁、写日志、广播、上屏操作一律挪到普通工作线程执行。
INPUT_EVENT_QUEUE = queue.Queue()
INPUT_WORKER_STARTED = False
MOUSE_POLL_STARTED = False
MOUSE_POLL_STOP = threading.Event()

# ============== 配置项 ==============
# 端口探测范围必须与防火墙放行范围完全一致，否则「已放行但手机仍连不上」
FIREWALL_PORT_LO, FIREWALL_PORT_HI = 5000, 5010
PORT_SCAN_ATTEMPTS = FIREWALL_PORT_HI - FIREWALL_PORT_LO + 1  # 11

CONFIG = {
    'port': FIREWALL_PORT_LO,
    'hotkey': None,   # None 表示用户未显式指定，稍后由持久化配置兜底
}
# ===================================

def parse_args():
    parser = argparse.ArgumentParser(description='豆包喵喵 - 手机语音输入 → 电脑实时上屏')
    parser.add_argument('--port', type=int, default=FIREWALL_PORT_LO, help='初始端口 (默认: 5000)')
    parser.add_argument('--hotkey', type=str, default=None, help='清空快捷键 (默认: f9，可由配置文件覆盖)')
    parser.add_argument('--max-port-attempts', type=int, default=PORT_SCAN_ATTEMPTS,
                        help='最大端口尝试次数 (默认: 11，与防火墙放行范围一致)')
    parser.add_argument('--minimized', action='store_true', help='最小化启动（开机自启模式，不显示窗口）')
    args = parse_args_safe(parser)
    CONFIG['port'] = args.port
    # 关键：未显式传 --hotkey 时保持 None，让持久化配置有机会生效
    CONFIG['hotkey'] = args.hotkey.strip().lower() if args.hotkey else None
    CONFIG['max_port_attempts'] = args.max_port_attempts
    CONFIG['minimized'] = args.minimized


def parse_args_safe(parser):
    """打包成 EXE 后，宿主可能给进程传额外参数；忽略未知参数而不是直接退出。"""
    args, _unknown = parser.parse_known_args()
    return args


def load_persisted_prefs():
    """启动时套用持久化偏好（热键 / 触控板 / 开机自启状态缓存）。"""
    global touchpad_enabled
    cfg = load_catdb_config()
    if not CONFIG.get('hotkey') and cfg.get('hotkey'):
        CONFIG['hotkey'] = str(cfg['hotkey']).strip().lower()
    if 'touchpad_enabled' in cfg:
        touchpad_enabled = _as_bool(cfg['touchpad_enabled'], True)
    CONFIG['auto_start'] = _as_bool(cfg.get('auto_start', False), False)
    CONFIG['hotkey'] = CONFIG.get('hotkey') or 'f9'

# ============== 端口自动探测 ==============
def check_port_available(host, port):
    """
    使用原生 socket 检测端口是否可用。
    返回 True 表示端口空闲，False 表示已被占用。
    Windows 不能设 SO_REUSEADDR（它允许重复绑定到已被占用的端口，导致误判可用）；
    改用 SO_EXCLUSIVEADDRUSE 独占探测。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if platform.system() == 'Windows':
                if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.settimeout(0.1)  # 100ms 超时，快速检测
            s.bind((host, port))
            return True
    except OSError:
        return False

def find_available_port(start_port, host='0.0.0.0', max_attempts=PORT_SCAN_ATTEMPTS):
    """
    从 start_port 开始，依次向下探测可用端口。
    返回第一个可用端口号；若全部占满则返回 None。
    """
    # 绝不允许越过防火墙已放行的端口范围；用户传更大的值也钳制回来
    max_attempts = max(1, min(int(max_attempts), PORT_SCAN_ATTEMPTS))
    for offset in range(max_attempts):
        candidate = start_port + offset
        if check_port_available(host, candidate):
            return candidate
    return None

# 网卡探测缓存：状态轮询频繁调用时避免每次枚举网卡（10 秒内复用；换网后最多 10 秒自动更新）
_IP_CACHE = {'ts': 0.0, 'ip': ''}


def get_local_ip():
    """获取本机局域网 IP（带 10s 缓存）。"""
    now = time.monotonic()
    if _IP_CACHE['ip'] and now - _IP_CACHE['ts'] < 10.0:
        return _IP_CACHE['ip']
    ip = _detect_local_ip()
    _IP_CACHE.update(ts=now, ip=ip)
    return ip


def _detect_local_ip():
    """获取本机最可能被手机访问到的局域网 IP（优先 192.168 > 10 > 172.16-31）。"""
    ips = _detect_list_ips()
    if ips and ips[0] != '127.0.0.1':
        return ips[0]
    # 兜底：尝试连接外网（仅用于让系统选出默认出口网卡），失败则返回 127.0.0.1
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.connect(('8.8.8.8', 80))
            return s.getsockname()[0]
    except Exception:
        return '127.0.0.1'

def compute_diff_ex(old, new):
    """返回 (删除数, 新增文本, 共同前缀, 共同后缀)。
    多返回两个边界值，便于调用方重建「实际已上屏的文本」。"""
    if old == new:
        return 0, '', len(old), 0
    prefix = 0
    for i in range(min(len(old), len(new))):
        if old[i] == new[i]:
            prefix += 1
        else:
            break
    old_tail, new_tail = old[prefix:], new[prefix:]
    suffix = 0
    for i in range(min(len(old_tail), len(new_tail))):
        if old_tail[-(i + 1)] == new_tail[-(i + 1)]:
            suffix += 1
        else:
            break
    suffix = min(suffix, len(old) - prefix, len(new) - prefix)
    del_count = len(old) - prefix - suffix
    add_text = new[prefix:len(new) - suffix] if suffix > 0 else new[prefix:]
    return del_count, add_text, prefix, suffix


def compute_diff(old, new):
    """计算两个字符串的差异：返回 (需要删除的字符数, 需要添加的文本)。"""
    d, a, _p, _s = compute_diff_ex(old, new)
    return d, a


def apply_text_diff(new_txt):
    """在线程池内执行整段上屏流程（含 sleep），不阻塞 asyncio 事件循环。
    关键修复：synced_text 记录「实际已上屏的文本」而非手机原文，
    否则裁剪句首标点后再次编辑会误删正文。"""
    global synced_text, rebase_triggered, pending_strip_punctuation
    with _text_lock:
        old = synced_text
        d_cnt, add_txt, prefix, suffix = compute_diff_ex(old, new_txt)
        if pending_strip_punctuation and d_cnt == 0 and add_txt:
            punctuations = "，。、；：？！\"\"''·…—～,.;:?!'\""
            if add_txt[0] in punctuations:
                add_txt = add_txt[1:]
                logger.debug('✂️ 去除开头标点')
            pending_strip_punctuation = False
        rebase_triggered = False
        if d_cnt:
            send_backspaces(d_cnt)
            logger.debug('⌫ %d', d_cnt)
        if add_txt:
            type_text(add_txt)
            logger.debug('⌨️ %r', add_txt)
        tail = old[len(old) - suffix:] if suffix else ''
        synced_text = old[:prefix] + add_txt + tail
        update_live_typing(new_txt)

# ============== 文本上屏：Windows 默认 Unicode 直输（全程不碰剪贴板） ==============
# 旧实现：保存剪贴板文本 → 写入待上屏文本 → Ctrl+V → sleep(0.1) → 还原剪贴板。
# 问题：
#   1. Electron/Chromium（豆包桌面端等）读取剪贴板是异步的，固定 100ms 后还原时
#      目标程序可能还没读到新文本，结果把已经还原的旧剪贴板内容粘贴出来；
#   2. 只保存/还原纯文本，会把用户原来的图片、文件、富文本剪贴板清空；
#   3. 每次输入都写剪贴板，会污染 Win+V 剪贴板历史/云同步。
# 新实现：默认用 SendInput(KEYEVENTF_UNICODE) 直接向当前焦点窗口注入 Unicode 字符，
# 不读也不写剪贴板，从根上消除竞态；只有非 Windows 或 SendInput 被系统拒绝时才回退到
# 剪贴板粘贴（延长等待并用剪贴板序列号保护，尽量不覆盖用户期间复制的内容）。

class _TextInjectionError(RuntimeError):
    pass


_windows_input_api = None


def text_input_mode():
    """当前默认文本输入方式（供状态面板/测试使用）。"""
    return 'unicode' if platform.system() == 'Windows' else 'clipboard'


def _mark_injected_input(window=0.12):
    """标记接下来一小段时间内的按键事件来自程序注入，避免误触发 Smart Rebase。"""
    global _injected_input_until
    _injected_input_until = max(_injected_input_until, time.monotonic() + window)


def _get_windows_input_api():
    """懒加载 SendInput 所需 ctypes 结构；只应在 Windows 上调用。"""
    global _windows_input_api
    if _windows_input_api is not None:
        return _windows_input_api
    import ctypes
    from ctypes import wintypes as wt
    ULONG_PTR = ctypes.c_size_t

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [('dx', wt.LONG), ('dy', wt.LONG), ('mouseData', wt.DWORD),
                    ('dwFlags', wt.DWORD), ('time', wt.DWORD), ('dwExtraInfo', ULONG_PTR)]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [('wVk', wt.WORD), ('wScan', wt.WORD), ('dwFlags', wt.DWORD),
                    ('time', wt.DWORD), ('dwExtraInfo', ULONG_PTR)]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [('uMsg', wt.DWORD), ('wParamL', wt.WORD), ('wParamH', wt.WORD)]

    class _INPUTUNION(ctypes.Union):
        # 必须带上最大的 MOUSEINPUT 成员：否则 64 位下 sizeof(INPUT) 会算成 32 而不是 40，
        # SendInput 会直接返回 0（ERROR_INVALID_PARAMETER）。
        _fields_ = [('mi', _MOUSEINPUT), ('ki', _KEYBDINPUT), ('hi', _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ('u',)
        _fields_ = [('type', wt.DWORD), ('u', _INPUTUNION)]

    user32 = ctypes.WinDLL('user32', use_last_error=True)
    send_input = user32.SendInput
    send_input.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    send_input.restype = wt.UINT
    _windows_input_api = (_INPUT, _KEYBDINPUT, _INPUTUNION, send_input)
    return _windows_input_api


def _utf16_units(text):
    """把文本拆成 UTF-16 码元列表（emoji 等补充平面字符自动变成代理对）。"""
    raw = str(text).encode('utf-16-le', errors='surrogatepass')
    return [raw[i] | (raw[i + 1] << 8) for i in range(0, len(raw), 2)]


def _send_unicode_windows(text):
    """用 SendInput + KEYEVENTF_UNICODE 直接注入文本，不触碰剪贴板。"""
    INPUT, KEYBDINPUT, INPUTUNION, send_input = _get_windows_input_api()
    import ctypes
    units = _utf16_units(text)
    if not units:
        return True
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004
    CHUNK = 128  # 每批约 128 个字符，避免单次 INPUT 数组过大或灌满目标消息队列
    for start in range(0, len(units), CHUNK):
        chunk = units[start:start + CHUNK]
        items = []
        for unit in chunk:
            for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                items.append(INPUT(type=1, u=INPUTUNION(
                    ki=KEYBDINPUT(0, unit, flags, 0, 0))))
        events = (INPUT * len(items))(*items)
        sent = int(send_input(len(items), events, ctypes.sizeof(INPUT)))
        if sent != len(items):
            err = ctypes.get_last_error()
            raise _TextInjectionError(
                'SendInput 注入 %d/%d 个事件失败（错误码 %s；目标窗口可能以管理员权限运行）'
                % (sent, len(items), err))
        if start + CHUNK < len(units):
            time.sleep(0.004)
    return True


def _send_backspaces_windows(count):
    """用 SendInput 批量注入退格键（VK_BACK）。逐键 40ms 的旧回退在语音修正时会累积成数百毫秒延迟。"""
    INPUT, KEYBDINPUT, INPUTUNION, send_input = _get_windows_input_api()
    import ctypes
    count = int(count or 0)
    if count <= 0:
        return True
    VK_BACK = 0x08
    SCAN_BACK = 0x0E
    KEYEVENTF_KEYUP = 0x0002
    CHUNK = 64
    remaining = count
    while remaining > 0:
        n = min(remaining, CHUNK)
        items = []
        for _ in range(n):
            items.append(INPUT(type=1, u=INPUTUNION(
                ki=KEYBDINPUT(VK_BACK, SCAN_BACK, 0, 0, 0))))
            items.append(INPUT(type=1, u=INPUTUNION(
                ki=KEYBDINPUT(VK_BACK, SCAN_BACK, KEYEVENTF_KEYUP, 0, 0))))
        events = (INPUT * len(items))(*items)
        sent = int(send_input(len(items), events, ctypes.sizeof(INPUT)))
        if sent != len(items):
            err = ctypes.get_last_error()
            raise _TextInjectionError(
                'SendInput 退格注入 %d/%d 个事件失败（错误码 %s）'
                % (sent, len(items), err))
        remaining -= n
        if remaining > 0:
            time.sleep(0.002)
    return True


def _clipboard_has_text_windows():
    """当前剪贴板是否含有文本格式（用于决定回退粘贴后能否安全还原）。"""
    try:
        import ctypes
        from ctypes import wintypes as wt
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
        user32.IsClipboardFormatAvailable.restype = wt.BOOL
        return bool(user32.IsClipboardFormatAvailable(13) or   # CF_UNICODETEXT
                    user32.IsClipboardFormatAvailable(1))      # CF_TEXT
    except Exception:
        return False


def _clipboard_sequence_windows():
    try:
        import ctypes
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.GetClipboardSequenceNumber.restype = ctypes.c_uint32
        return int(user32.GetClipboardSequenceNumber())
    except Exception:
        return None


def _paste_text_via_clipboard(seg, wait=0.3):
    """兼容回退：剪贴板粘贴一段文本。仅在 Unicode 直输不可用时使用。"""
    is_win = platform.system() == 'Windows'
    with clipboard_lock:
        has_text = _clipboard_has_text_windows() if is_win else True
        orig = None
        if has_text:
            try:
                orig = pyperclip.paste()
            except Exception:
                orig = ''
        pyperclip.copy(seg)
        our_seq = _clipboard_sequence_windows() if is_win else None
        if platform.system() == 'Darwin':
            pyautogui.hotkey('command', 'v')
        else:
            pyautogui.hotkey('ctrl', 'v')
        time.sleep(wait)
        # 仅当剪贴板仍是我们写入的内容且原本确有文本时才还原；
        # 若期间用户复制了别的东西绝不覆盖；若原本是图片/文件则保留本次文本，
        # 避免用空字符串把用户剪贴板清空（旧实现的另一个隐性数据丢失问题）。
        if is_win:
            if has_text and (our_seq is None or _clipboard_sequence_windows() == our_seq):
                try:
                    pyperclip.copy(orig if orig is not None else '')
                except Exception:
                    pass
        elif has_text:
            try:
                pyperclip.copy(orig if orig is not None else '')
            except Exception:
                pass


def _warn_unicode_fallback(err):
    global _unicode_fallback_warned
    if not _unicode_fallback_warned:
        _unicode_fallback_warned = True
        logger.warning('⚠️ Unicode 直输不可用，回退剪贴板粘贴（本次有等待保护；%s）', err)
    else:
        logger.debug('Unicode 直输不可用，回退剪贴板粘贴: %s', err)


def type_text(text):
    """
    将文本输入到电脑当前焦点处。
    Windows 默认走 Unicode 直输（不碰剪贴板）；换行符 \n 映射为回车键。
    返回 True 表示执行完成。
    """
    global typing_in_progress
    if not text:
        return True
    text = str(text).replace('\r\n', '\n').replace('\r', '\n')
    release_alt()  # 输入文字前先释放保持中的 Alt，避免组合键干扰
    typing_in_progress = True
    try:
        segments = text.split('\n')
        for i, seg in enumerate(segments):
            if seg:
                if platform.system() == 'Windows':
                    try:
                        _mark_injected_input(0.18)
                        _send_unicode_windows(seg)
                    except Exception as e:
                        _warn_unicode_fallback(e)
                        _mark_injected_input(0.5)
                        _paste_text_via_clipboard(seg)
                else:
                    _mark_injected_input(0.5)
                    _paste_text_via_clipboard(seg)
            if i < len(segments) - 1:
                _mark_injected_input(0.1)
                pyautogui.press('enter')
                time.sleep(0.03)
    finally:
        typing_in_progress = False
    return True

def switch_window():
    """
    执行切换窗口（Alt+Tab 连续切换）。
    首次按住 Alt 并按 Tab；1 秒内再次触发只按 Tab 切到下一个窗口，超时自动释放 Alt。
    返回 True 表示执行成功。
    """
    global hotkey_alt_held, hotkey_alt_timer, typing_in_progress
    with hotkey_alt_lock:
        # 取消上一次的自动释放定时器，重新计时 1 秒
        if hotkey_alt_timer:
            hotkey_alt_timer.cancel()
        typing_in_progress = True
        try:
            if not hotkey_alt_held:
                pyautogui.keyDown('alt')
                hotkey_alt_held = True
            pyautogui.press('tab')
        finally:
            typing_in_progress = False
        hotkey_alt_timer = threading.Timer(1.0, release_alt)
        hotkey_alt_timer.daemon = True
        hotkey_alt_timer.start()
    return True

def release_alt():
    """
    释放保持中的 Alt 键（1 秒无后续切换时由定时器触发，或执行其他动作前主动调用）。
    返回 None。
    """
    global hotkey_alt_held, hotkey_alt_timer
    with hotkey_alt_lock:
        if hotkey_alt_held:
            try:
                pyautogui.keyUp('alt')
            except Exception as e:
                print(f'⚠️ 释放 Alt 失败: {e}')
            hotkey_alt_held = False
        hotkey_alt_timer = None

# 安全：仅允许白名单内的命令（防止任意代码执行）
ALLOWED_COMMANDS = {
    'notepad': ['notepad.exe'],
    'calc': ['calc.exe'],
    'explorer': ['explorer.exe'],
}

# 按键白名单：手机端传来的 keys 字符串必须先过这一关，
# 否则「打开 cmd + 任意按键 + 回车」可组合成未授权命令执行。
ALLOWED_KEYS = set('abcdefghijklmnopqrstuvwxyz0123456789') | {
    'alt', 'ctrl', 'shift', 'win', 'cmd', 'tab', 'enter', 'return', 'backspace',
    'delete', 'space', 'esc', 'escape', 'up', 'down', 'left', 'right',
    'home', 'end', 'pageup', 'pagedown', 'insert', 'printscreen', 'capslock',
    'numlock', 'scrolllock', 'pause',
} | {'f%d' % i for i in range(1, 13)}


def validate_key_combo(parts):
    """按键组合是否全部落在白名单内。"""
    return bool(parts) and all(p in ALLOWED_KEYS for p in parts)


def execute_shortcut(sc):
    """执行手机端发送的自定义快捷键动作。返回是否成功。"""
    stype = sc.get('type') if isinstance(sc, dict) else None
    try:
        if stype == 'keys':
            parts = [p.strip().lower() for p in str(sc.get('keys') or '').split('+') if p.strip()]
            if not validate_key_combo(parts):
                logger.warning('拒绝非白名单按键组合: %s', parts)
                return False
            if len(parts) == 2 and 'alt' in parts and 'tab' in parts:
                switch_window()
            elif len(parts) == 1:
                release_alt()
                _mark_injected_input(0.08)
                pyautogui.press(parts[0])
            else:
                release_alt()
                _mark_injected_input(0.12)
                pyautogui.hotkey(*parts)
        elif stype == 'action':
            release_alt()
            action = sc.get('action')
            if action == 'enter':
                _mark_injected_input(0.08)
                pyautogui.press('enter')
            elif action == 'clear':
                reset_synced_text()
                return True
            elif action == 'rebase':
                if main_loop:
                    asyncio.run_coroutine_threadsafe(broadcast_rebase(), main_loop)
                return True
            else:
                return False
        elif stype == 'script':
            release_alt()
            cmd_name = str(sc.get('cmd') or '').strip().lower()
            if not cmd_name or cmd_name not in ALLOWED_COMMANDS:
                logger.warning('拒绝执行非白名单命令: %s', cmd_name)
                return False
            try:
                subprocess.Popen(ALLOWED_COMMANDS[cmd_name], shell=False)
            except Exception as e:
                logger.error('启动命令失败: %s', e)
                return False
        else:
            return False
        if get_detect_keyboard_enabled():
            reset_synced_text()
        return True
    except Exception as e:
        logger.warning('⚠️ 快捷键执行失败: %s', e)
        return False

# 触控板虚拟鼠标位置：累积增量做绝对定位，规避 Windows 高频 SetCursorPos 后读取位置滞后导致的“抖动不移动”
touchpad_pos = None

def move_cursor_by(dx, dy):
    """
    按增量移动鼠标：基于虚拟位置累积做绝对定位，避免每次读实际光标位置造成位移抵消。
    参数 dx/dy: 相对位移（像素）。
    """
    global touchpad_pos
    if dx == 0 and dy == 0:
        return
    if touchpad_pos is None:
        touchpad_pos = pyautogui.position()
    sw, sh = pyautogui.size()
    tx = min(max(0, touchpad_pos[0] + dx), sw - 1)
    ty = min(max(0, touchpad_pos[1] + dy), sh - 1)
    touchpad_pos = (tx, ty)
    pyautogui.moveTo(tx, ty)

def handle_touch(msg):
    """
    执行手机端触控板发送的触摸动作。
    参数 msg: 前端传来的触控消息 {action, dx, dy}（dx/dy 已按灵敏度换算）。
    返回 True 表示执行成功，False 表示参数无效或执行失败。
    """
    global touchpad_pos
    action = msg.get('action')
    try:
        if action == 'move':
            move_cursor_by(msg.get('dx', 0), msg.get('dy', 0))
        elif action == 'tap':
            touchpad_pos = None  # 点击后重新同步实际位置
            pyautogui.click()
        elif action == 'double_tap':
            touchpad_pos = None
            pyautogui.doubleClick()
        elif action == 'right_tap':
            touchpad_pos = None
            pyautogui.rightClick()
        elif action == 'scroll':
            pyautogui.scroll(msg.get('dy', 0))
        elif action == 'drag_start':
            touchpad_pos = None  # 按下前重新同步实际位置
            pyautogui.mouseDown()
        elif action == 'drag_move':
            move_cursor_by(msg.get('dx', 0), msg.get('dy', 0))
        elif action == 'drag_end':
            touchpad_pos = None  # 松开后重新同步实际位置
            pyautogui.mouseUp()
        else:
            return False
        return True
    except Exception as e:
        logger.warning(f'⚠️ 触控执行失败: {e}')
        return False

def send_backspaces(count):
    global typing_in_progress
    try:
        count = int(count or 0)
    except (TypeError, ValueError):
        return
    if count <= 0: return
    release_alt()  # 回退输入前先释放保持中的 Alt，避免干扰组合键
    typing_in_progress = True
    try:
        _mark_injected_input(0.02 * count + 0.1)
        if platform.system() == 'Windows':
            try:
                _send_backspaces_windows(count)
                return
            except Exception as e:
                logger.warning('⚠️ 批量退格失败，回退逐键退格: %s', e)
        for i in range(count):
            pyautogui.press('backspace')
            if i < count - 1: time.sleep(0.04)
    finally: typing_in_progress = False

# ============== 手机图片 → 电脑剪贴板并粘贴到光标处 ==============
def _set_image_clipboard(img):
    """把 PIL 图片写入 Windows 剪贴板（CF_DIB）"""
    import ctypes
    import struct
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    CF_DIB = 8
    GMEM_MOVEABLE = 0x0002
    GMEM_ZEROINIT = 0x0040

    # 必须显式声明指针/句柄签名，否则 64 位下 GlobalLock 返回的指针会被截断成 0 → 崩溃
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    img = img.convert('RGBA')
    w, h = img.size
    # 转 BGRA 自下而上（bottom-up DIB），兼容绝大多数粘贴目标。
    # 用单块 bytearray 逐行累积，避免 rows 列表+join 产生两份全图拷贝，降低大图峰值内存
    raw = bytearray(w * h * 4)
    off = 0
    for y in range(h - 1, -1, -1):
        row = img.crop((0, y, w, y + 1)).tobytes('raw', 'BGRA')
        raw[off:off + len(row)] = row
        off += len(row)
    header = struct.pack('<LiiHHIIiiII', 40, w, h, 1, 32, 0, len(raw), 0, 0, 0, 0)
    size = len(header) + len(raw)

    opened = False
    for _ in range(25):  # 剪贴板可能被其它程序短暂占用，重试最多约 0.25s
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.01)
    if not opened:
        raise OSError('OpenClipboard 失败（剪贴板正被其它程序占用）')
    try:
        user32.EmptyClipboard()
        h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, size)
        if not h_mem:
            raise OSError('GlobalAlloc 失败')
        ptr = kernel32.GlobalLock(h_mem)
        try:
            ctypes.memmove(ptr, header, len(header))
            ctypes.memmove(ptr + len(header), raw, len(raw))
        finally:
            kernel32.GlobalUnlock(h_mem)
        if not user32.SetClipboardData(CF_DIB, h_mem):
            # 失败时释放内存，避免泄漏
            kernel32.GlobalFree(h_mem)
            raise OSError('SetClipboardData 失败')
        # 成功后内存归剪贴板所有，不再释放
    finally:
        user32.CloseClipboard()

def paste_image_to_computer(image_bytes, do_paste=True):
    """把手机发来的图片放进剪贴板，并 Ctrl+V 粘贴到电脑当前光标处"""
    global typing_in_progress
    if not image_bytes:
        return False, '空数据'
    try:
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(image_bytes))
        img.load()
        if img.width > 4096 or img.height > 4096:
            img.thumbnail((4096, 4096), Image.LANCZOS)
        _set_image_clipboard(img)
        if do_paste and platform.system() == 'Windows':
            typing_in_progress = True
            try:
                _mark_injected_input(0.2)
                pyautogui.hotkey('ctrl', 'v')
                time.sleep(0.05)
            finally:
                typing_in_progress = False
        logger.info('🖼️ 已接收手机图片 %dx%d → 剪贴板' % (img.width, img.height))
        return True, '%dx%d' % (img.width, img.height)
    except Exception as e:
        logger.error('接收图片失败: %s', e)
        return False, str(e)

def _resource_path(rel):
    """返回打包后(sys._MEIPASS)或源码目录下的资源绝对路径"""
    if hasattr(sys, '_MEIPASS'):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, rel)

async def handle_index(req):
    """手机页面：唯一事实来源为 www/index.html（源码 / PyInstaller datas 打包同一份）"""
    try:
        p = _resource_path(os.path.join('www', 'index.html'))
        with open(p, 'r', encoding='utf-8') as f:
            html = f.read()
        return web.Response(text=html, content_type='text/html', headers={'Cache-Control': 'no-store'})
    except Exception as e:
        logger.error('读取 www/index.html 失败: %s', e)
        return web.Response(
            text='<meta charset="utf-8"><h3 style="font-family:sans-serif">豆包喵喵资源缺失</h3>'
                 '<p style="font-family:sans-serif">未找到 www/index.html，请检查安装是否完整。</p>',
            content_type='text/html', status=500)
def get_auth_token():
    """连接码：首次启动生成并持久化；二维码与地址自动带上，手机无感连接。"""
    global AUTH_TOKEN
    if AUTH_TOKEN:
        return AUTH_TOKEN
    with _config_lock:
        cfg = load_catdb_config()
        tok = str(cfg.get('auth_token') or '').strip()
        if not tok:
            tok = secrets.token_urlsafe(18)
            cfg['auth_token'] = tok
            save_catdb_config(cfg)
            logger.info('🔑 已生成连接码（保存在配置中，重启不变）')
    AUTH_TOKEN = tok
    return tok


def ws_authorized(req):
    """WebSocket 连接码校验（常数时间比较，防时序侧信道）。"""
    provided = str(req.query.get('k') or '').strip()
    return bool(provided) and hmac.compare_digest(provided, get_auth_token())


def mobile_url(ip=None, port=None):
    """手机访问地址（自带连接码）。桌面 GUI / 二维码 / 日志共用同一来源。"""
    ip = ip or get_local_ip()
    port = port or CONFIG.get('port', FIREWALL_PORT_LO)
    return 'http://%s:%s/?k=%s' % (ip, port, get_auth_token())


def safe_host(raw):
    """二维码 / 连接页的 ip 参数来自 query，只接受合法主机名字符。"""
    raw = str(raw or '').strip()
    return raw if re.fullmatch(r'[A-Za-z0-9._:-]{1,120}', raw) else ''


def is_loopback_request(req):
    """HTTP 请求是否来自本机回环地址（桌面 GUI / 本地排障）。"""
    remote = str(getattr(req, 'remote', '') or '')
    try:
        return ipaddress.ip_address(remote).is_loopback
    except ValueError:
        return remote.startswith('127.') or remote == '::1'


def _headers_dict(req):
    h = getattr(req, 'headers', None)
    return h if h is not None else {}


def _is_loopback_hostname(host):
    h = str(host or '').strip().lower().strip('[]')
    if h == 'localhost':
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def is_loopback_host_header(raw_host):
    """校验 Host 头是否是回环主机（防 DNS Rebinding 把外部域名解析到 127.0.0.1）。"""
    host = str(raw_host or '').strip()
    if not host:
        return True  # HTTP/1.0 或测试桩
    if host.startswith('['):
        hostname = host[1:].split(']', 1)[0]
    elif host.count(':') == 1:
        hostname = host.rsplit(':', 1)[0]
    else:
        hostname = host
    return _is_loopback_hostname(hostname)


def is_local_page_request(req):
    """本机展示页（二维码/连接页）访问校验：回环来源 + 回环 Host。

    这两页由桌面窗口（pywebview 的 file:// 页面）或本机浏览器打开；file:// 页
    加载 http://127.0.0.1 的图片时 Sec-Fetch-Site 可能是 cross-site，因此这里
    不像控制 API 那样要求同源头，但仍拒绝局域网来源与非回环 Host。
    """
    if not is_loopback_request(req):
        return False
    headers = _headers_dict(req)
    host = headers.get('Host') or headers.get('host') or ''
    return (not host) or is_loopback_host_header(host)


def is_trusted_local_request(req):
    """本机控制面请求防护：回环来源 + 回环 Host + 同源 Origin + 同源 Sec-Fetch-Site。

    仅判断 remote==127.0.0.1 不够：恶意网页可以用 no-cors POST 打本机端口（CSRF），
    或通过 DNS Rebinding 把自己的域名指向 127.0.0.1。这里一并校验 Host / Origin /
    Sec-Fetch-Site，阻断浏览器侧跨站请求；无这些头的本机脚本/curl 仍可使用。
    """
    if not is_loopback_request(req):
        return False
    headers = _headers_dict(req)
    host = headers.get('Host') or headers.get('host') or ''
    if host and not is_loopback_host_header(host):
        return False
    origin = headers.get('Origin') or headers.get('origin') or ''
    if origin:
        try:
            u = urlsplit(origin)
            if u.scheme not in ('http', 'https') or not _is_loopback_hostname(u.hostname):
                return False
            if u.port is not None and u.port != int(CONFIG.get('port', FIREWALL_PORT_LO)):
                return False
        except Exception:
            return False
    sfs = headers.get('Sec-Fetch-Site') or headers.get('sec-fetch-site') or ''
    if sfs and str(sfs).strip().lower() not in ('same-origin', 'none'):
        return False
    return True


def _as_bool(value, default=False):
    """宽容但确定的布尔转换：避免字符串 'false' 被 bool() 当成 True。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ('1', 'true', 'yes', 'on'):
            return True
        if s in ('0', 'false', 'no', 'off', ''):
            return False
    return bool(default)


ALLOWED_HOTKEYS = {'f1', 'f2', 'f3', 'f4', 'f5', 'f6', 'f7', 'f8', 'f9', 'f10', 'f11', 'f12',
                   'insert', 'home', 'end', 'delete', 'backspace', 'enter'}


def validate_hotkey(hotkey):
    return str(hotkey or '').strip().lower() in ALLOWED_HOTKEYS


def _disable_nagle_for_request(req):
    """为 WebSocket 连接关闭 Nagle：小包实时同步避免 40~200ms 的 Nagle/延迟 ACK 卡顿。"""
    try:
        tr = getattr(req, 'transport', None)
        if tr is None:
            proto = getattr(req, '_protocol', None)
            tr = getattr(proto, 'transport', None) if proto is not None else None
        if tr is None:
            return False
        sock = tr.get_extra_info('socket')
        if sock is None:
            return False
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return True
    except Exception:
        return False


async def handle_websocket(req):
    """手机端 WebSocket：连接码鉴权 + 阻塞 GUI 操作全部下沉到线程池。"""
    _disable_nagle_for_request(req)
    if not ws_authorized(req):
        logger.warning('⛔ 拒绝未授权连接（连接码无效），来自 %s', req.remote)
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.close(code=4401, message=b'unauthorized')
        return ws
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(req)
    add_client(ws)
    loop = asyncio.get_running_loop()
    logger.info('📱 手机已连接（当前 %d 台）', len(get_clients_snapshot()[0]))
    global synced_text, pending_strip_punctuation, touchpad_enabled
    try:
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except (ValueError, TypeError):
                logger.warning('⚠️ 忽略非法 JSON 消息')
                continue
            if not isinstance(data, dict):
                logger.warning('⚠️ 忽略非对象消息')
                continue
            dtype = data.get('type')
            if dtype == 'config':
                set_client_config(ws, {'detect_keyboard': data.get('detectKeyboard')})
            elif dtype == 'ping':
                try:
                    await ws.send_json({'type': 'pong'})
                except Exception:
                    pass
            elif dtype == 'diff':
                new_txt = data.get('newText', '')
                if not isinstance(new_txt, str):
                    logger.warning('⚠️ 忽略非字符串 newText')
                    continue
                # type_text / send_backspaces 内含 time.sleep，必须放线程池
                await loop.run_in_executor(None, apply_text_diff, new_txt)
            elif dtype == 'reset':
                clear_synced_text_state()
                logger.info('🔄 重置')
            elif dtype == 'history_list':
                try:
                    await ws.send_json({'type': 'history_list', 'items': get_input_history()})
                except Exception:
                    pass
            elif dtype == 'history_add':
                raw_item = data.get('item')
                saved, _added = upsert_input_history(raw_item)
                client_id = ''
                if isinstance(raw_item, dict):
                    client_id = str(raw_item.get('id') or '').strip()[:80]
                try:
                    await ws.send_json({'type': 'history_ack', 'clientId': client_id,
                                        'id': (saved or {}).get('id', '')})
                    await ws.send_json({'type': 'history_list', 'items': get_input_history()})
                except Exception:
                    pass
            elif dtype == 'history_clear':
                clear_input_history()
                try:
                    await ws.send_json({'type': 'history_list', 'items': get_input_history()})
                except Exception:
                    pass
            elif dtype == 'shortcut':
                ok = await loop.run_in_executor(None, execute_shortcut, data.get('sc') or {})
                try:
                    await ws.send_json({'type': 'shortcut_result', 'ok': ok})
                except Exception:
                    pass
            elif dtype == 'touch':
                if not touchpad_enabled:
                    logger.info('触控板模式已关闭，忽略手机触控指令')
                else:
                    await loop.run_in_executor(None, handle_touch, data)
            elif dtype == 'touchpad_toggle':
                touchpad_enabled = _as_bool(data.get('enabled', True), True)
                logger.info('触控板模式: %s', '开启' if touchpad_enabled else '关闭')
            elif dtype == 'image':
                import base64
                payload = data.get('data') or data.get('b64') or ''
                if isinstance(payload, str) and payload.startswith('data:') and ',' in payload:
                    payload = payload.split(',', 1)[1]
                try:
                    raw = base64.b64decode(payload)
                except Exception:
                    raw = b''
                ok, info = await loop.run_in_executor(None, paste_image_to_computer, raw)
                try:
                    await ws.send_json({'type': 'image_result', 'ok': ok, 'info': str(info)})
                except Exception:
                    pass
    finally:
        remove_client(ws)
        logger.info('📱 断开（剩余 %d 台）', len(get_clients_snapshot()[0]))
    return ws

async def broadcast_clear_with_blur():
    for ws in list(connected_clients):
        try: await ws.send_json({'type': 'clear_with_blur'})
        except: pass

async def broadcast_rebase():
    for ws in get_clients_snapshot()[0]:
        try: await ws.send_json({'type': 'rebase'})
        except: pass


async def broadcast_history_update():
    """把最新输入历史推给所有已连接手机，保证多设备/电脑清空后的记录一致。"""
    payload = {'type': 'history_update', 'items': get_input_history()}
    for ws in get_clients_snapshot()[0]:
        try:
            await ws.send_json(payload)
        except Exception:
            pass


def _schedule_history_broadcast():
    if not get_clients_snapshot()[0]:
        return
    if main_loop is None:
        return
    try:
        if main_loop.is_running():
            asyncio.run_coroutine_threadsafe(broadcast_history_update(), main_loop)
    except Exception:
        pass

def update_live_typing(txt):
    """手机端输入实时预览 + 写入运行日志：
    - 新会话开始时在日志中落一条「正在输入」（记录开始时间）
    - 会话期间实时更新该条内容（日志内刷新，不额外弹徽标）
    - 结束（clear_live_typing）时固化为「输入完成 起→止：内容」，关闭客户端才消失
    每次更新递增 LOG_VERSION，桌面端据此刷新同一条日志（条数不变也能刷新）。"""
    global live_typing_text, live_typing_ts, _live_entry, _live_start_ts, LOG_VERSION
    txt = txt or ''
    now = time.time()
    with LOG_BUFFER_LOCK:
        if txt and _live_entry is None:
            _live_start_ts = now
            entry = {'time': time.strftime('%H:%M:%S'), 'level': 'info',
                     'msg': f'📱 正在输入：{txt}', '_live': True, '_start_ts': now}
            LOG_BUFFER.append(entry)
            _live_entry = entry
            LOG_VERSION += 1
        elif txt and _live_entry is not None:
            new_msg = f'📱 正在输入：{txt}'
            if _live_entry.get('msg') != new_msg:
                _live_entry['msg'] = new_msg
                LOG_VERSION += 1
    live_typing_text = txt
    live_typing_ts = now


def clear_live_typing():
    """结束当前输入会话：把日志中的「正在输入」固化为完成记录，并归档到输入历史。"""
    global live_typing_text, live_typing_ts, _live_entry, _live_start_ts, LOG_VERSION
    entry = _live_entry
    txt = live_typing_text
    start_ts = _live_start_ts or (entry.get('_start_ts') if entry else 0)
    if entry is not None:
        start = time.strftime('%H:%M:%S', time.localtime(entry.get('_start_ts') or time.time()))
        end = time.strftime('%H:%M:%S')
        dur = ''
        s = entry.get('_start_ts')
        if s:
            dur = f'（{max(0, int(time.time() - s))}s）'
        with LOG_BUFFER_LOCK:
            if entry in LOG_BUFFER:  # 若已被 400 条环形缓冲挤出则跳过
                if txt:
                    entry['msg'] = f'📱 输入完成 {start}→{end}{dur}：{txt}'
                else:
                    entry['msg'] = f'📱 输入完成 {start}→{end}{dur}'
                entry.pop('_live', None)
                entry.pop('_start_ts', None)
                LOG_VERSION += 1
    if entry is not None and txt and txt.strip():
        try:
            record_input_history(txt, start_ts=start_ts or None)
        except Exception as e:
            logger.warning('记录输入历史失败: %s', e)
    _live_entry = None
    _live_start_ts = 0.0
    live_typing_text = ''
    live_typing_ts = 0.0


def clear_synced_text_state():
    """彻底清空当前同步上下文（手机清空 / 电脑清屏热键共用）。"""
    global synced_text, rebase_triggered, pending_strip_punctuation
    with _text_lock:
        synced_text = ""
        rebase_triggered = False
        pending_strip_punctuation = True
    clear_live_typing()

def reset_synced_text():
    global synced_text, rebase_triggered, pending_strip_punctuation
    if typing_in_progress: return
    if rebase_triggered: return  # 已触发过增量模式，等待手机端新输入后再允许触发
    with _text_lock:
        if not synced_text:
            return
        synced_text = ""
        rebase_triggered = True  # 标记已触发
        pending_strip_punctuation = True  # 下次输入需要检查标点
        clear_live_typing()
        logger.info('🔄 电脑端输入，触发增量同步')
        if main_loop: asyncio.run_coroutine_threadsafe(broadcast_rebase(), main_loop)

def _enqueue_input(kind):
    """输入钩子回调唯一允许调用的函数：O(1) 投递，绝不阻塞。"""
    INPUT_EVENT_QUEUE.put(kind)


def _process_input_events():
    """唯一的输入事件消费者（普通工作线程）。

    所有加锁 / 日志 / 广播 / 上屏操作都在这里做，绝不在钩子回调线程里做。
    """
    while True:
        kind = INPUT_EVENT_QUEUE.get()
        try:
            if kind == 'clear':
                # 电脑按清屏热键：先清空服务端上下文（即使当前没有手机连接也不会留下陈旧状态），
                # 再让手机端丢弃输入框内容且不回传旧文本。
                clear_synced_text_state()
                logger.info('🧹 电脑端清屏热键触发')
                if main_loop:
                    asyncio.run_coroutine_threadsafe(broadcast_clear_with_blur(), main_loop)
            elif kind == 'rebase':
                # apply_text_diff 在上屏全程持有 _text_lock；这期间产生的按键/点击
                # 是 pyautogui 注入的，不能当成「电脑介入」，否则会误触增量同步。
                if not _text_lock.acquire(blocking=False):
                    continue
                _text_lock.release()
                if time.monotonic() < _injected_input_until:
                    # SendInput 投递的按键在函数返回后可能才被键盘钩子消费，短暂抑制避免误判
                    continue
                if get_detect_keyboard_enabled():
                    reset_synced_text()
        except Exception as e:
            logger.debug('输入事件处理异常: %s', e)


def _mouse_click_poll():
    """用 GetAsyncKeyState 轮询鼠标左键，完全不安装 WH_MOUSE_LL 全局钩子。

    旧实现依赖 pynput 的鼠标监听器，它在 Windows 上会挂载系统级低级钩子：
    每一个系统鼠标消息（高回报率鼠标的每次 MOVE 都算）都要穿过 Python 回调；
    该线程一旦被锁 / 日志 / 输入注入卡住，Windows 就会延迟整条输入链，
    表现为鼠标迟滞与长拖影。
    轮询方案不进入消息链，物理上不可能拖慢系统鼠标。
    """
    try:
        import ctypes
        get_async = ctypes.windll.user32.GetAsyncKeyState
    except Exception:
        return
    VK_LBUTTON = 0x01
    prev_down = False
    while not MOUSE_POLL_STOP.wait(0.025):
        try:
            down = bool(get_async(VK_LBUTTON) & 0x8000)
        except Exception:
            return
        if down and not prev_down:
            _enqueue_input('rebase')   # 只检测按下沿，释放不触发
        prev_down = down


def _ensure_input_workers():
    """只启动一次；setup_hotkey 反复重建热键时不会重复起线程 / 钩子。"""
    global INPUT_WORKER_STARTED, MOUSE_POLL_STARTED
    if not INPUT_WORKER_STARTED:
        threading.Thread(target=_process_input_events, daemon=True,
                         name='catdb-input-events').start()
        INPUT_WORKER_STARTED = True
    if MOUSE_POLL_STARTED:
        return
    MOUSE_POLL_STARTED = True
    if platform.system() == 'Windows':
        threading.Thread(target=_mouse_click_poll, daemon=True,
                          name='catdb-mouse-poll').start()
        logger.info('🖱️ 鼠标左键监测已启用（轮询，无全局鼠标钩子）')
    else:
        # 非 Windows 仅用于开发调试：一律不安装全局鼠标钩子
        logger.info('🖱️ 非 Windows 平台跳过鼠标左键监测')


def setup_hotkey():
    """启动（或重建）键盘监听；鼠标左键监测走无钩子轮询，见 _mouse_click_poll。"""
    for l in list(HOTKEY_LISTENERS):
        try:
            l.stop()
        except Exception:
            pass
    HOTKEY_LISTENERS.clear()
    hotkey = CONFIG.get('hotkey', 'f9').strip().lower()
    IGNORED = {'shift','ctrl','alt','cmd','num_lock','scroll_lock','home','end','page_up','page_down','insert','escape','print_screen','pause','f1','f2','f3','f4','f5','f6','f7','f8','f9','f10','f11','f12'}
    _ensure_input_workers()
    try:
        from pynput import keyboard

        # 键盘钩子回调里只做「读键名 + 投递事件」：
        # 不加锁、不打日志、不调度协程、不注入输入、不调用 reset_synced_text。
        def on_press(key):
            try:
                k = key.char if hasattr(key, 'char') else key.name
                if not k: return
                k = k.lower()
                if hotkey and k == hotkey.lower():
                    _enqueue_input('clear')
                elif k not in IGNORED and not typing_in_progress:
                    # typing_in_progress 期间的按键是程序自己注入的，不算电脑介入
                    _enqueue_input('rebase')
            except Exception:
                pass

        kb = keyboard.Listener(on_press=on_press)
        kb.start()
        HOTKEY_LISTENERS.append(kb)
        if hotkey: logger.info('🎹 热键: [%s]', hotkey)
    except Exception as e:
        logger.warning('⚠️  热键需安装 pynput: %s', e)

_QR_CACHE = {}

def _make_qr_png(url):
    cached = _QR_CACHE.get(url)
    if cached is not None:
        return cached
    import qrcode
    from io import BytesIO
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(url)
    qr.make(fit=True)
    buf = BytesIO()
    qr.make_image(fill_color='black', back_color='white').save(buf, format='PNG')
    data = buf.getvalue()
    if len(_QR_CACHE) >= 8:
        _QR_CACHE.clear()
    _QR_CACHE[url] = data
    return data


async def handle_qr(req):
    """二维码 PNG（桌面 GUI 内嵌用）。URL 由服务端生成，自动带连接码。
    二维码里含连接码，只允许本机回环访问，避免局域网设备直接取走连接码。"""
    if not is_local_page_request(req):
        return web.Response(text='仅允许本机访问', status=403)
    try:
        ip = safe_host(req.query.get('ip')) or get_local_ip()
        url = mobile_url(ip, CONFIG.get('port', FIREWALL_PORT_LO))
        return web.Response(body=_make_qr_png(url), content_type='image/png',
                            headers={'Cache-Control': 'no-store'})
    except Exception as e:
        logger.warning('二维码生成失败: %s', e)
        return web.Response(text='QR generation failed', status=500)


async def handle_connect_page(req):
    """连接引导页（托盘「显示二维码」打开）：二维码 + 完整地址 + 连接码 + 一键复制 + 排障。
    页面含连接码，仅本机回环可访问；手机端只应拿到带码地址本身。"""
    if not is_local_page_request(req):
        return web.Response(text='仅允许本机访问', status=403)
    ip = safe_host(req.query.get('ip')) or get_local_ip()
    url = mobile_url(ip, CONFIG.get('port', FIREWALL_PORT_LO))
    token = get_auth_token()
    try:
        import base64
        img = '<img alt="连接二维码" src="data:image/png;base64,%s" ' \
              'style="width:260px;height:260px;image-rendering:pixelated">' % \
              base64.b64encode(_make_qr_png(url)).decode('ascii')
    except Exception as e:
        img = '<p style="color:#b00">二维码生成失败：%s</p>' % html.escape(str(e))
    body = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>豆包喵喵 · 连接手机</title><style>
:root{color-scheme:light dark;--p:#236488;--on-p:#ffffff;--pc:#c7e7ff;--on-pc:#004c6d;--s:#f6fafe;--on-s:#181c20;--sv:#41484d;--sc:#f1f4f9;--sh:#e5e8ed;--olv:#c1c7ce}
@media(prefers-color-scheme:dark){:root{--p:#93cdf6;--on-p:#00344c;--pc:#004c6d;--on-pc:#c7e7ff;--s:#101417;--on-s:#dfe3e7;--sv:#c1c7ce;--sc:#181c20;--sh:#262a2e;--olv:#41484d}}
*{box-sizing:border-box}body{margin:0;padding:32px 20px;background:var(--s);color:var(--on-s);
font-family:Roboto,"Noto Sans SC","Microsoft YaHei UI","Microsoft YaHei",sans-serif;text-align:center}
.card{max-width:480px;margin:0 auto;background:var(--sc);border-radius:28px;padding:28px;box-shadow:0 1px 2px rgba(0,0,0,.12)}
h1{font-size:24px;line-height:32px;font-weight:500;margin:0 0 8px}p{font-size:14px;line-height:22px;color:var(--sv)}
.addr{display:block;width:100%;margin:16px 0;padding:12px 14px;border:0;border-radius:12px;background:var(--sh);
font-family:"Roboto Mono",Consolas,monospace;font-size:13px;line-height:1.5;word-break:break-all;color:var(--on-s)}
button{border:0;border-radius:9999px;height:40px;padding:0 24px;background:var(--p);color:var(--on-p);
font-weight:500;font-size:14px;cursor:pointer;transition:opacity .15s}button:hover{opacity:.9}button:active{opacity:.82}
.code{font-family:"Roboto Mono",Consolas,monospace;background:var(--pc);color:var(--on-pc);padding:3px 8px;border-radius:8px;font-size:13px}
.tips{text-align:left;margin-top:24px;font-size:13px;color:var(--sv);line-height:2;border-top:1px solid var(--olv);padding-top:16px}
</style></head><body><div class="card">
<h1>🐾 用手机扫码连接</h1><p>手机与电脑需在同一 Wi-Fi 下</p>
__CATDB_IMG__
<p>或复制下面的地址，用手机浏览器打开</p>
<code class="addr" id="u">__CATDB_URL__</code>
<button onclick="cp()">复制完整地址</button>
<p style="margin-top:18px">连接码：<span class="code">__CATDB_TOKEN__</span><br>
<span style="font-size:12px">手动填地址时，请粘贴桌面端复制的<b>完整地址</b>（已含连接码）</span></p>
<div class="tips">连不上时依次检查：<br>
① 手机与电脑是否在同一 Wi-Fi（勿用访客网络 / 手机热点）<br>
② Windows 防火墙是否已点「一键放行」<br>
③ 电脑是否切换过网络，可点托盘「显示 IP」重新查看<br>
④ 端口以桌面窗口显示为准，被占用时会自动顺延</div>
</div><script>
function cp(){var t=document.getElementById('u').textContent;
if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(t)}
else{var i=document.createElement('textarea');i.value=t;document.body.appendChild(i);
i.select();document.execCommand('copy');i.remove()}
var b=document.querySelector('button');b.textContent='已复制 ✓';
setTimeout(function(){b.textContent='复制完整地址'},1500)}
</script></body></html>"""
    # 用占位符替换而非 % 格式化：页面 CSS 含 width:100% 等字面百分号
    body = (body.replace('__CATDB_IMG__', img)
                .replace('__CATDB_URL__', html.escape(url))
                .replace('__CATDB_TOKEN__', html.escape(token)))
    return web.Response(text=body, content_type='text/html', headers={'Cache-Control': 'no-store'})

async def handle_desktop(req):
    """桌面 GUI 页面： serving www/desktop.html，供 pywebview 主窗口加载"""
    try:
        base = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(base, 'www', 'desktop.html')
        # PyInstaller 单文件打包后资源在 sys._MEIPASS
        if not os.path.exists(path) and hasattr(sys, '_MEIPASS'):
            path = os.path.join(sys._MEIPASS, 'www', 'desktop.html')
        with open(path, 'r', encoding='utf-8') as f:
            html = f.read()
        return web.Response(text=html, content_type='text/html', headers={'Cache-Control': 'no-store'})
    except Exception as e:
        return web.Response(text=f'desktop.html load failed: {e}', status=500)


async def handle_manifest(req):
    """www/manifest.json：手机页声明了 <link rel="manifest">，浏览器访问时能取到（避免 404）"""
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(base, 'www', 'manifest.json')
    if not os.path.isfile(path):
        return web.Response(status=404)
    with open(path, 'rb') as f:
        data = f.read()
    return web.Response(body=data, content_type='application/manifest+json', headers={'Cache-Control': 'no-cache'})


async def handle_icon(req):
    """www/cat_icon.svg：手机端品牌图标与 PWA manifest 图标"""
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(base, 'www', 'cat_icon.svg')
    if not os.path.isfile(path):
        return web.Response(status=404)
    with open(path, 'rb') as f:
        data = f.read()
    return web.Response(body=data, content_type='image/svg+xml',
                        headers={'Cache-Control': 'public, max-age=86400'})

# ============== 日志回环缓冲（供桌面 GUI 日志面板） ==============
import collections
LOG_BUFFER = collections.deque(maxlen=400)
LOG_BUFFER_LOCK = threading.Lock()
LOG_VERSION = 0  # 每条日志新增/原地更新/清空都会递增，桌面端据此增量刷新

class _RingBufferHandler(logging.Handler):
    """把 INFO/WARN/ERROR 写入内存环，GUI 通过 API 轮询读取"""
    def emit(self, record):
        global LOG_VERSION
        try:
            msg = self.format(record)
            lvl = record.levelname
            if lvl not in ('INFO', 'WARNING', 'ERROR', 'DEBUG'):
                lvl = 'INFO'
            tag = {'INFO': 'info', 'WARNING': 'warn', 'ERROR': 'error', 'DEBUG': 'info'}.get(lvl, 'info')
            with LOG_BUFFER_LOCK:
                LOG_BUFFER.append({'time': time.strftime('%H:%M:%S'), 'level': tag, 'msg': msg})
                LOG_VERSION += 1
        except Exception:
            pass

def _install_ring_handler():
    h = _RingBufferHandler()
    h.setFormatter(logging.Formatter('%(message)s'))
    h.setLevel(logging.INFO)
    logger.addHandler(h)
    return h

_ring_handler = _install_ring_handler()

# ============== 共享辅助（WebviewAPI 与 HTTP JSON API 共用） ==============
def read_log_buffer():
    with LOG_BUFFER_LOCK:
        return [dict(x) for x in LOG_BUFFER]

def get_logs_payload():
    """线程安全地返回日志副本与版本号（WebviewAPI 与 HTTP API 共用）。"""
    with LOG_BUFFER_LOCK:
        return {'success': True, 'logs': [dict(x) for x in LOG_BUFFER], 'version': LOG_VERSION}

def clear_log_buffer():
    global LOG_VERSION
    with LOG_BUFFER_LOCK:
        LOG_BUFFER.clear()
        LOG_VERSION += 1

def _is_private_ip(ip):
    """是否局域网私网地址（192.168.* / 10.* / 172.16-31.*），用于排序优选"""
    try:
        parts = ip.split('.')
        if len(parts) != 4:
            return False
        a, b = int(parts[0]), int(parts[1])
        return a == 10 or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31)
    except Exception:
        return False

_IPS_CACHE = {'ts': 0.0, 'ips': []}


def list_ips():
    now = time.monotonic()
    if _IPS_CACHE['ips'] and now - _IPS_CACHE['ts'] < 10.0:
        return list(_IPS_CACHE['ips'])
    ips = _detect_list_ips()
    _IPS_CACHE.update(ts=now, ips=list(ips))
    return ips


def _ip_priority(ip):
    """手机连接地址优先级：真实家庭/办公 LAN（192.168 / 10）优先于常见 VPN/虚拟网卡网段（172.16-31）。"""
    try:
        parts = ip.split('.')
        if len(parts) != 4:
            return 8
        a, b = int(parts[0]), int(parts[1])
    except Exception:
        return 8
    if a == 169 and b == 254:
        return 7  # APIPA 自动私有地址，通常不可达
    if a == 192 and b == 168:
        return 0
    if a == 10:
        return 1
    if a == 172 and 16 <= b <= 31:
        return 2
    if _is_private_ip(ip):
        return 3
    return 4


def _detect_list_ips():
    ips = []
    try:
        import netifaces
        for iface in netifaces.interfaces():
            for addr in netifaces.ifaddresses(iface).get(netifaces.AF_INET, []):
                ip = addr.get('addr', '')
                if ip and not ip.startswith('127.'):
                    ips.append(ip)
    except Exception:
        try:
            hostname = socket.gethostname()
            ips = [ip for ip in socket.gethostbyname_ex(hostname)[2] if not ip.startswith('127.')]
        except Exception:
            ips = []
    # 去重 + 按可达性排序：192.168.* > 10.* > 172.16-31.* > 其它
    # （旧排序按字符串，172.28.* 会排在 192.168.* 前面，桌面默认二维码指向不可达的虚拟网卡）
    seen = set()
    dedup = [ip for ip in ips if not (ip in seen or seen.add(ip))]
    dedup.sort(key=lambda ip: (_ip_priority(ip), ip))
    if not dedup:
        dedup = ['127.0.0.1']
    return dedup

def catdb_config_dir():
    """配置持久化目录：%APPDATA%/CatDB（Windows），否则仓库目录"""
    try:
        if platform.system() == 'Windows':
            base = os.environ.get('APPDATA') or os.path.expanduser('~')
            d = os.path.join(base, 'CatDB')
        else:
            d = os.path.dirname(os.path.abspath(__file__))
        os.makedirs(d, exist_ok=True)
        return d
    except Exception:
        return os.path.dirname(os.path.abspath(__file__))

def load_catdb_config():
    try:
        with open(os.path.join(catdb_config_dir(), 'config.json'), 'r', encoding='utf-8') as f:
            cfg = json.load(f)
            return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}

def save_catdb_config(cfg):
    """原子写入配置：先写临时文件再 os.replace，避免断电/被杀时留下半截 JSON。"""
    tmp_path = None
    try:
        path = os.path.join(catdb_config_dir(), 'config.json')
        tmp_path = path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        return True
    except Exception as e:
        logger.error('保存配置失败: %s', e)
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return False

def update_catdb_config(**updates):
    """加锁读改写配置：多线程同时切换开关/主题时不会互相覆盖丢键。"""
    with _config_lock:
        cfg = load_catdb_config()
        cfg.update(updates)
        save_catdb_config(cfg)
        return cfg


# ============== 输入历史（手机「历史」按钮 / 清空后可找回） ==============
def input_history_path():
    return os.path.join(catdb_config_dir(), 'input_history.json')


def _normalize_history_item(raw):
    """把磁盘/前端来的历史项规整为安全结构；文本原样保留，仅过滤空白项。"""
    if not isinstance(raw, dict):
        return None
    text = raw.get('text')
    if not isinstance(text, str):
        text = str(text or '')
    if not text.strip():
        return None
    try:
        start_ts = float(raw.get('startTs') or 0)
    except (TypeError, ValueError):
        start_ts = 0.0
    try:
        end_ts = float(raw.get('endTs') or start_ts or 0)
    except (TypeError, ValueError):
        end_ts = start_ts
    if start_ts > end_ts:
        start_ts = end_ts
    try:
        duration = max(0, int(raw.get('duration') or 0))
    except (TypeError, ValueError):
        duration = 0
    item_id = str(raw.get('id') or '').strip()
    if not item_id or len(item_id) > 80:
        item_id = secrets.token_hex(8)
    source = 'phone' if raw.get('source') == 'phone' else 'server'
    return {'id': item_id, 'text': text, 'startTs': round(start_ts, 3),
            'endTs': round(end_ts, 3), 'duration': duration, 'source': source}


HISTORY_PHONE_DEDUPE_SECONDS = 120


def _trim_history_items(items):
    """按时间从新到旧保留历史；超出条数或总字符预算时淘汰更旧条目。

    单条文本永不截断：最新一条即使自身超过总字符预算也完整保留，并清掉其余旧条目。
    返回列表按 endTs 升序（旧→新），与 INPUT_HISTORY 的内部顺序一致。
    """
    ordered = sorted(items, key=lambda x: float(x.get('endTs') or 0), reverse=True)
    kept = []
    total_chars = 0
    for item in ordered:
        if len(kept) >= MAX_INPUT_HISTORY:
            break
        text_len = len(item.get('text') or '')
        if kept and total_chars + text_len > MAX_INPUT_HISTORY_TOTAL_CHARS:
            break
        kept.append(item)
        total_chars += text_len
    kept.reverse()
    return kept


def _history_sort_and_trim_locked():
    """每次保存历史前调用：频繁清理旧记录，避免总量随使用次数增长。"""
    INPUT_HISTORY[:] = _trim_history_items(INPUT_HISTORY)


def _load_input_history_locked():
    """首次访问时从配置目录加载历史；文件损坏/缺失时安全回退为空列表。"""
    global _history_loaded
    if _history_loaded:
        return
    _history_loaded = True
    path = input_history_path()
    if not os.path.isfile(path):
        return
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        logger.warning('读取输入历史失败，已忽略损坏文件: %s', e)
        return
    raw_items = data.get('items') if isinstance(data, dict) else data
    if not isinstance(raw_items, list):
        return
    cleaned = []
    for raw in raw_items:
        item = _normalize_history_item(raw)
        if item:
            cleaned.append(item)
    before_trim = len(cleaned)
    INPUT_HISTORY[:] = _trim_history_items(cleaned)
    # 旧版本遗留的超量历史在加载时就地清理并落盘，不等到下次输入才缩小文件
    if len(INPUT_HISTORY) != before_trim:
        _save_input_history_locked()


def _save_input_history_locked():
    """原子写入历史文件，避免异常退出留下半截 JSON。"""
    path = input_history_path()
    tmp_path = path + '.tmp'
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'items': INPUT_HISTORY}, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        return True
    except Exception as e:
        logger.warning('保存输入历史失败: %s', e)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False


def get_input_history():
    """返回最新在前的历史副本（受条数与总字符预算限制，单条文本不截断）。"""
    with INPUT_HISTORY_LOCK:
        _load_input_history_locked()
        return [dict(x) for x in reversed(INPUT_HISTORY)]


def record_input_history(text, start_ts=None, end_ts=None):
    """归档一次已结束的输入会话；文本为空白时忽略。返回记录或 None。

    手机端清空时会在本地先独立记录并通过 history_add 上报（source='phone'）。
    服务端 clear_live_typing 随后自动归档同一会话时，若已有同文案、时间相近的
    手机记录则跳过，避免同一会话出现两条；手机端离线/未送达的记录仍会由
    history_add 补传，服务端不会覆盖或丢弃。
    """
    global INPUT_HISTORY_VERSION
    now = time.time()
    end = float(end_ts) if end_ts is not None else now
    start = float(start_ts) if start_ts is not None else end
    if start > end:
        start = end
    item = _normalize_history_item({
        'text': text,
        'startTs': start,
        'endTs': end,
        'duration': max(0, int(round(end - start))),
        'source': 'server',
    })
    if not item:
        return None
    with INPUT_HISTORY_LOCK:
        _load_input_history_locked()
        for existing in INPUT_HISTORY:
            if existing.get('source') == 'phone' and existing.get('text') == item['text'] \
                    and abs(float(existing.get('endTs') or 0) - item['endTs']) <= HISTORY_PHONE_DEDUPE_SECONDS:
                return dict(existing)
        INPUT_HISTORY.append(item)
        _history_sort_and_trim_locked()
        _save_input_history_locked()
        INPUT_HISTORY_VERSION += 1
    _schedule_history_broadcast()
    return dict(item)


def upsert_input_history(raw):
    """合并手机端上报的历史项（source='phone'）。返回 (记录, 是否新增)。

    手机端在清空动作发生时先本地落盘再上报，即使当时网络断开或文字尚未同步到
    电脑，记录也不会丢；重新连上后补传，同 id 只保留一条。若服务端已自动归档了
    同一会话（source='server' 且文案相同、时间相近），则复用已有记录，避免重复。
    """
    global INPUT_HISTORY_VERSION
    if not isinstance(raw, dict):
        return None, False
    candidate = dict(raw)
    candidate['source'] = 'phone'
    now = time.time()
    try:
        end_ts = float(candidate.get('endTs') or 0)
    except (TypeError, ValueError):
        end_ts = 0.0
    if end_ts <= 0:
        end_ts = now
        candidate['endTs'] = end_ts
    try:
        start_ts = float(candidate.get('startTs') or 0)
    except (TypeError, ValueError):
        start_ts = 0.0
    if start_ts <= 0 or start_ts > end_ts:
        candidate['startTs'] = end_ts
    if 'duration' not in candidate or candidate.get('duration') is None:
        try:
            candidate['duration'] = max(0, int(round(end_ts - float(candidate.get('startTs') or end_ts))))
        except (TypeError, ValueError):
            candidate['duration'] = 0
    item = _normalize_history_item(candidate)
    if not item:
        return None, False
    added = False
    saved_item = None
    with INPUT_HISTORY_LOCK:
        _load_input_history_locked()
        for existing in INPUT_HISTORY:
            if existing.get('id') == item['id']:
                return dict(existing), False
        for existing in INPUT_HISTORY:
            if existing.get('source') != 'phone' and existing.get('text') == item['text'] \
                    and abs(float(existing.get('endTs') or 0) - item['endTs']) <= HISTORY_PHONE_DEDUPE_SECONDS:
                return dict(existing), False
        INPUT_HISTORY.append(item)
        _history_sort_and_trim_locked()
        _save_input_history_locked()
        INPUT_HISTORY_VERSION += 1
        added = True
        saved_item = dict(item)
    _schedule_history_broadcast()
    return saved_item, added


def clear_input_history():
    """清空全部输入历史（手机端二次确认后调用），并同步所有客户端。"""
    global INPUT_HISTORY_VERSION
    with INPUT_HISTORY_LOCK:
        _load_input_history_locked()
        INPUT_HISTORY.clear()
        _save_input_history_locked()
        INPUT_HISTORY_VERSION += 1
    _schedule_history_broadcast()


def registry_set_autostart(enable):
    """Windows 开机自启（HKCU Run）。非 Windows 直接忽略"""
    if platform.system() != 'Windows':
        return
    import winreg
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE)
    try:
        if enable:
            winreg.SetValueEx(key, "CatDB", 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, "CatDB")
            except FileNotFoundError:
                pass
    finally:
        winreg.CloseKey(key)

def autostart_launcher_path():
    """开机自启包装脚本路径（放在持久化的配置目录，不放临时目录）。"""
    return os.path.join(catdb_config_dir(), 'start-catdb.vbs')


def ensure_autostart_launcher():
    """生成隐藏启动包装脚本，先把 TEMP/TMP 固定到配置目录下的 runtime，再启动 EXE。

    背景：PyInstaller 单文件模式把 _MEIPASS 解压到 TEMP；Windows 清理 %TEMP% 时，
    运行中的资源（www/index.html 等）会消失，造成历史 v2.3.1 的 500/启动异常。
    自启开关不能覆盖掉这个保护，因此由程序自己生成/维护包装脚本。
    仅 Windows 打包版生效；非打包/非 Windows/生成失败时返回 None，由调用方回退直接启动。
    """
    if platform.system() != 'Windows' or not getattr(sys, 'frozen', False):
        return None
    cfg_dir = catdb_config_dir()
    runtime_dir = os.path.join(cfg_dir, 'runtime')
    os.makedirs(runtime_dir, exist_ok=True)
    exe = os.path.abspath(sys.executable)
    vbs_path = autostart_launcher_path()
    tmp_path = vbs_path + '.tmp'

    def q(s):
        return str(s).replace('"', '""')

    lines = [
        'Option Explicit',
        'Dim sh, env',
        'Set sh = CreateObject("WScript.Shell")',
        'Set env = sh.Environment("PROCESS")',
        'env("TEMP") = "%s"' % q(runtime_dir),
        'env("TMP") = "%s"' % q(runtime_dir),
        'sh.Run """%s"" --minimized", 0, False' % q(exe),
        '',
    ]
    try:
        # WSH 原生支持 UTF-16 LE + BOM 的 Unicode .vbs，中文用户名/路径也能正常启动
        with open(tmp_path, 'w', encoding='utf-16', newline='') as f:
            f.write('\r\n'.join(lines))
        os.replace(tmp_path, vbs_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    logger.info('开机自启启动脚本: %s', vbs_path)
    return vbs_path


def refresh_autostart_launcher_if_enabled():
    """v2.5.2：升级后 EXE 文件名/路径变化时，启动时自动刷新自启 VBS 指向当前 EXE。
    避免桌面保留多版本 exe 时开机自启仍拉起旧版本。仅 Windows 打包版且已开启自启生效。"""
    if platform.system() != 'Windows' or not getattr(sys, 'frozen', False):
        return None
    if not CONFIG.get('auto_start'):
        return None
    try:
        return ensure_autostart_launcher()
    except Exception as e:
        logger.warning('刷新开机自启启动脚本失败: %s', e)
        return None


def autostart_command():
    """自启动命令行。

    Windows 打包版优先使用自带的隐藏 VBS 包装脚本（固定 TEMP/TMP + 无黑窗）；
    脚本创建失败时才回退为直接启动 exe --minimized。
    源码运行仍为 python server.py --minimized。
    """
    if getattr(sys, 'frozen', False):
        if platform.system() == 'Windows':
            try:
                launcher = ensure_autostart_launcher()
                if launcher:
                    return f'wscript.exe "{launcher}"'
            except Exception as e:
                logger.warning('生成开机自启启动脚本失败，回退直接启动: %s', e)
        return f'"{sys.executable}" --minimized'
    py = sys.executable
    script = os.path.abspath(__file__)
    return f'"{py}" "{script}" --minimized'

_FILE_HANDLER = None

def init_file_logging():
    """把日志同时写入 %APPDATA%/CatDB/catdb.log，保证无控制台时也能排查问题"""
    global _FILE_HANDLER
    if _FILE_HANDLER is not None:
        return
    try:
        from logging.handlers import RotatingFileHandler
        path = os.path.join(catdb_config_dir(), 'catdb.log')
        # 轮转日志：单文件 2MB × 3 个备份，长期运行不再无限增长
        h = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8')
        h.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
        h.setLevel(logging.INFO)
        logger.addHandler(h)
        _FILE_HANDLER = h
    except Exception:
        pass

def build_status_payload():
    """桌面 GUI / 浏览器共用的状态负载（含连接诊断信息）。"""
    ip = get_local_ip()
    return {
        'success': True,
        'running': service_is_running(),
        'port': CONFIG.get('port', FIREWALL_PORT_LO),
        'ip': ip,
        'ips': list_ips(),
        'touchpad_enabled': bool(touchpad_enabled),
        'hotkey': CONFIG.get('hotkey') or 'f9',
        'auto_start': bool(CONFIG.get('auto_start', False)),
        'service_name': 'CatDB (_catdb._tcp.local.)',
        'version': __version__,
        'input_mode': text_input_mode(),
        'live_typing': live_typing_text,
        'live_typing_ts': live_typing_ts,
        # v2.3.0 新增：连接码 / 带码地址 / 在线设备数 / 端口范围（易排障）
        'auth_token': get_auth_token(),
        'connect_url': mobile_url(ip),
        'clients': len(get_clients_snapshot()[0]),
        'port_range': [FIREWALL_PORT_LO, FIREWALL_PORT_HI],
    }

# ============== HTTP JSON API（浏览器模式 / 调试用，pywebview 走 window.pywebview.api） ==============
# 安全：不再对任意来源开放 CORS。控制接口同时只允许本机访问，
# 避免恶意网页 POST 到 127.0.0.1 触发提权 / 写注册表 / 停服务。
LOCAL_ONLY_HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
}


def _json(data, status=200):
    return web.json_response(data, status=status, headers=LOCAL_ONLY_HEADERS)


def _forbidden():
    return _json({'success': False, 'error': '仅允许本机访问控制接口'}, 403)

async def handle_api_status(req):
    if not is_trusted_local_request(req):
        return _forbidden()
    return _json(build_status_payload())


async def handle_api_logs(req):
    if not is_trusted_local_request(req):
        return _forbidden()
    return _json(get_logs_payload())


async def handle_api_cors(req):
    if not is_trusted_local_request(req):
        return _forbidden()
    return web.Response(status=204, headers=LOCAL_ONLY_HEADERS)

async def handle_api_action(req):
    """统一动作入口：{action: start|stop|touchpad|autostart|hotkey|clear_logs, ...}"""
    global touchpad_enabled
    if not is_trusted_local_request(req):
        return _forbidden()
    headers = _headers_dict(req)
    ctype = str(headers.get('Content-Type') or headers.get('content-type') or '').split(';')[0].strip().lower()
    if ctype != 'application/json':
        # 强制 JSON Content-Type：浏览器跨站表单/文本请求无法不经预检直接触发动作
        return _json({'success': False, 'error': 'Content-Type must be application/json'}, 415)
    try:
        body = await req.json()
    except Exception:
        return _json({'success': False, 'error': 'invalid json'}, 400)
    if not isinstance(body, dict):
        return _json({'success': False, 'error': 'invalid body'}, 400)
    action = body.get('action')
    if action == 'show_window':
        ok = _show_gui_window()
        return _json({'success': ok})
    if action == 'start':
        ok, port = start_service_now()
        return _json({'success': ok, **build_status_payload()})
    if action == 'stop':
        stop_service_now()
        return _json({'success': True, **build_status_payload()})
    if action == 'touchpad':
        touchpad_enabled = _as_bool(body.get('enabled', True), True)
        update_catdb_config(touchpad_enabled=touchpad_enabled)
        logger.info('触控板模式: %s', '开启' if touchpad_enabled else '关闭')
        return _json({'success': True, 'touchpad_enabled': touchpad_enabled})
    if action == 'autostart':
        enabled = _as_bool(body.get('enabled', False), False)
        update_catdb_config(auto_start=enabled)
        CONFIG['auto_start'] = enabled
        registry_set_autostart(enabled)
        logger.info('开机自启：%s', '开启' if enabled else '关闭')
        return _json({'success': True, 'enabled': enabled})
    if action == 'hotkey':
        hk = str(body.get('hotkey', '')).strip().lower()
        if not validate_hotkey(hk):
            return _json({'success': False, 'error': 'hotkey not allowed'}, 400)
        CONFIG['hotkey'] = hk
        update_catdb_config(hotkey=hk)
        if service_is_running():
            setup_hotkey()  # 运行中立即重建监听；未运行时下次启动自动生效
        logger.info('清屏快捷键已设置为: [%s]', hk)
        return _json({'success': True, 'hotkey': hk})
    if action == 'clear_logs':
        clear_log_buffer()
        return _json({'success': True})
    if action in ('allow_firewall', 'firewall_allow'):
        return _json(add_firewall_rule())
    if action == 'firewall_status':
        return _json({'success': True, 'allowed': firewall_rule_exists()})
    return _json({'success': False, 'error': f'unknown action: {action}'}, 400)

# ============== 服务生命周期（可启动/停止的 aiohttp 服务） ==============
service_state = {
    'thread': None,
    'loop': None,
    'ready': threading.Event(),
    'stop_event': None,  # asyncio.Event，由服务线程内的协程创建
    'runner': None,
    'running': False,
}

def service_is_running():
    return bool(service_state['running'])

def _start_service_inner():
    """在子线程里运行 asyncio 服务循环；绑定实际端口后置 ready"""
    async def _serve():
        global main_loop, zeroconf_instance
        main_loop = asyncio.get_event_loop()
        # 端口自动探测
        desired_port = CONFIG.get('port', 5000)
        max_attempts = CONFIG.get('max_port_attempts', PORT_SCAN_ATTEMPTS)
        actual_port = find_available_port(desired_port, max_attempts=max_attempts)
        if actual_port is None:
            logger.error('❌ 无法找到可用端口：从 %d 起的 %d 个端口均被占用', desired_port, max_attempts)
            service_state['running'] = False
            service_state['ready'].set()
            return
        if actual_port != desired_port:
            logger.warning('原始端口 %d 被占用，已自动切换至可用端口: %d', desired_port, actual_port)
        CONFIG['port'] = actual_port

        app = web.Application()
        app.router.add_get('/', handle_index)
        app.router.add_get('/ws', handle_websocket)
        app.router.add_get('/qr', handle_qr)
        app.router.add_get('/connect', handle_connect_page)
        app.router.add_get('/desktop.html', handle_desktop)
        app.router.add_get('/manifest.json', handle_manifest)
        app.router.add_get('/cat_icon.svg', handle_icon)
        # JSON API（浏览器模式的桌面 GUI 使用；pywebview 模式走 window.pywebview.api）
        app.router.add_get('/api/status', handle_api_status)
        app.router.add_get('/api/logs', handle_api_logs)
        app.router.add_post('/api/action', handle_api_action)
        app.router.add_options('/api/action', handle_api_cors)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '0.0.0.0', actual_port)
        await site.start()
        service_state['runner'] = runner
        service_state['running'] = True

        # Zeroconf（异步 API：Windows 默认 ProactorEventLoop 下，同步 Zeroconf() 会抛 EventLoopBlocked，
        # 导致注册一直失败；AsyncZeroconf 兼容 Proactor 循环）
        try:
            from zeroconf.asyncio import AsyncZeroconf, AsyncServiceInfo
            zeroconf_instance = AsyncZeroconf()
            info = AsyncServiceInfo(
                '_catdb._tcp.local.',
                f'CatDB._catdb._tcp.local.',
                addresses=[socket.inet_aton(get_local_ip())],
                port=actual_port,
                properties={'path': '/'},
            )
            # 撞名时自动改名重试（CatDB → CatDB-2…），避免与其他实例/残留广播冲突直接失败
            await zeroconf_instance.async_register_service(info, allow_name_change=True)
            logger.info('🔍 Zeroconf 服务已注册')
        except Exception as e:
            logger.warning('Zeroconf 注册失败（不影响使用）: %s: %s', type(e).__name__, e)

        setup_hotkey()
        refresh_autostart_launcher_if_enabled()

        ip = get_local_ip()
        logger.info('=' * 50)
        logger.info('🚀 豆包喵喵服务已启动')
        logger.info('   本机访问：http://127.0.0.1:%d', actual_port)
        logger.info('   局域网设备访问：http://%s:%d', ip, actual_port)
        logger.info('   📱 手机连接地址（含连接码）：%s', mobile_url(ip, actual_port))
        logger.info('   🔑 连接码：%s', get_auth_token())
        logger.info('=' * 50)
        # 停止信号：用 asyncio.Event，绝不阻塞事件循环
        # （实测：协程里做 threading.Event.wait() 会饿死 Windows Proactor 循环，HTTP 全部超时）
        stop_ev = asyncio.Event()
        service_state['stop_event'] = stop_ev
        service_state['ready'].set()
        await stop_ev.wait()

        logger.info('正在关闭服务...')
        service_state['running'] = False
        if zeroconf_instance:
            try:
                await zeroconf_instance.async_unregister_all_services()
                await zeroconf_instance.async_close()
            except Exception:
                pass
            zeroconf_instance = None
        try:
            await runner.cleanup()
        except Exception:
            pass
        # 停止全局热键/鼠标监听（重启服务时会在 setup_hotkey 中重建）
        for l in list(HOTKEY_LISTENERS):
            try:
                l.stop()
            except Exception:
                pass
        HOTKEY_LISTENERS.clear()
        logger.info('👋 服务已停止')

    service_state['loop'] = asyncio.new_event_loop()
    asyncio.set_event_loop(service_state['loop'])
    try:
        service_state['loop'].run_until_complete(_serve())
    except Exception:
        logger.exception('❌ 服务线程异常退出')
        service_state['running'] = False
        service_state['ready'].set()  # 让等待方立即返回，而不是干等 15s
    finally:
        try:
            service_state['loop'].close()
        except Exception:
            pass

def start_service_now():
    """同步启动服务（若未运行）。返回 (success, port)"""
    if service_is_running():
        return True, CONFIG.get('port', 5000)
    service_state['stop_event'] = None
    service_state['ready'] = threading.Event()
    service_state['running'] = False
    t = threading.Thread(target=_start_service_inner, daemon=True, name='catdb-service')
    service_state['thread'] = t
    t.start()
    service_state['ready'].wait(timeout=15)
    return service_state['running'], CONFIG.get('port', 5000)

def stop_service_now():
    """同步停止服务。返回是否已停止"""
    loop = service_state.get('loop')
    stop_ev = service_state.get('stop_event')
    if loop and stop_ev is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(stop_ev.set)
        except Exception:
            pass
    t = service_state['thread']
    # 若在服务线程内部调用（HTTP 动作 / 请求处理器），不能 join 自己，仅发信号
    cur = threading.current_thread()
    if t is not None and t is not cur and t.is_alive():
        t.join(timeout=8)
    service_state['running'] = False
    return True

# ============== 系统托盘 ==============
tray_icon = None
_tray_active = False       # 系统托盘是否创建成功（决定点 X 是否拦截为「最小化到托盘」）
_gui_window = None         # GUI 模式窗口引用（托盘「打开面板」优先还原该窗口）
_gui_window_creation_done = False  # 启动早期：服务已就绪但窗口还在创建（用于延迟唤起）
_allow_exit = False        # 置 True 后放行真正退出（托盘/界面「退出」时设置）
_SINGLE_INSTANCE_MUTEX = None


# ============== 原生标题栏主题（Windows DWM） ==============
# pywebview 自带的标题栏深浅色只跟随 Windows 系统 AppsUseLightTheme；
# CatDB 桌面端有独立的深浅色/配色设置，因此在窗口显示、切换主题/配色以及
# 系统主题变化时，主动把 CatDB 当前主题同步给 Windows 原生标题栏。
TITLEBAR_PALETTE_COLORS = {
    'rose': {
        'light': ('#fff8f7', '#22191b'),
        'dark': ('#191113', '#efdee0'),
    },
    'blue': {
        'light': ('#f6fafe', '#181c20'),
        'dark': ('#101417', '#dfe3e7'),
    },
    'violet': {
        'light': ('#fdf7ff', '#1d1b20'),
        'dark': ('#141218', '#e6e0e9'),
    },
    'green': {
        'light': ('#f5fbf4', '#171d19'),
        'dark': ('#0f1511', '#dee4de'),
    },
}
_TITLEBAR_STATE = {'theme': 'light', 'palette': 'blue'}
_TITLEBAR_STATE_LOCK = threading.Lock()
_titlebar_system_hook = None
_dwm_set_window_attribute_fn = None


def _normalize_titlebar_state(theme=None, palette=None):
    """校验并记录当前标题栏主题/配色；非法值保持原状态。"""
    if theme not in ('light', 'dark'):
        theme = None
    if palette not in TITLEBAR_PALETTE_COLORS:
        palette = None
    with _TITLEBAR_STATE_LOCK:
        if theme is not None:
            _TITLEBAR_STATE['theme'] = theme
        if palette is not None:
            _TITLEBAR_STATE['palette'] = palette
        return _TITLEBAR_STATE['theme'], _TITLEBAR_STATE['palette']


def _hex_to_colorref(value):
    """#RRGGBB -> Win32 COLORREF（0x00BBGGRR，低字节为 R）。"""
    v = str(value or '').strip().lstrip('#')
    if len(v) != 6:
        raise ValueError('invalid hex color: %r' % (value,))
    try:
        r, g, b = int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)
    except ValueError:
        raise ValueError('invalid hex color: %r' % (value,))
    return r | (g << 8) | (b << 16)


def _dwm_set_window_attribute(hwnd, attr, value):
    """调用 DwmSetWindowAttribute(hwnd, attr, &DWORD(value), 4)。"""
    global _dwm_set_window_attribute_fn
    import ctypes
    from ctypes import wintypes
    if _dwm_set_window_attribute_fn is None:
        fn = ctypes.WinDLL('dwmapi', use_last_error=True).DwmSetWindowAttribute
        fn.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        fn.restype = ctypes.c_long
        _dwm_set_window_attribute_fn = fn
    val = ctypes.c_uint(int(value) & 0xFFFFFFFF)
    return int(_dwm_set_window_attribute_fn(
        wintypes.HWND(int(hwnd)), wintypes.DWORD(int(attr)),
        ctypes.cast(ctypes.pointer(val), ctypes.c_void_p), 4))


def _apply_dwm_titlebar_attributes(hwnd, theme, palette, build=None, set_attr=None):
    """把 CatDB 主题写入 Windows 原生标题栏；返回各次 DWM 调用的 HRESULT 列表。"""
    if set_attr is None:
        set_attr = _dwm_set_window_attribute
    if build is None:
        try:
            build = int(sys.getwindowsversion().build)
        except Exception:
            build = 0
    dark = theme == 'dark'
    results = [set_attr(hwnd, 20, 1 if dark else 0)]  # DWMWA_USE_IMMERSIVE_DARK_MODE
    if build >= 22000:  # Windows 11 22000+ 支持精确指定标题栏/标题文字颜色
        colors = TITLEBAR_PALETTE_COLORS.get(palette, TITLEBAR_PALETTE_COLORS['blue'])
        bg, fg = colors['dark' if dark else 'light']
        # 关闭云母（NONE）再指定纯色，避免 pywebview 深色模式默认开启 Mica 导致色差
        results.append(set_attr(hwnd, 38, 1))  # DWMWA_SYSTEMBACKDROP_TYPE
        results.append(set_attr(hwnd, 35, _hex_to_colorref(bg)))  # DWMWA_CAPTION_COLOR
        results.append(set_attr(hwnd, 36, _hex_to_colorref(fg)))  # DWMWA_TEXT_COLOR
    return results


def _system_apps_use_dark_theme():
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize') as key:
            val, _ = winreg.QueryValueEx(key, 'AppsUseLightTheme')
            return int(val) == 0
    except Exception:
        return False


def _initial_desktop_theme():
    """启动时预估桌面端主题：优先已保存配置，否则跟随 Windows 应用主题。"""
    try:
        t = str(load_catdb_config().get('desktop_theme') or '').strip().lower()
        if t in ('light', 'dark'):
            return t
    except Exception:
        pass
    return 'dark' if _system_apps_use_dark_theme() else 'light'


def _get_gui_window_hwnd():
    w = _gui_window
    if w is None:
        return None
    native = getattr(w, 'native', None)
    if native is None:
        return None
    try:
        handle = native.Handle
        # pythonnet 的 System.IntPtr 不支持 int()，需显式 ToInt64()；兼容普通 int
        try:
            hwnd = int(handle.ToInt64())
        except AttributeError:
            hwnd = int(handle)
        return hwnd if hwnd else None
    except Exception as e:
        logger.debug('获取主窗口 HWND 失败: %s', e)
        return None


def _install_titlebar_system_hook():
    """监听 Windows 系统主题变化：pywebview 的监听会按系统主题改写标题栏，
    这里在它之后重新写回 CatDB 自己的主题（后订阅先/后顺序由 .NET 事件保证按序调用）。"""
    global _titlebar_system_hook
    if platform.system() != 'Windows' or _titlebar_system_hook is not None:
        return
    try:
        from Microsoft.Win32 import SystemEvents

        def _on_user_preference_changed(sender, args):
            try:
                _apply_native_titlebar_theme()
            except Exception:
                pass

        _titlebar_system_hook = _on_user_preference_changed
        SystemEvents.UserPreferenceChanged += _titlebar_system_hook
    except Exception as e:
        logger.debug('标题栏系统主题监听安装失败（不影响切换与启动同步）: %s', e)


def _apply_native_titlebar_theme(theme=None, palette=None):
    """把 CatDB 当前主题/配色应用到原生窗口标题栏；非 Windows/无窗口返回 False。"""
    theme, palette = _normalize_titlebar_state(theme, palette)
    if platform.system() != 'Windows' or _gui_window is None:
        return False
    hwnd = _get_gui_window_hwnd()
    if not hwnd:
        return False
    try:
        results = _apply_dwm_titlebar_attributes(hwnd, theme, palette)
    except Exception as e:
        logger.debug('设置窗口标题栏主题失败: %s', e)
        return False
    _install_titlebar_system_hook()
    return bool(results and results[0] >= 0)


def _on_gui_window_closing():
    """窗口关闭拦截：点 X → 取消关闭、隐藏到系统托盘继续运行；
    仅当 _allow_exit=True（用户从托盘或界面选择「退出」）时才放行真正关闭。"""
    if _allow_exit:
        return
    try:
        w = _gui_window
        if w is not None:
            w.hide()
        logger.info('窗口已最小化到系统托盘（右键托盘图标可「退出」）')
    except Exception as e:
        logger.warning('隐藏窗口到托盘失败: %s', e)
    return False  # 取消本次关闭


_gui_show_retry_lock = threading.Lock()
_gui_show_retry_running = False


def _try_show_gui_window_now():
    """尝试立即把原生窗口唤起到前台；窗口尚未初始化完成时返回 False。"""
    w = _gui_window
    if w is None:
        return False
    gui = getattr(w, 'gui', None)
    native = getattr(w, 'native', None)
    if gui is None or native is None:
        return False
    # 隐藏窗口初始化阶段（Show 后立即 Hide）IsWindowVisible 会短暂为真，必须等页面 loaded
    # 完成后再唤起，避免把初始化瞬态误判为成功导致窗口其实仍隐藏。
    events = getattr(w, 'events', None)
    loaded = getattr(events, 'loaded', None) if events is not None else None
    if loaded is not None and not loaded.is_set():
        return False
    try:
        if hasattr(gui, 'restore'):
            try:
                gui.restore(w.uid)
            except Exception:
                pass
        if hasattr(gui, 'show'):
            gui.show(w.uid)
        else:
            w.restore()
            w.show()
        # 校验窗口真的可见（hidden=True 预创建的窗口在平台实例尚未就绪时 show 可能为空操作）
        try:
            import ctypes
            hwnd = int(native.Handle)
            if hwnd and not ctypes.windll.user32.IsWindowVisible(hwnd):
                return False
        except Exception:
            pass
        return True
    except Exception as e:
        logger.debug('唤起桌面窗口暂未就绪: %s', e)
        return False


def _schedule_gui_show_retry(max_wait=15.0):
    """启动早期窗口尚未就绪时后台短暂重试唤起，避免误判失败退回浏览器。"""
    global _gui_show_retry_running
    with _gui_show_retry_lock:
        if _gui_show_retry_running:
            return
        _gui_show_retry_running = True

    def _worker():
        global _gui_show_retry_running
        try:
            deadline = time.time() + max_wait
            while time.time() < deadline:
                time.sleep(0.25)
                if _try_show_gui_window_now():
                    logger.info('桌面窗口已就绪并唤起')
                    return
        finally:
            with _gui_show_retry_lock:
                _gui_show_retry_running = False

    threading.Thread(target=_worker, daemon=True, name='catdb-show-gui').start()


def _show_gui_window():
    """把已最小化/隐藏的 GUI 窗口恢复到前台（pystray / HTTP 回调线程调用；异常则降级浏览器）。
    直接走平台层 show/restore，避开 Window.show/restore 的 events.shown 20 秒等待：
    --minimized 预创建的 hidden 窗口在首次唤起前 events.shown 可能尚未置位，走封装会卡住并误判失败。"""
    global _gui_window_creation_done
    w = _gui_window
    if w is None:
        # 开机瞬间服务先就绪、窗口实例随后才创建：排程重试并视为已受理
        if not _gui_window_creation_done:
            _schedule_gui_show_retry()
            return True
        return False
    if _try_show_gui_window_now():
        return True
    _schedule_gui_show_retry()
    return True


def _notify_existing_show_window():
    """第二实例启动时通知已运行实例唤起原生桌面窗口（含开机自启隐藏窗口）。"""
    try:
        import urllib.request
        port = int(CONFIG.get('port', 5000))
        req = urllib.request.Request(
            f'http://127.0.0.1:{port}/api/action',
            data=json.dumps({'action': 'show_window'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        return bool(data.get('success'))
    except Exception:
        return False


# ============== Windows 防火墙放行（解决手机扫二维码打不开 / 每启动弹窗） ==============
FIREWALL_RULE_NAME = 'CatDB Desktop (%d-%d)' % (FIREWALL_PORT_LO, FIREWALL_PORT_HI)


def _decode_console(b):
    """netsh 输出自适应解码（UTF-8 Beta 系统 / 传统 GBK 系统都兼容）。
    两个流各自独立回退，绝不原地覆盖后再二次 decode。"""
    if isinstance(b, str):
        return b
    if not b:
        return ''
    for enc in ('utf-8', 'gbk'):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            pass
    return b.decode('gbk', errors='replace')


def _run_netsh(args):
    r = subprocess.run(
        args, capture_output=True, timeout=15,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    r.stdout = _decode_console(r.stdout)
    r.stderr = _decode_console(r.stderr)
    return r


def firewall_rule_exists():
    """检查入站规则是否已添加。多语言 Windows 均可判断，不依赖中文关键字。"""
    try:
        r = _run_netsh(['netsh', 'advfirewall', 'firewall', 'show', 'rule',
                        'name=%s' % FIREWALL_RULE_NAME])
        if r.returncode != 0:
            return False
        text = (r.stdout or '') + ' ' + (r.stderr or '')
        if '没有匹配' in text or 'No rules match' in text:
            return False
        return (FIREWALL_RULE_NAME in text
                or '规则名称' in text or 'Rule Name' in text)
    except Exception:
        return False


def firewall_rule_args():
    """规则参数（list，供普通权限直接执行）。端口范围与探测范围共用常量。"""
    return ['netsh', 'advfirewall', 'firewall', 'add', 'rule',
            'name=%s' % FIREWALL_RULE_NAME, 'dir=in', 'action=allow',
            'protocol=TCP', 'localport=%d-%d' % (FIREWALL_PORT_LO, FIREWALL_PORT_HI),
            'enable=yes', 'profile=private,domain']


def elevated_netsh_command():
    """提权用 lpParameters：不含 exe 名，含空格的值由 list2cmdline 正确加引号。
    （旧实现把 'netsh' 又传了一遍，且规则名被空格拆成 3 段，必然失败）"""
    return subprocess.list2cmdline(firewall_rule_args()[1:])


def add_firewall_rule():
    """主动添加入站放行规则。需要管理员权限；非管理员时尝试提权并复查结果。"""
    if platform.system() != 'Windows':
        return {'success': False, 'error': '仅 Windows 需要防火墙放行'}
    if firewall_rule_exists():
        logger.info('🛡️ 防火墙规则已存在，无需重复添加')
        return {'success': True, 'exists': True}
    rule_args = firewall_rule_args()
    try:
        r = _run_netsh(rule_args)
        if r.returncode == 0 and firewall_rule_exists():
            logger.info('🛡️ 防火墙入站规则已添加（TCP %d-%d）',
                        FIREWALL_PORT_LO, FIREWALL_PORT_HI)
            return {'success': True, 'elevated': False}
        logger.warning('防火墙规则添加失败（普通权限）: %s %s',
                       str(r.stdout).strip()[-200:], str(r.stderr).strip()[-200:])
    except Exception as e:
        logger.warning('防火墙规则添加失败（普通权限）: %s', e)
    try:
        import ctypes
        # lpFile 已经是 netsh，lpParameters 不能再带一次 exe 名；SW_HIDE=0 不弹黑窗
        res = ctypes.windll.shell32.ShellExecuteW(
            None, 'runas', 'netsh', elevated_netsh_command(), None, 0)
        if res <= 32:
            logger.warning('用户取消了防火墙提权确认，手机将无法从局域网访问')
            return {'success': False, 'elevated': False, 'error': '已取消提权'}
        # ShellExecuteW 返回值只代表进程启动成功，必须复查规则是否真的建立
        for _ in range(10):
            if firewall_rule_exists():
                logger.info('🛡️ 防火墙规则已通过提权添加')
                return {'success': True, 'elevated': True}
            time.sleep(0.3)
        return {'success': False, 'elevated': True,
                'error': '提权执行后未检测到规则，请在托盘日志查看 netsh 输出'}
    except Exception as e:
        logger.warning('防火墙提权添加失败: %s', e)
        return {'success': False, 'error': str(e)}


def on_tray_firewall(icon, item):
    r = add_firewall_rule()
    if r.get('success'):
        logger.info('🛡️ 防火墙已放行，手机即可连接（若仍连不上请确认同一 Wi-Fi）')
    else:
        logger.info('🛡️ 防火墙放行未完成：%s', r.get('error', '未知'))


def update_tray_status(status_text, icon_path=None):
    global tray_icon
    if tray_icon is None:
        return
    try:
        if icon_path:
            from PIL import Image
            tray_icon.icon = Image.open(icon_path)
        tray_icon.title = f'豆包喵喵 - {status_text}'
    except Exception:
        pass

def on_tray_open(icon, item):
    # GUI 模式：把已最小化的窗口恢复到前台；纯托盘模式：浏览器打开面板
    if _show_gui_window():
        return
    try:
        webbrowser.open(f'http://127.0.0.1:{CONFIG.get("port", 5000)}/desktop.html')
    except Exception:
        pass

def on_tray_qr(icon, item):
    try:
        webbrowser.open(f'http://127.0.0.1:{CONFIG.get("port", FIREWALL_PORT_LO)}/connect')
    except Exception:
        pass

def on_tray_show_ip(icon, item):
    ip = get_local_ip()
    port = CONFIG.get('port', 5000)
    logger.info('📱 手机访问: %s', mobile_url(ip, port))
    update_tray_status(mobile_url(ip, port))

def on_tray_copy_url(icon=None, item=None):
    """一键复制带连接码的完整地址，直接发给手机即可打开。"""
    try:
        pyperclip.copy(mobile_url())
        logger.info('🔗 已复制手机连接地址: %s', mobile_url())
    except Exception as e:
        logger.warning('复制连接地址失败: %s', e)


def on_tray_exit(icon, item):
    global _allow_exit
    logger.info('用户请求退出，正在关闭...')
    _allow_exit = True  # 放行窗口真正关闭
    if service_is_running():
        stop_service_now()
    try:
        icon.stop()
    except Exception:
        pass
    try:
        w = _gui_window
        if w is not None:
            w.destroy()
    except Exception:
        pass
    if main_loop and not main_loop.is_closed():
        try:
            main_loop.call_soon_threadsafe(main_loop.stop)
        except Exception:
            pass
    os._exit(0)


def _tray_image():
    """托盘图标：优先使用与 EXE 相同的 cat_icon.ico，缺失/损坏时回退内置猫头绘制"""
    from PIL import Image, ImageDraw
    for cand in (_resource_path('cat_icon.ico'),
                 _resource_path(os.path.join('www', 'cat_icon.ico')),
                 _resource_path(os.path.join('www', 'cat_icon.svg'))):
        try:
            if not os.path.exists(cand):
                continue
            im = Image.open(cand)
            im = im.convert('RGBA')
            # 托盘通常 16-32px，取 64px 平滑缩放
            im = im.resize((64, 64), Image.LANCZOS)
            if im.getbbox():
                logger.info('🐾 托盘图标使用 EXE 同款图标: %s', os.path.basename(cand))
                return im
        except Exception:
            continue
    # 回退：内置猫头绘制
    img = Image.new('RGBA', (64, 64), (255, 183, 77, 255))
    draw = ImageDraw.Draw(img)
    draw.ellipse([16, 24, 48, 56], fill='#5D4037')
    draw.ellipse([12, 12, 24, 24], fill='#5D4037')
    draw.ellipse([24, 8, 36, 20], fill='#5D4037')
    draw.ellipse([36, 12, 48, 24], fill='#5D4037')
    draw.ellipse([20, 30, 44, 52], fill='#FFE0B2')
    return img


def create_tray_icon():
    """创建系统托盘图标（菜单项避免 tkinter，二维码直接打开浏览器）"""
    global tray_icon, _tray_active
    try:
        import pystray

        menu = pystray.Menu(
            pystray.MenuItem('🌐 打开面板', on_tray_open, default=True),
            pystray.MenuItem('📱 显示二维码', on_tray_qr),
            pystray.MenuItem('📋 显示 IP', on_tray_show_ip),
            pystray.MenuItem('🔗 复制手机连接地址', on_tray_copy_url),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem('🛡️ 防火墙放行（解决手机连不上）', on_tray_firewall),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem('退出', on_tray_exit),
        )
        tray_icon = pystray.Icon('catdb', _tray_image(), '豆包喵喵 - 服务运行中', menu)
        threading.Thread(target=tray_icon.run, daemon=True).start()
        _tray_active = True
        logger.info('🐾 系统托盘已启动')
        return True
    except Exception as e:
        logger.warning('创建系统托盘失败（不影响主服务）: %s', e)
        return False

# ============== 主入口（--minimized / 托盘静默模式） ==============
def _run_tray_only_mode():
    """纯托盘兜底模式：无 pywebview 或原生窗口创建失败时使用；打开面板只能走浏览器。"""
    ok, port = start_service_now()
    if not ok:
        logger.error('服务启动失败，请检查端口占用后重试')
        return
    create_tray_icon()
    # 主线程保持存活（托盘图标由子线程驱动，这里轮询避免退出）
    try:
        while service_state['running']:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        stop_service_now()


def run_tray_mode():
    """--minimized（开机自启）：仍创建原生 pywebview 窗口但隐藏，
    托盘「打开面板」/ 再次双击桌面图标直接唤起原生窗口，不再打开浏览器页面。"""
    if webview is not None:
        return run_gui_mode(minimized=True)
    return _run_tray_only_mode()

# ============== 桌面 GUI 集成 ==============
class WebviewAPI:
    """给 pywebview 暴露的 API（真实控制服务；逻辑与 HTTP JSON API 共用共享辅助）"""

    def start_service(self):
        ok, port = start_service_now()
        if ok:
            logger.info('服务已启动，端口 %d', port)
        return build_status_payload()

    def stop_service(self):
        stop_service_now()
        logger.info('服务已停止')
        return build_status_payload()

    def get_service_status(self):
        return build_status_payload()

    def get_auto_start(self):
        return {"success": True, "enabled": bool(CONFIG.get('auto_start', False))}

    def get_autostart_status(self):
        return self.get_auto_start()

    def toggle_autostart(self, enabled):
        return self.set_auto_start(enabled)

    def set_auto_start(self, enabled):
        try:
            enabled = _as_bool(enabled, False)
            update_catdb_config(auto_start=enabled)
            CONFIG['auto_start'] = enabled
            registry_set_autostart(enabled)
            logger.info('开机自启：%s', '开启' if enabled else '关闭')
            return {"success": True, "enabled": enabled}
        except Exception as e:
            logger.error('设置开机自启失败: %s', e)
            return {"success": False, "error": str(e)}

    def get_ip_list(self):
        return {"success": True, "ips": list_ips()}

    def get_port(self):
        return {"success": True, "port": CONFIG.get('port', 5000)}

    def get_hotkey(self):
        return {"success": True, "hotkey": CONFIG.get('hotkey', 'f9')}

    def set_hotkey(self, hotkey):
        hk = str(hotkey or '').strip().lower()
        if not validate_hotkey(hk):
            return {"success": False, "error": "快捷键不在允许列表内"}
        CONFIG['hotkey'] = hk
        update_catdb_config(hotkey=hk)
        if service_is_running():
            setup_hotkey()  # 运行中立即重建监听；未运行时下次启动自动生效
        logger.info('清屏快捷键已设置为: [%s]', hk)
        return {"success": True, "hotkey": hk}

    def toggle_touchpad(self, enabled):
        global touchpad_enabled
        touchpad_enabled = _as_bool(enabled, True)
        update_catdb_config(touchpad_enabled=touchpad_enabled)
        logger.info('触控板模式: %s', '开启' if touchpad_enabled else '关闭')
        return {"success": True, "touchpad_enabled": touchpad_enabled}

    def get_desktop_theme(self):
        """桌面端深浅色主题（存 %APPDATA%/CatDB/config.json，重启/换端口均保留）"""
        return {"success": True, "theme": str(load_catdb_config().get('desktop_theme') or '')}

    def set_desktop_theme(self, theme):
        theme = str(theme or '').strip().lower()
        if theme not in ('light', 'dark'):
            return {"success": False, "error": "theme must be light/dark"}
        update_catdb_config(desktop_theme=theme)
        try:
            _apply_native_titlebar_theme(theme=theme)
        except Exception as e:
            logger.debug('切换桌面主题时同步标题栏失败: %s', e)
        logger.info('桌面主题：%s', '深色' if theme == 'dark' else '浅色')
        return {"success": True, "theme": theme}

    def sync_desktop_titlebar(self, theme, palette):
        """桌面端把当前深浅色/配色同步到 Windows 原生标题栏。"""
        theme = str(theme or '').strip().lower()
        palette = str(palette or '').strip().lower()
        if theme not in ('light', 'dark'):
            return {"success": False, "error": "theme must be light/dark"}
        if palette not in TITLEBAR_PALETTE_COLORS:
            palette = 'blue'
        applied = _apply_native_titlebar_theme(theme, palette)
        logger.info('原生标题栏主题：%s / %s%s', theme, palette,
                    '' if applied else '（未应用：非 Windows / 无桌面窗口或 DWM 调用失败）')
        return {"success": True, "theme": theme, "palette": palette,
                "applied": bool(applied)}

    def copy_to_clipboard(self, text):
        try:
            pyperclip.copy(str(text))
            return {"success": True}
        except Exception as e:
            logger.error('复制失败: %s', e)
            return {"success": False, "error": str(e)}

    def firewall_status(self):
        """查询 Windows 防火墙是否已为 CatDB 放行（决定「一键放行」按钮状态）"""
        if platform.system() != 'Windows':
            return {"success": False, "unsupported": True}
        return {"success": True, "allowed": firewall_rule_exists()}

    def allow_firewall(self):
        """一键放行 Windows 防火墙（需要管理员权限，会弹 UAC 确认）"""
        r = add_firewall_rule()
        return r

    def refresh_qr(self):
        return {"success": True}

    def open_shortcut_settings(self):
        return {"success": True}

    def get_recent_logs(self):
        return get_logs_payload()

    def clear_logs(self):
        clear_log_buffer()
        return {"success": True}

    def minimize_window(self):
        try:
            for w in (webview.windows or []):
                w.minimize()
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def exit_app(self):
        """退出：放行窗口关闭 → 停服务 → 销毁窗口（与托盘退出等价）"""
        global _allow_exit
        try:
            _allow_exit = True
            if service_is_running():
                stop_service_now()
            for w in (webview.windows or []):
                try:
                    w.destroy()
                except Exception:
                    pass
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def hide_window(self):
        """最小化到系统托盘（进程保留，可从托盘恢复）"""
        global _allow_exit
        try:
            _allow_exit = False  # 确保之后点 X 仍是「最小化到托盘」
            w = _gui_window
            if w is not None:
                w.hide()
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

# API 实例（在 GUI 模式使用）
webview_api = WebviewAPI()


# ============== 启动进度条（纯 Win32 ctypes，零第三方依赖） ==============
# 双击 EXE 后立刻弹出品牌色启动窗口，进度条随真实启动阶段推进，
# 主窗口真正显示（shown 事件）后自动到 100% 并关闭 —— 避免双击后长时间无反馈。
_launch_splash = None


class LaunchSplash:
    """原生无边框置顶小窗：标题 + 阶段文字 + 平滑进度条。
    在独立线程跑消息循环，set() 只更新共享状态，由窗口定时器拉取重绘，线程安全。"""
    def __init__(self):
        self._lock = threading.Lock()
        self._hwnd = None
        self._bar = None
        self._label = None
        self._pct_label = None
        self._percent = 0
        self._text = '正在启动…'
        self._ready = threading.Event()

    # ---- 供主线程调用 ----
    def show(self):
        if platform.system() != 'Windows':
            return False
        try:
            threading.Thread(target=self._win_main, daemon=True).start()
            return self._ready.wait(timeout=5.0)
        except Exception:
            return False

    def set(self, percent, text=''):
        with self._lock:
            self._percent = max(0, min(100, int(percent)))
            if text:
                self._text = text

    def close(self):
        with self._lock:
            hwnd = self._hwnd
            self._hwnd = None
        if hwnd:
            try:
                import ctypes
                ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass

    # ---- Win32 窗口线程 ----
    def _win_main(self):
        try:
            import ctypes
            from ctypes import wintypes as wt
            user32 = ctypes.windll.user32
            gdi32 = ctypes.windll.gdi32
            kernel32 = ctypes.windll.kernel32

            WNDPROC = ctypes.WINFUNCTYPE(wt.LPARAM, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

            # ---- 函数原型（显式 argtypes/restype，避免 64 位句柄被截断） ----
            def P(fn, restype, *args):
                fn.restype = restype
                fn.argtypes = list(args)

            P(user32.CreateWindowExW, wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
              ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
              wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID)
            P(user32.DefWindowProcW, wt.LPARAM, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
            P(user32.DestroyWindow, wt.BOOL, wt.HWND)
            P(user32.PostQuitMessage, None, ctypes.c_int)
            P(user32.SetTimer, ctypes.c_size_t, wt.HWND, ctypes.c_size_t, wt.UINT, wt.LPVOID)
            P(user32.PostMessageW, wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
            P(user32.SendMessageW, wt.LPARAM, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
            P(user32.SetWindowTextW, wt.BOOL, wt.HWND, wt.LPCWSTR)
            P(user32.ShowWindow, wt.BOOL, wt.HWND, ctypes.c_int)
            P(user32.UpdateWindow, wt.BOOL, wt.HWND)
            P(user32.SetForegroundWindow, wt.BOOL, wt.HWND)
            P(user32.GetSystemMetrics, ctypes.c_int, ctypes.c_int)
            P(user32.GetDC, wt.HDC, wt.HWND)
            P(user32.ReleaseDC, ctypes.c_int, wt.HWND, wt.HDC)
            P(user32.BeginPaint, wt.HDC, wt.HWND, ctypes.c_void_p)
            P(user32.EndPaint, wt.BOOL, wt.HWND, ctypes.c_void_p)
            P(user32.GetClientRect, wt.BOOL, wt.HWND, ctypes.c_void_p)
            P(user32.InvalidateRect, wt.BOOL, wt.HWND, ctypes.c_void_p, wt.BOOL)
            P(kernel32.GetModuleHandleW, wt.HINSTANCE, wt.LPCWSTR)
            P(gdi32.CreateSolidBrush, wt.HBRUSH, wt.DWORD)
            P(gdi32.SelectObject, wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
            P(gdi32.GetStockObject, wt.HGDIOBJ, ctypes.c_int)
            P(gdi32.CreateFontW, wt.HFONT,
              ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
              wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPCWSTR)
            P(gdi32.SetTextColor, wt.COLORREF, wt.HDC, wt.COLORREF)
            P(gdi32.SetBkColor, wt.COLORREF, wt.HDC, wt.COLORREF)
            P(gdi32.GetDeviceCaps, ctypes.c_int, wt.HDC, ctypes.c_int)
            P(gdi32.RoundRect, wt.BOOL, wt.HDC,
              ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int)
            P(gdi32.SaveDC, ctypes.c_int, wt.HDC)
            P(gdi32.RestoreDC, wt.BOOL, wt.HDC, ctypes.c_int)
            P(gdi32.IntersectClipRect, ctypes.c_int, wt.HDC,
              ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int)

            class _WNDCLASSEXW(ctypes.Structure):
                _fields_ = [
                    ('cbSize', wt.UINT), ('style', wt.UINT),
                    ('lpfnWndProc', WNDPROC), ('cbClsExtra', ctypes.c_int), ('cbWndExtra', ctypes.c_int),
                    ('hInstance', wt.HINSTANCE), ('hIcon', wt.HICON), ('hCursor', ctypes.c_void_p),
                    ('hbrBackground', wt.HBRUSH), ('lpszMenuName', wt.LPCWSTR), ('lpszClassName', wt.LPCWSTR),
                    ('hIconSm', wt.HICON),
                ]

            class _PAINTSTRUCT(ctypes.Structure):
                _fields_ = [
                    ('hdc', wt.HDC), ('fErase', wt.BOOL),
                    ('rcPaint', wt.RECT), ('fRestore', wt.BOOL), ('fIncUpdate', wt.BOOL),
                    ('rgbReserved', ctypes.c_ubyte * 32),
                ]

            # 配色：白色圆角卡片 + 深棕标题 + 暖灰说明 + 品牌橙进度条
            WHITE = 0x00FFFFFF     # 主卡片底
            TRACK = 0x00D9E7F1     # RGB(241,231,218) 进度轨道（暖灰）
            FILL = 0x003D8AFF      # RGB(255,138,61) 品牌橙
            TITLE_C = 0x0020324E   # RGB(78,50,32) 标题深棕
            SUB_C = 0x0066809B     # RGB(155,128,102) 说明暖灰
            CLASS = 'CatDBLaunchSplash'
            BAR_CLASS = 'CatDBProgressSplash'

            brush = gdi32.CreateSolidBrush(WHITE)
            brush_track = gdi32.CreateSolidBrush(TRACK)
            brush_fill = gdi32.CreateSolidBrush(FILL)
            null_pen = gdi32.GetStockObject(8)  # NULL_PEN
            hinst = kernel32.GetModuleHandleW(None)

            # 字体（按 DPI 缩放）
            dc = user32.GetDC(None)
            dpi = gdi32.GetDeviceCaps(dc, 88)  # LOGPIXELSX
            user32.ReleaseDC(None, dc)
            scale = max(1.0, dpi / 96.0)

            def mkfont(px, weight):
                return gdi32.CreateFontW(-int(px * scale), 0, 0, 0, weight, 0, 0, 0,
                                         1, 0, 0, 5, 0, 'Microsoft YaHei UI')
            font_title = mkfont(17, 700)
            font_sub = mkfont(11, 400)

            w, h = int(380 * scale), int(128 * scale)
            x = (user32.GetSystemMetrics(0) - w) // 2
            y = (user32.GetSystemMetrics(1) - h) // 3

            state = self

            @WNDPROC
            def bar_proc(hwnd, msg, wp, lp):
                """自绘圆角进度条：暖灰轨道 + 品牌橙填充（Real 高 DPI 平滑圆角）"""
                if msg == 0x000F:  # WM_PAINT
                    ps = _PAINTSTRUCT()
                    hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
                    try:
                        rc = wt.RECT()
                        user32.GetClientRect(hwnd, ctypes.byref(rc))
                        bw, bh = rc.right - rc.left, rc.bottom - rc.top
                        with state._lock:
                            pct = state._percent
                        gdi32.SelectObject(hdc, null_pen)
                        gdi32.SelectObject(hdc, brush_track)
                        gdi32.RoundRect(hdc, 0, 0, bw, bh, bh, bh)
                        if pct > 0:
                            fill_w = max(bh // 2, int(bw * pct / 100))
                            saved = gdi32.SaveDC(hdc)
                            gdi32.IntersectClipRect(hdc, 0, 0, fill_w, bh)
                            gdi32.SelectObject(hdc, brush_fill)
                            gdi32.RoundRect(hdc, 0, 0, bw, bh, bh, bh)
                            gdi32.RestoreDC(hdc, saved)
                    finally:
                        user32.EndPaint(hwnd, ctypes.byref(ps))
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wp, lp)

            @WNDPROC
            def wnd_proc(hwnd, msg, wp, lp):
                if msg == 0x0010:  # WM_CLOSE
                    user32.DestroyWindow(hwnd)
                    return 0
                if msg == 0x0002:  # WM_DESTROY
                    with state._lock:
                        state._hwnd = None
                    user32.PostQuitMessage(0)
                    return 0
                if msg == 0x0084:  # WM_NCHITTEST：整窗可拖动
                    return 2  # HTCAPTION
                if msg == 0x0113:  # WM_TIMER（每 50ms 拉取最新进度）
                    with state._lock:
                        pct, txt = state._percent, state._text
                    if state._bar:
                        user32.InvalidateRect(state._bar, None, False)
                    if state._label:
                        user32.SetWindowTextW(state._label, txt)
                    if state._pct_label:
                        user32.SetWindowTextW(state._pct_label, f'{pct}%')
                    return 0
                if msg == 0x0138:  # WM_CTLCOLORSTATIC：文字配色
                    hdc = wp
                    child_hwnd = lp
                    if child_hwnd == title:
                        gdi32.SetTextColor(hdc, TITLE_C)
                    else:
                        gdi32.SetTextColor(hdc, SUB_C)
                    gdi32.SetBkColor(hdc, WHITE)
                    return brush
                return user32.DefWindowProcW(hwnd, msg, wp, lp)

            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.style = 0x00020000  # CS_DROPSHADOW（柔和投影）
            wc.lpfnWndProc = wnd_proc
            wc.cbClsExtra = 0
            wc.cbWndExtra = 0
            wc.hInstance = hinst
            wc.hIcon = None
            wc.hCursor = None
            wc.hbrBackground = brush
            wc.lpszMenuName = None
            wc.lpszClassName = CLASS
            wc.hIconSm = None
            if not user32.RegisterClassExW(ctypes.byref(wc)):
                return

            bc = _WNDCLASSEXW()
            bc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            bc.style = 0
            bc.lpfnWndProc = bar_proc
            bc.cbClsExtra = 0
            bc.cbWndExtra = 0
            bc.hInstance = hinst
            bc.hIcon = None
            bc.hCursor = None
            bc.hbrBackground = brush
            bc.lpszMenuName = None
            bc.lpszClassName = BAR_CLASS
            bc.hIconSm = None
            if not user32.RegisterClassExW(ctypes.byref(bc)):
                return

            hwnd = user32.CreateWindowExW(
                0x00000008 | 0x00000080,  # WS_EX_TOPMOST | WS_EX_TOOLWINDOW
                CLASS, '豆包喵喵 正在启动…',
                0x80000000,  # WS_POPUP（无边框，投影由 CS_DROPSHADOW + DWM 圆角提供）
                x, y, w, h, None, None, hinst, None)
            if not hwnd:
                return

            # Win11 圆角
            try:
                dwm = ctypes.WinDLL('dwmapi')
                corner = ctypes.c_int(2)  # DWMWCP_ROUND
                dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
            except Exception:
                pass

            with state._lock:
                state._hwnd = hwnd

            # 标题 / 阶段说明 / 百分比 / 自绘进度条（简洁分区布局）
            def child(cls, text, rect, font, style=0):
                # rect = (left, top, right, bottom)；转为 CreateWindowExW 的 (x, y, cx, cy)
                l, t, r, b = rect
                hc = user32.CreateWindowExW(
                    0, cls, text,
                    0x40000000 | 0x10000000 | style,  # WS_CHILD | WS_VISIBLE | style
                    l, t, r - l, b - t, hwnd, None, hinst, None)
                if hc and font:
                    user32.SendMessageW(hc, 0x0030, font, 1)  # WM_SETFONT
                return hc

            title = child('STATIC', '豆包喵喵',
                          (int(26 * scale), int(18 * scale), w - int(26 * scale), int(52 * scale)),
                          font_title)
            label = child('STATIC', '正在启动…',
                          (int(26 * scale), int(54 * scale), w - int(110 * scale), int(76 * scale)),
                          font_sub)
            pct_label = child('STATIC', '0%',
                              (w - int(110 * scale), int(54 * scale), w - int(26 * scale), int(76 * scale)),
                              font_sub, style=0x0002)  # SS_RIGHT
            bar = child(BAR_CLASS, None,
                        (int(26 * scale), int(92 * scale), w - int(26 * scale), int(92 * scale) + int(8 * scale)),
                        None)

            with state._lock:
                state._label = label
                state._pct_label = pct_label
                state._bar = bar

            user32.ShowWindow(hwnd, 5)  # SW_SHOW
            user32.UpdateWindow(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetTimer(hwnd, 1, 50, None)
            state._ready.set()

            # 看门狗：最长 25s 强制关闭（防止主窗口 shown 事件缺失导致残留）
            threading.Timer(25.0, state.close).start()

            msg = wt.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as e:
            try:
                logger.warning('启动进度条创建失败（不影响使用）: %s', e)
            except Exception:
                pass
        finally:
            self._ready.set()


def splash_show():
    """弹出启动进度条（幂等；非 Windows/失败时静默返回 False）"""
    global _launch_splash
    if _launch_splash is None:
        _launch_splash = LaunchSplash()
    return _launch_splash.show()


def splash_set(percent, text=''):
    if _launch_splash is not None:
        _launch_splash.set(percent, text)


def splash_close():
    global _launch_splash
    if _launch_splash is not None:
        _launch_splash.close()
        _launch_splash = None


def _on_main_window_shown():
    """主窗口真正显示：进度条到 100% 并关闭；同步原生标题栏主题"""
    splash_set(100, '启动完成')
    splash_close()
    try:
        _apply_native_titlebar_theme()
    except Exception as e:
        logger.debug('主窗口显示时同步标题栏主题失败: %s', e)


# ============== 单实例检测（防多开） ==============
def _acquire_single_instance():
    """Windows 命名互斥体防止多开：已有一个客户端运行时，
    第二个实例弹窗提示「你已经开了一个客户端了」并退出。"""
    global _SINGLE_INSTANCE_MUTEX
    if platform.system() != 'Windows':
        return True
    try:
        import ctypes
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        _SINGLE_INSTANCE_MUTEX = k32.CreateMutexW(None, False,
                                                  'CatDB_Desktop_SingleInstance')
        if not _SINGLE_INSTANCE_MUTEX:
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            # 已有实例在运行：优先通知它唤起原生桌面窗口（例如开机自启的隐藏窗口），
            # 成功则静默退出，不再弹「已经开了一个客户端」让人误以为打不开。
            if _notify_existing_show_window():
                logger.info('检测到已运行实例，已唤起其桌面窗口（本实例退出）')
                return False
            try:
                ctypes.windll.user32.MessageBoxW(
                    0,
                    '你已经开了一个客户端了。\n\n豆包喵喵已在运行，请勿重复启动。',
                    '豆包喵喵', 0x40)  # MB_ICONINFORMATION
            except Exception:
                pass
            return False
        return True
    except Exception:
        return True  # 拿不到锁（非 Windows）时放行，避免锁机制导致无法启动


# ============== GUI / 托盘双模式启动入口 ==============
def run_gui_mode(minimized=False):
    """桌面 GUI 模式：先启动后端服务，再打开本地加载的 desktop.html 窗口。
    页面由本地文件提供（不依赖 127.0.0.1 的 HTTP），彻底规避端口猜测/竞态导致的 404。
    minimized=True（开机自启）：仍创建原生 pywebview 窗口但隐藏且不置前，
    托盘「打开面板」或再次双击桌面 EXE 时直接唤起该窗口，不再退化为浏览器页面。"""
    global main_loop, _gui_window_creation_done
    if webview is None:
        _gui_window_creation_done = True
        logger.error('缺少 pywebview，无法启动桌面界面。请执行: pip install pywebview')
        if minimized:
            return _run_tray_only_mode()
        return
    _gui_window_creation_done = False

    # 启动进度条：正常 GUI 启动立即给视觉反馈；--minimized 静默启动不弹任何窗口
    if not minimized:
        splash_show()
        splash_set(5, '正在初始化…')
    ok, port = start_service_now()
    if ok:
        if not minimized:
            splash_set(28, '本地服务已就绪')
        # 防火墙未放行时，手机将无法从局域网访问 —— 首次启动自动引导一键放行
        if platform.system() == 'Windows' and not firewall_rule_exists():
            if not minimized:
                splash_set(36, '正在检查网络防火墙…')
            logger.info('🛡️ 检测到 Windows 防火墙尚未放行 CatDB，手机将无法通过局域网连接；点击托盘菜单或设置里的「防火墙放行」可一键解决')
    else:
        if not minimized:
            splash_set(28, '本地服务未启动（可稍后手动启动）')
        logger.warning('后端服务未能自动启动，界面将以“未运行”状态打开（可手动点击启动）')

    # pywebview 加载本地文件：file:// URL，路径含空格/中文也安全
    try:
        import pathlib
        desktop = pathlib.Path(_resource_path(os.path.join('www', 'desktop.html')))
        url = desktop.as_uri()
    except Exception:
        url = f'http://127.0.0.1:{CONFIG.get("port", 5000)}/desktop.html'

    if not minimized:
        splash_set(45, '正在创建界面窗口…')
    global _gui_window
    try:
        # 默认窗口给足呼吸空间（三块内容不再靠压缩间距硬塞）；按屏幕尺寸自适应上限
        try:
            if platform.system() == 'Windows':
                _sw = ctypes.windll.user32.GetSystemMetrics(0)
                _sh = ctypes.windll.user32.GetSystemMetrics(1)
                _win_w = min(1040, max(900, _sw - 120))
                _win_h = min(780, max(640, _sh - 120))
            else:
                _win_w, _win_h = 1040, 780
        except Exception:
            _win_w, _win_h = 1040, 780
        _initial_theme = _initial_desktop_theme()
        _normalize_titlebar_state(theme=_initial_theme, palette='blue')
        _window_bg = TITLEBAR_PALETTE_COLORS['blue'][_initial_theme][0]
        _gui_window = webview.create_window(
            "豆包喵喵",
            url,
            width=_win_w,
            height=_win_h,
            min_size=(900, 620),
            resizable=True,
            js_api=webview_api,
            background_color=_window_bg,
            hidden=bool(minimized),
            focus=not bool(minimized),
        )
    except Exception as e:
        # 原生窗口创建失败时降级：浏览器打开桌面页 + 托盘常驻，保证功能可用
        _gui_window_creation_done = True
        if minimized:
            logger.error('创建隐藏桌面窗口失败，降级为纯托盘模式（打开面板时将使用浏览器）: %s', e)
            splash_close()
            return _run_tray_only_mode()
        logger.error('创建桌面窗口失败，已降级为浏览器模式: %s', e)
        try:
            webbrowser.open(f'http://127.0.0.1:{CONFIG.get("port", 5000)}/desktop.html')
        except Exception:
            pass
        splash_close()
        run_tray_mode()
        return
    _gui_window_creation_done = True

    if not minimized:
        splash_set(62, '界面窗口已创建')
    # 主窗口真正显示时：进度条到 100% 并关闭启动画面
    try:
        _gui_window.events.shown += _on_main_window_shown
    except Exception as e:
        if not minimized:
            logger.warning('绑定主窗口 shown 事件失败（启动画面将由看门狗兜底关闭）: %s', e)

    # 系统托盘 + 「关闭窗口 → 最小化到托盘」
    # （托盘创建失败则保持原「关闭即退出」行为，避免窗口隐藏后无法恢复）
    if create_tray_icon() and _gui_window is not None:
        try:
            _gui_window.events.closing += _on_gui_window_closing
            logger.info('已启用：点关闭按钮将最小化到系统托盘')
        except Exception as e:
            if not minimized:
                logger.warning('绑定窗口关闭拦截失败，保持原退出行为: %s', e)

    if not minimized:
        splash_set(88, '正在加载界面…')
    else:
        logger.info('开机静默启动：原生窗口已预创建（隐藏），点托盘「打开面板」或再次双击桌面图标即可唤起')
    logger.info('启动耗时：从进程启动到窗口就绪 %.0f ms',
                (time.time() - _APP_START_TS) * 1000)
    try:
        webview.start(debug=False)
    finally:
        if not minimized:
            splash_close()
        # 窗口关闭后停止后端，避免残留进程占端口
        if service_is_running():
            stop_service_now()
        logger.info('👋 喵喵休息了')

def main():
    init_file_logging()
    get_auth_token()  # 首次启动生成连接码并持久化，后续重启保持不变
    logger.info('启动阶段：模块导入耗时 %.0f ms', (time.time() - _APP_START_TS) * 1000)
    if not _acquire_single_instance():
        sys.exit(0)  # 已有一个客户端，弹窗提示后退出
    parse_args()
    load_persisted_prefs()
    minimized = CONFIG.get('minimized', False)
    if minimized:
        run_tray_mode()
    else:
        run_gui_mode()

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        logger.info('👋 喵喵休息了')
        try:
            stop_service_now()
        except Exception:
            pass
        sys.exit(0)
    except Exception as e:
        logger.error('启动失败: %s', e)
        sys.exit(1)
