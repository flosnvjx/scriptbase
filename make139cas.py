#!/usr/bin/env python3
"""
make139cas CLI – 生成移动云盘(139) / 天翼云盘(189) CAS 文件

用法:
  make139cas [全局选项] [局部选项] <源1> [局部选项] <源2> ...

源可以是:
  - 本地文件路径
  - "-" (stdin)
  - http:// 或 https:// URL
  - ftp:// URL

选项:
  -o PATH, --output PATH      指定输出路径或目录 (局部)
                              若 PATH 是现有目录，则输出 <name>.cas 到该目录；
                              否则作为完整文件路径。
  -O PATH, --output-all PATH  全局版 -o
  -f, --force                 覆盖已有文件时不提示 (局部)
  -F                          全局版 -f
  -n, --no-overwrite          目标存在时报错退出 (局部)
  -N                          全局版 -n
  -r N, --retry N             最大重试次数 (局部, 默认 0)
  --retry-all N               全局版 -r
  -d SEC, --retry-delay SEC   重试延迟秒数 (局部, 数字或 min,max, 默认 5)
  --retry-delay-all SEC       全局版 -d
  --retry-fatal               对 TCP RST/DNS 失败等也重试 (局部)
  --retry-fatal-all           全局版 --retry-fatal
  --allow-refetch-nonseekable 允许重新获取不支持断点的流 (局部)
  --allow-refetch-nonseekable-all 全局版
  --name STR                  显式设置 CAS 内 name 字段 (局部, 不能含 /)
  -T LIST, --target-all LIST  全局: 生成哪种 CAS, 逗号分隔 139/189
                              默认 139,189 (即双填版, 两家都能认)
                              139 -> 填 sha256 (移动秒传)
                              189 -> 填 md5/sliceMd5 (天翼秒传)
                              注意: 只有全局 -T, 不提供局部 -t/--target
"""

import base64
import ctypes
import ctypes.util
import ftplib
import hashlib
import json
import math
import os
import random
import re
import sys
import time
import urllib.parse
from collections import OrderedDict

MIB = 1024 * 1024

# ----------------------------------------------------------------------
# libcurl 常量和函数声明 (通过 ctypes)
# ----------------------------------------------------------------------
try:
    _libcurl_path = ctypes.util.find_library("curl")
    if not _libcurl_path:
        raise OSError("libcurl not found")
    _libcurl = ctypes.cdll.LoadLibrary(_libcurl_path)
except Exception as e:
    print(f"[FATAL] Cannot load libcurl: {e}", file=sys.stderr)
    sys.exit(2)

# 常用 curl 选项值
CURLOPT_URL = 10002
CURLOPT_WRITEFUNCTION = 20011
CURLOPT_WRITEDATA = 10001
CURLOPT_HEADERFUNCTION = 20079
CURLOPT_HEADERDATA = 10029
CURLOPT_FOLLOWLOCATION = 52
CURLOPT_FAILONERROR = 45
CURLOPT_TIMEOUT = 13
CURLOPT_CONNECTTIMEOUT = 78
CURLOPT_HTTP_VERSION = 84
CURLOPT_RESUME_FROM_LARGE = 296
CURLOPT_USERAGENT = 10018
CURLOPT_NOBODY = 44
CURLOPT_ACCEPT_ENCODING = 10102

CURL_HTTP_VERSION_NONE = 0
CURL_HTTP_VERSION_1_1 = 2
CURL_HTTP_VERSION_2_0 = 3

# 错误码
CURLE_OK = 0
CURLE_UNSUPPORTED_PROTOCOL = 1
CURLE_COULDNT_RESOLVE_HOST = 6
CURLE_COULDNT_RESOLVE_PROXY = 5
CURLE_COULDNT_CONNECT = 7
CURLE_REMOTE_ACCESS_DENIED = 9
CURLE_PARTIAL_FILE = 18
CURLE_OPERATION_TIMEDOUT = 28
CURLE_SSL_CONNECT_ERROR = 35
CURLE_GOT_NOTHING = 52
CURLE_SEND_ERROR = 55
CURLE_RECV_ERROR = 56
CURLE_SSL_CERTPROBLEM = 58
CURLE_SSL_CIPHER = 59
CURLE_SSL_ENGINE_NOTFOUND = 61
CURLE_SSL_ENGINE_SETFAILED = 62
CURLE_SSL_CACERT = 77
CURLE_SSL_INVALIDCERTSTATUS = 93

# 可重试的非致命错误（默认）
RETRYABLE_NONFATAL = {
    CURLE_RECV_ERROR,
    CURLE_SEND_ERROR,
    CURLE_OPERATION_TIMEDOUT,
    CURLE_GOT_NOTHING,
    CURLE_PARTIAL_FILE,
}
# 可重试的致命错误（需要 --retry-fatal）
RETRYABLE_FATAL = {
    CURLE_COULDNT_CONNECT,
    CURLE_COULDNT_RESOLVE_HOST,
    CURLE_COULDNT_RESOLVE_PROXY,
    CURLE_SSL_CONNECT_ERROR,
    CURLE_SSL_CERTPROBLEM,
    CURLE_SSL_CIPHER,
    CURLE_SSL_ENGINE_NOTFOUND,
    CURLE_SSL_ENGINE_SETFAILED,
    CURLE_SSL_CACERT,
    CURLE_SSL_INVALIDCERTSTATUS,
}

# 声明 curl 函数原型
_libcurl.curl_global_init.restype = ctypes.c_int
_libcurl.curl_global_init.argtypes = [ctypes.c_long]
_libcurl.curl_easy_init.restype = ctypes.c_void_p
_libcurl.curl_easy_setopt.restype = ctypes.c_int
_libcurl.curl_easy_setopt.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
_libcurl.curl_easy_perform.restype = ctypes.c_int
_libcurl.curl_easy_perform.argtypes = [ctypes.c_void_p]
_libcurl.curl_easy_getinfo.restype = ctypes.c_int
_libcurl.curl_easy_getinfo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
_libcurl.curl_easy_cleanup.argtypes = [ctypes.c_void_p]
_libcurl.curl_slist_append.restype = ctypes.c_void_p
_libcurl.curl_slist_append.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
_libcurl.curl_slist_free_all.argtypes = [ctypes.c_void_p]
_libcurl.curl_global_cleanup.argtypes = []

# 辅助：将 Python 函数转为 C 回调
CURL_WRITEFUNC = ctypes.CFUNCTYPE(ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t,
                                   ctypes.c_size_t, ctypes.c_void_p)
CURL_HEADERFUNC = ctypes.CFUNCTYPE(ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t,
                                    ctypes.c_size_t, ctypes.c_void_p)

# ----------------------------------------------------------------------
# 工具函数
# ----------------------------------------------------------------------
def encode_cas139(name, size, sha256_hex, create_time=None,
                  md5_hex="", slice_md5_hex=""):
    """生成 Base64 紧凑 JSON CAS 字符串。

    sha256_hex   : 移动(139)秒传哈希, 小写; 不需要时传 ""
    md5_hex      : 天翼(189)整文件 MD5, 大写; 不需要时传 ""
    slice_md5_hex: 天翼(189)分片 MD5, 大写; 不需要时传 ""
    """
    payload = OrderedDict([
        ("name", name),
        ("size", size),
        ("md5", md5_hex or ""),
        ("sliceMd5", slice_md5_hex or ""),
        ("sha256", sha256_hex or ""),
        ("recover_pass", ""),
        ("create_time", create_time or str(int(time.time()))),
    ])
    js = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return base64.b64encode(js.encode()).decode()


def cas_slice_size(size):
    """天翼 CAS 分片大小: 由文件大小唯一决定(与 189pc 驱动 partSize 一致)。"""
    default = 10 * MIB
    if size > default * 2 * 999:
        return max(math.ceil((size / 1999) / default), 5) * default
    if size > default * 999:
        return default * 2
    return default


def slice_md5_from_pieces(pieces_upper, file_md5_upper):
    """由逐片 MD5(大写)合成 sliceMd5。"""
    if not pieces_upper:
        return file_md5_upper
    if len(pieces_upper) == 1:
        return pieces_upper[0]
    joined = "\n".join(pieces_upper)
    return hashlib.md5(joined.encode("utf-8")).hexdigest().upper()


def parse_targets(value):
    """解析 -T/--target-all: 逗号分隔的 139/189, 默认 139,189。
    返回 (need_139, need_189)。"""
    if not value:
        return True, True
    parts = [p.strip() for p in str(value).split(',') if p.strip()]
    if not parts:
        return True, True
    need_139 = False
    need_189 = False
    for p in parts:
        if p == '139':
            need_139 = True
        elif p == '189':
            need_189 = True
        else:
            raise ValueError(f"Unknown target: {p} (only 139/189 allowed)")
    if not need_139 and not need_189:
        raise ValueError("No valid target; use 139, 189 or 139,189")
    return need_139, need_189


def sanitize_filename(name):
    """替换非法文件名字符为下划线"""
    return re.sub(r'[\\/:*?"<>|]', '_', name)

def percent_decode(s):
    """百分号解码，忽略无效序列"""
    try:
        return urllib.parse.unquote(s, encoding='utf-8')
    except Exception:
        return s

def parse_delay(value):
    """解析延迟参数：数字 或 'min,max'"""
    if ',' in value:
        parts = value.split(',')
        if len(parts) != 2:
            raise ValueError("Invalid delay range format")
        lo, hi = float(parts[0]), float(parts[1])
        if lo <= 0 or hi < lo:
            raise ValueError("Delay range must be positive and lo<=hi")
        return lambda: random.uniform(lo, hi)
    else:
        sec = float(value)
        if sec <= 0:
            raise ValueError("Delay must be positive")
        return lambda: sec

# ----------------------------------------------------------------------
# 参数解析
# ----------------------------------------------------------------------
def parse_args(argv):
    """
    返回 (global_opts, tasks)
      global_opts: dict
      tasks: list of (local_opts, source_str)
    """
    global_opts = {
        'force': False,
        'no_overwrite': False,
        'retry': 0,
        'retry_delay': lambda: 5.0,
        'retry_fatal': False,
        'allow_refetch_nonseekable': False,
        'output': None,  # 全局 -O 设置
        'target': '139,189',  # 全局 -T 设置
    }
    tasks = []
    current_local = {}

    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        # 全局选项 (大写单字母或 --xxx-all)
        if arg == '-F':
            global_opts['force'] = True
            i += 1
            continue
        if arg == '-N':
            global_opts['no_overwrite'] = True
            i += 1
            continue
        if arg == '-O':
            # 全局版 -o
            i += 1
            if i >= n:
                sys.exit("Option -O requires a value")
            global_opts['output'] = argv[i]
            i += 1
            continue
        if arg == '-T':
            i += 1
            if i >= n:
                sys.exit("Option -T requires a value")
            global_opts['target'] = argv[i]
            i += 1
            continue
        if arg.startswith('--target-all'):
            val = _extract_value(argv, i)
            global_opts['target'] = val
            i += 2 if _has_equal(arg) else 1
            continue
        if arg.startswith('--retry-all'):
            val = _extract_value(argv, i)
            global_opts['retry'] = int(val)
            i += 2 if _has_equal(arg) else 1
            continue
        if arg.startswith('--retry-delay-all'):
            val = _extract_value(argv, i)
            global_opts['retry_delay'] = parse_delay(val)
            i += 2 if _has_equal(arg) else 1
            continue
        if arg == '--retry-fatal-all':
            global_opts['retry_fatal'] = True
            i += 1
            continue
        if arg == '--allow-refetch-nonseekable-all':
            global_opts['allow_refetch_nonseekable'] = True
            i += 1
            continue

        # 局部选项 (小写单字母或长选项)
        if arg.startswith('--'):
            optname, optval = _split_longopt(arg)
            if optname in ('output', 'retry', 'retry-delay', 'name', 'size'):
                if optval is None:
                    i += 1
                    if i >= n:
                        sys.exit(f"Option --{optname} requires a value")
                    optval = argv[i]
                current_local[optname.replace('-', '_')] = optval
            elif optname == 'force':
                current_local['force'] = True
            elif optname == 'no-overwrite':
                current_local['no_overwrite'] = True
            elif optname == 'retry-fatal':
                current_local['retry_fatal'] = True
            elif optname == 'allow-refetch-nonseekable':
                current_local['allow_refetch_nonseekable'] = True
            else:
                sys.exit(f"Unknown option: --{optname}")
            i += 1
            continue
        if arg.startswith('-') and len(arg) == 2 and arg[1].islower():
            optchar = arg[1]
            if optchar in ('o', 'r', 'd', 's'):
                i += 1
                if i >= n:
                    sys.exit(f"Option -{optchar} requires a value")
                val = argv[i]
                mapping = {'o': 'output', 'r': 'retry', 'd': 'retry_delay', 's': 'size'}
                current_local[mapping[optchar]] = val
            elif optchar == 'f':
                current_local['force'] = True
            elif optchar == 'n':
                current_local['no_overwrite'] = True
            else:
                sys.exit(f"Unknown option: -{optchar}")
            i += 1
            continue

        # 否则认为是位置参数
        tasks.append((dict(current_local), arg))
        current_local = {}
        i += 1

    if current_local:
        sys.exit("Syntax error: trailing options without position argument")

    return global_opts, tasks

def _has_equal(arg):
    return '=' in arg

def _extract_value(argv, idx):
    arg = argv[idx]
    if '=' in arg:
        return arg.split('=', 1)[1]
    else:
        if idx + 1 >= len(argv):
            sys.exit(f"Option {arg} requires a value")
        return argv[idx + 1]

def _split_longopt(arg):
    if '=' in arg:
        name, val = arg.lstrip('-').split('=', 1)
        return name.replace('-', '_'), val
    else:
        return arg.lstrip('-').replace('-', '_'), None

# ----------------------------------------------------------------------
# 哈希累加器: 一遍流式同时算 SHA256(139) 与 MD5/逐片MD5(189)
# ----------------------------------------------------------------------
class HashAccumulator:
    """按目标按需维护 sha256 / 整文件 md5 / 天翼逐片 md5。

    189 的 sliceMd5 依赖固定分片边界, 因此喂数据要按"不超过单片"的块喂入,
    本类内部负责把任意长度的 chunk 切成天翼分片边界。
    """
    def __init__(self, need_139, need_189, known_size=None):
        self.need_139 = need_139
        self.need_189 = need_189
        self.total_bytes = 0
        self.sha256 = hashlib.sha256() if need_139 else None
        self.whole_md5 = hashlib.md5() if need_189 else None
        self.pieces = [] if need_189 else None
        # known_size: 若调用方已经知道最终大小(本地 stat / Content-Length /
        # FTP SIZE / --size), 则分片大小从一开始就固定, 边界与天翼一致。
        # 为 None 时退化为旧的“随增长动态调整”行为(仅用于无法预知长度的源,
        # 且此时不应需要 189)。
        self._known_size = known_size
        if need_189:
            self._slice_size = cas_slice_size(known_size if known_size is not None else 0)
            self._cur_piece = hashlib.md5()
            self._cur_piece_len = 0
        else:
            self._slice_size = 0
            self._cur_piece = None
            self._cur_piece_len = 0

    def _maybe_resize_slice(self):
        # 若最终大小已知, 分片大小固定不变, 无需调整。
        if self._known_size is not None:
            return
        # 否则(长度未知)随 size 增长阈值可能变化 —— 旧行为。
        new_ss = cas_slice_size(self.total_bytes)
        if new_ss != self._slice_size:
            # 边界规则改变: 把当前已积累的片封口(按旧尺寸已写入的部分)
            if self._cur_piece_len > 0:
                self.pieces.append(self._cur_piece.hexdigest().upper())
                self._cur_piece = hashlib.md5()
                self._cur_piece_len = 0
            self._slice_size = new_ss

    def update(self, data):
        if self.need_139:
            self.sha256.update(data)
        if self.need_189:
            view = memoryview(data)
            off = 0
            n = len(data)
            while off < n:
                self._maybe_resize_slice()
                space = self._slice_size - self._cur_piece_len
                take = min(space, n - off)
                chunk = view[off:off + take]
                self.whole_md5.update(chunk)
                self._cur_piece.update(chunk)
                self._cur_piece_len += take
                off += take
                if self._cur_piece_len >= self._slice_size:
                    self.pieces.append(self._cur_piece.hexdigest().upper())
                    self._cur_piece = hashlib.md5()
                    self._cur_piece_len = 0
        self.total_bytes += len(data)

    def finalize(self):
        md5_hex = ""
        slice_md5_hex = ""
        if self.need_189:
            if self._cur_piece_len > 0:
                self.pieces.append(self._cur_piece.hexdigest().upper())
                self._cur_piece = None
                self._cur_piece_len = 0
            file_md5 = self.whole_md5.hexdigest().upper()
            md5_hex = file_md5
            slice_md5_hex = slice_md5_from_pieces(self.pieces, file_md5)
        sha_hex = self.sha256.hexdigest() if self.need_139 else ""
        return {
            "size": self.total_bytes,
            "sha256": sha_hex,
            "md5": md5_hex,
            "sliceMd5": slice_md5_hex,
            "pieces": self.pieces or [],
            "slice_size": self._slice_size if self.need_189 else 0,
        }

# ----------------------------------------------------------------------
# 数据源基类和实现
# ----------------------------------------------------------------------
class DataSource:
    """数据源抽象基类"""
    def __init__(self, source_str, opts):
        self.source_str = source_str
        self.opts = opts
        self.name = None          # CAS 内 name 字段
        self.default_output = None # 默认输出路径（不含 .cas 扩展名？我们会在外面加 .cas）
        self.total_bytes = 0
        # 目标解析(全局 -T): 决定算哪些哈希
        try:
            self.need_139, self.need_189 = parse_targets(opts.get('target'))
        except ValueError as e:
            sys.exit(f"[ERROR] -T/--target-all: {e}")
        # --size (局部): 声明流总长度。用于长度未知源在需要 189 时固定分片边界。
        self.declared_size = self._parse_declared_size(opts.get('size'))
        # 源自身可预知的长度(本地 stat / Content-Length / FTP SIZE), 子类可覆盖。
        self._intrinsic_size = None
        self.acc = HashAccumulator(self.need_139, self.need_189)
        self._result = None

    # ---- 大小处理 ----
    def _parse_declared_size(self, val):
        if val is None or val == '':
            return None
        try:
            n = int(val)
        except (TypeError, ValueError):
            sys.exit(f"[ERROR] --size must be a positive integer, got: {val}")
        if n <= 0:
            sys.exit(f"[ERROR] --size must be a positive integer, got: {val}")
        return n

    def resolved_size(self):
        """返回该源可预知的最终长度: 优先 --size, 否则源自身长度; 都可能为 None。"""
        if self.declared_size is not None:
            return self.declared_size
        return self._intrinsic_size

    def check_size_usable(self):
        """在开始传输前校验: 需要 189(分片) 时必须能预知长度, 否则报错退出。

        规则:
          - 需要 189 且最终长度无法预知(无 Content-Length / 非本地 / 无 --size)
            -> 报错, 提示用 --size 或 -T 139。
          - --size 与源自身长度(stat/Content-Length/SIZE)同时存在但不一致 -> 报错。
        """
        intrinsic = self._intrinsic_size
        declared = self.declared_size
        if declared is not None and intrinsic is not None and declared != intrinsic:
            sys.exit(
                f"[ERROR] --size={declared} 与实际长度不一致(源报告 {intrinsic})。"
                f"请修正 --size 或去掉 --size。"
            )
        if self.need_189 and self.resolved_size() is None:
            sys.exit(
                f"[ERROR] 源 {self.source_str!r} 长度未知, 无法计算 189 的 sliceMd5。"
                f"请用 --size <字节数> 声明总长度, 或改用 -T 139 只算移动版。"
            )

    def validate_transferred_size(self):
        """传输完成后校验实际字节数与声明/预知长度一致。"""
        expected = self.resolved_size()
        if expected is not None and self.total_bytes != expected:
            raise ValueError(
                f"长度不符: 预期 {expected} 字节, 实际传输 {self.total_bytes} 字节"
            )

    def derive_name_and_output(self):
        """子类实现：设置 self.name 和 self.default_output"""
        raise NotImplementedError

    def download_and_hash(self):
        """执行下载/读取并计算哈希，完成后设置 total_bytes 与结果字典"""
        raise NotImplementedError

    def get_result(self):
        """返回 (name, size, sha256_hex, md5_hex, slice_md5_hex)"""
        r = self._result or {}
        return (self.name, self.total_bytes,
                r.get("sha256", ""), r.get("md5", ""), r.get("sliceMd5", ""))

    def _finish(self):
        self._result = self.acc.finalize()
        self.total_bytes = self._result["size"]

class LocalFileSource(DataSource):
    def __init__(self, path, opts):
        super().__init__(path, opts)
        self.path = path
        self.derive_name_and_output()
        try:
            self._intrinsic_size = os.path.getsize(path)
        except OSError:
            self._intrinsic_size = None
        # 本地文件大小已知: 用固定分片边界重建累加器, 并校验 --size
        self.check_size_usable()
        if self.resolved_size() is not None:
            self.acc = HashAccumulator(self.need_139, self.need_189,
                                       known_size=self.resolved_size())

    def derive_name_and_output(self):
        if 'name' in self.opts:
            self.name = self.opts['name']
        else:
            self.name = os.path.basename(self.path)
        self.default_output = os.path.join(os.getcwd(), sanitize_filename(self.name) + '.cas')

    def download_and_hash(self):
        with open(self.path, 'rb') as f:
            while True:
                chunk = f.read(8 * 1024 * 1024)
                if not chunk:
                    break
                self.acc.update(chunk)
        self._finish()
        self.validate_transferred_size()

class StdinSource(DataSource):
    def __init__(self, opts):
        super().__init__('-', opts)
        self.derive_name_and_output()
        # stdin 长度天然未知: 只能靠 --size。需要 189 时校验(无 --size 会报错退出)。
        self.check_size_usable()
        if self.resolved_size() is not None:
            self.acc = HashAccumulator(self.need_139, self.need_189,
                                       known_size=self.resolved_size())

    def derive_name_and_output(self):
        if 'name' in self.opts:
            self.name = self.opts['name']
        else:
            self.name = 'stdin'
            print("[WARN] stdin source: consider using --name to set meaningful filename",
                  file=sys.stderr)
        self.default_output = os.path.join(os.getcwd(), sanitize_filename(self.name) + '.cas')

    def download_and_hash(self):
        while True:
            chunk = sys.stdin.buffer.read(8 * 1024 * 1024)
            if not chunk:
                break
            self.acc.update(chunk)
        self._finish()
        self.validate_transferred_size()

class HTTPSource(DataSource):
    """HTTP/HTTPS 源，使用 libcurl"""
    def __init__(self, url, opts):
        super().__init__(url, opts)
        self.url = url
        self._headers = {}
        self._supports_range = False
        self._resume_pos = 0
        self.derive_name_and_output()
        # 从 Content-Length 得到源自身长度(可能不存在 -> None)
        cl = self._headers.get('content-length')
        if cl is not None:
            try:
                self._intrinsic_size = int(cl)
            except (TypeError, ValueError):
                self._intrinsic_size = None
        # 校验: --size 与 Content-Length 一致性; 需要 189 但长度未知则报错
        self.check_size_usable()
        if self.resolved_size() is not None:
            self.acc = HashAccumulator(self.need_139, self.need_189,
                                       known_size=self.resolved_size())

    def derive_name_and_output(self):
        if 'name' in self.opts:
            self.name = self.opts['name']
            self.default_output = os.path.join(os.getcwd(), sanitize_filename(self.name) + '.cas')
            return

        self._fetch_headers()
        cd = self._headers.get('content-disposition', '')
        filename = None
        if cd:
            m = re.search(r"filename\*\s*=\s*UTF-8''([^;\s]+)", cd, re.I)
            if m:
                filename = percent_decode(m.group(1))
            else:
                m = re.search(r'filename\s*=\s*"?([^";\n]+)"?', cd, re.I)
                if m:
                    filename = m.group(1).strip()
        if filename:
            self.name = os.path.basename(filename)
        else:
            parsed = urllib.parse.urlparse(self.url)
            path = percent_decode(parsed.path)
            base = os.path.basename(path)
            if base:
                self.name = base
            else:
                self.name = 'index'
                print(f"[WARN] Cannot determine filename from URL '{self.url}', using 'index'. "
                      f"Use --name to override.", file=sys.stderr)
        self.default_output = os.path.join(os.getcwd(), sanitize_filename(self.name) + '.cas')

    def _fetch_headers(self):
        easy = _libcurl.curl_easy_init()
        if not easy:
            raise RuntimeError("Failed to init curl easy handle")
        try:
            _libcurl.curl_easy_setopt(easy, CURLOPT_URL, self.url.encode())
            _libcurl.curl_easy_setopt(easy, CURLOPT_NOBODY, 1)
            header_lines = []
            @CURL_HEADERFUNC
            def header_cb(buffer, size, nmemb, userdata):
                total = size * nmemb
                line = buffer[:total].decode('utf-8', errors='replace')
                header_lines.append(line)
                return total
            _libcurl.curl_easy_setopt(easy, CURLOPT_HEADERFUNCTION, header_cb)
            _libcurl.curl_easy_setopt(easy, CURLOPT_HEADERDATA, None)
            _libcurl.curl_easy_setopt(easy, CURLOPT_TIMEOUT, 30)
            _libcurl.curl_easy_setopt(easy, CURLOPT_CONNECTTIMEOUT, 15)
            res = _libcurl.curl_easy_perform(easy)
            if res != CURLE_OK:
                raise RuntimeError(f"Cannot fetch headers from {self.url}: libcurl error {res}")
            for line in header_lines:
                if ':' in line:
                    key, val = line.split(':', 1)
                    self._headers[key.strip().lower()] = val.strip()
            ar = self._headers.get('accept-ranges', '').lower()
            if ar == 'bytes':
                self._supports_range = True
        finally:
            _libcurl.curl_easy_cleanup(easy)

    def download_and_hash(self):
        retry_count = self.opts.get('retry', 0)
        retry_delay_func = self.opts.get('retry_delay', lambda: 5.0)
        retry_fatal = self.opts.get('retry_fatal', False)
        allow_refetch = self.opts.get('allow_refetch_nonseekable', False)

        attempt = 0
        resume_pos = 0
        while True:
            attempt += 1
            try:
                self._do_download(resume_pos)
                self._finish()
                self.validate_transferred_size()
                return
            except Exception as e:
                if attempt > retry_count:
                    raise
                err_code = getattr(e, 'curl_errno', None)
                if err_code is None:
                    raise
                can_retry = err_code in RETRYABLE_NONFATAL
                if not can_retry and retry_fatal and err_code in RETRYABLE_FATAL:
                    can_retry = True
                if not can_retry:
                    raise
                if resume_pos > 0 and not self._supports_range:
                    if not allow_refetch:
                        raise RuntimeError("Server does not support Range; cannot resume. "
                                           "Use --allow-refetch-nonseekable to refetch from start.")
                    else:
                        resume_pos = 0
                delay = retry_delay_func()
                print(f"  [RETRY] attempt {attempt}/{retry_count+1} after {delay:.1f}s "
                      f"(error {err_code})", file=sys.stderr)
                time.sleep(delay)

    def _do_download(self, resume_from):
        easy = _libcurl.curl_easy_init()
        if not easy:
            raise RuntimeError("Failed to init curl easy handle")
        try:
            _libcurl.curl_easy_setopt(easy, CURLOPT_URL, self.url.encode())
            _libcurl.curl_easy_setopt(easy, CURLOPT_HTTP_VERSION, CURL_HTTP_VERSION_2_0)
            ua = b"make139cas/1.0"
            _libcurl.curl_easy_setopt(easy, CURLOPT_USERAGENT, ua)
            _libcurl.curl_easy_setopt(easy, CURLOPT_FOLLOWLOCATION, 1)
            _libcurl.curl_easy_setopt(easy, CURLOPT_FAILONERROR, 1)
            _libcurl.curl_easy_setopt(easy, CURLOPT_TIMEOUT, 300)
            _libcurl.curl_easy_setopt(easy, CURLOPT_CONNECTTIMEOUT, 30)
            enc = b"gzip, deflate, br"
            _libcurl.curl_easy_setopt(easy, CURLOPT_ACCEPT_ENCODING, enc)

            if resume_from > 0:
                _libcurl.curl_easy_setopt(easy, CURLOPT_RESUME_FROM_LARGE, ctypes.c_longlong(resume_from))

            @CURL_WRITEFUNC
            def write_cb(data, size, nmemb, userdata):
                total = size * nmemb
                chunk = data[:total]
                self.acc.update(chunk)
                return total

            _libcurl.curl_easy_setopt(easy, CURLOPT_WRITEFUNCTION, write_cb)
            _libcurl.curl_easy_setopt(easy, CURLOPT_WRITEDATA, None)

            res = _libcurl.curl_easy_perform(easy)
            if res != CURLE_OK:
                exc = RuntimeError(f"Download failed: libcurl error {res}")
                exc.curl_errno = res
                raise exc
        finally:
            _libcurl.curl_easy_cleanup(easy)

class FTPSource(DataSource):
    """FTP 源，使用 ftplib，支持 SIZE 检测和断点续传"""
    def __init__(self, url, opts):
        super().__init__(url, opts)
        self.url = url
        self._expected_size = None
        self._supports_resume = False
        self.derive_name_and_output()
        # FTP SIZE 需要连接后才能取, 这里先用 --size(若有)固定分片边界。
        # 需要 189 且既无 --size 也无法预知时, 我们无法在此刻判断是否可满足;
        # 真正的“长度未知”报错推迟到 _do_ftp_download 取到 SIZE 之后。
        if self.declared_size is not None:
            self.acc = HashAccumulator(self.need_139, self.need_189,
                                       known_size=self.declared_size)

    def derive_name_and_output(self):
        if 'name' in self.opts:
            self.name = self.opts['name']
        else:
            parsed = urllib.parse.urlparse(self.url)
            path = percent_decode(parsed.path)
            base = os.path.basename(path)
            if base:
                self.name = base
            else:
                self.name = 'ftp_file'
                print(f"[WARN] Cannot determine filename from FTP URL '{self.url}', using 'ftp_file'. "
                      f"Use --name to override.", file=sys.stderr)
        self.default_output = os.path.join(os.getcwd(), sanitize_filename(self.name) + '.cas')

    def _get_ftp_size(self, ftp, path):
        """尝试获取文件大小，返回 int 或 None"""
        try:
            resp = ftp.sendcmd(f'SIZE {path}')
            if resp.startswith('213 '):
                return int(resp.split()[1])
        except ftplib.error_perm as e:
            if '550' in str(e):
                return None
            raise
        return None

    def _check_resume_support(self, ftp):
        """检查服务器是否支持 REST 命令"""
        try:
            ftp.sendcmd('REST 0')
            self._supports_resume = True
        except ftplib.error_perm:
            self._supports_resume = False

    def download_and_hash(self):
        retry_count = self.opts.get('retry', 0)
        retry_delay_func = self.opts.get('retry_delay', lambda: 5.0)
        retry_fatal = self.opts.get('retry_fatal', False)
        allow_refetch = self.opts.get('allow_refetch_nonseekable', False)

        parsed = urllib.parse.urlparse(self.url)
        host = parsed.hostname
        port = parsed.port or 21
        user = parsed.username or 'anonymous'
        passwd = parsed.password or 'anonymous@'
        path = parsed.path or '/'
        if not path.startswith('/'):
            path = '/' + path

        attempt = 0
        resume_pos = 0
        while True:
            attempt += 1
            try:
                self._do_ftp_download(host, port, user, passwd, path, resume_pos)
                self._finish()
                # 验证大小
                if self._expected_size is not None and self.total_bytes != self._expected_size:
                    raise ValueError(
                        f"Size mismatch: expected {self._expected_size}, got {self.total_bytes}"
                    )
                return
            except (ftplib.Error, OSError, EOFError, ConnectionError, ValueError) as e:
                # 使用显式异常元组代替 ftplib.all_errors
                if attempt > retry_count:
                    raise
                err_str = str(e).lower()
                is_network_error = any(x in err_str for x in [
                    'timed out', 'connection refused', 'connection reset',
                    'broken pipe', 'eof', 'timeout', 'size mismatch'
                ])
                is_fatal_ftp = any(x in err_str for x in [
                    '530', '550 permission denied', '553'
                ])
                if is_fatal_ftp and not retry_fatal:
                    raise
                if not is_network_error and not is_fatal_ftp:
                    raise

                if resume_pos > 0 and not self._supports_resume:
                    if not allow_refetch:
                        raise RuntimeError(
                            "FTP server does not support REST; cannot resume. "
                            "Use --allow-refetch-nonseekable to refetch from start."
                        )
                    else:
                        resume_pos = 0
                delay = retry_delay_func()
                print(f"  [RETRY] FTP attempt {attempt}/{retry_count+1} after {delay:.1f}s "
                      f"({type(e).__name__}: {e})", file=sys.stderr)
                time.sleep(delay)

    def _do_ftp_download(self, host, port, user, passwd, path, resume_from):
        ftp = ftplib.FTP()
        ftp.connect(host, port, timeout=30)
        ftp.login(user, passwd)
        try:
            ftp.voidcmd('TYPE I')
            if self._expected_size is None:
                self._expected_size = self._get_ftp_size(ftp, path)
                self._check_resume_support(ftp)
                # 现在知道了 FTP SIZE(或确认拿不到), 统一校验大小
                self._intrinsic_size = self._expected_size
                try:
                    self.check_size_usable()
                except SystemExit:
                    raise ValueError(
                        f"FTP 长度未知且需要 189 的 sliceMd5; 请用 --size 声明或 -T 139"
                    )
                # 以最终确定的长度固定分片边界重建累加器
                if self.resolved_size() is not None:
                    self.acc = HashAccumulator(self.need_139, self.need_189,
                                               known_size=self.resolved_size())

            if resume_from > 0:
                if self._supports_resume:
                    ftp.sendcmd(f'REST {resume_from}')
                else:
                    raise RuntimeError("Server does not support REST")

            if resume_from == 0:
                self.total_bytes = 0
                self.acc = HashAccumulator(self.need_139, self.need_189,
                                           known_size=self.resolved_size())

            def callback(data):
                self.acc.update(data)

            ftp.retrbinary(f'RETR {path}', callback)
        finally:
            try:
                ftp.quit()
            except Exception:
                pass

# ----------------------------------------------------------------------
# 覆盖交互
# ----------------------------------------------------------------------
def resolve_output_path(default_path, force, no_overwrite):
    """
    确定最终输出路径。
    返回 (final_path, should_write) ，should_write 为 False 表示取消。
    """
    if not os.path.exists(default_path):
        return default_path, True
    if force:
        return default_path, True
    if no_overwrite:
        print(f"[ERROR] Output file exists: {default_path}", file=sys.stderr)
        sys.exit(1)
    dirname = os.path.dirname(default_path) or '.'
    basename = os.path.basename(default_path)
    while True:
        try:
            inp = input(f"File '{basename}' exists. Enter new basename (or empty to cancel): ").strip()
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return None, False
        if not inp:
            return None, False
        if '/' in inp or '\\' in inp:
            print("Basename cannot contain path separators.", file=sys.stderr)
            continue
        new_path = os.path.join(dirname, inp)
        if os.path.exists(new_path):
            print(f"'{inp}' also exists. Try again.", file=sys.stderr)
            continue
        return new_path, True

# ----------------------------------------------------------------------
# 主处理函数
# ----------------------------------------------------------------------
def process_source(source_str, local_opts, global_opts):
    """处理单个源，返回 True 成功，False 失败"""
    opts = dict(global_opts)
    opts.update(local_opts)  # 局部覆盖全局

    # 确定源类型
    if source_str == '-':
        src = StdinSource(opts)
    elif source_str.startswith('ftp://'):
        src = FTPSource(source_str, opts)
    elif source_str.startswith(('http://', 'https://')):
        src = HTTPSource(source_str, opts)
    else:
        if not os.path.isfile(source_str):
            print(f"[ERROR] File not found: {source_str}", file=sys.stderr)
            return False
        src = LocalFileSource(source_str, opts)

    # 确定输出路径
    output_spec = opts.get('output')  # 可能来自局部 -o 或全局 -O
    if output_spec:
        if os.path.isdir(output_spec):
            # 输出到目录（不检查可写性，让后面的 open 失败自然报错）
            output_path = os.path.join(output_spec, sanitize_filename(src.name) + '.cas')
        else:
            output_path = output_spec
    else:
        output_path = src.default_output

    if not output_path.endswith('.cas'):
        output_path += '.cas'

    final_path, should_write = resolve_output_path(
        output_path,
        opts.get('force', False),
        opts.get('no_overwrite', False)
    )
    if not should_write:
        print(f"[SKIP] {source_str}", file=sys.stderr)
        return False

    # 流式读取并计算哈希
    targets = []
    if src.need_139:
        targets.append('139')
    if src.need_189:
        targets.append('189')
    print(f"[HASH] {src.name} (target={','.join(targets)}) ...", flush=True)
    t0 = time.perf_counter()
    try:
        src.download_and_hash()
    except Exception as e:
        print(f"[ERROR] {source_str}: {e}", file=sys.stderr)
        return False
    elapsed = time.perf_counter() - t0

    name, size, sha256_hex, md5_hex, slice_md5_hex = src.get_result()
    cas_str = encode_cas139(name, size, sha256_hex,
                            md5_hex=md5_hex, slice_md5_hex=slice_md5_hex)

    with open(final_path, 'w', encoding='ascii') as f:
        f.write(cas_str)

    speed = size / 1024**2 / elapsed if elapsed > 0 else 0
    extra = ""
    if sha256_hex:
        extra += f", sha256={sha256_hex[:16]}..."
    if md5_hex:
        extra += f", md5={md5_hex[:16]}..."
    print(f"[OK] {final_path} ({size:,} B{extra}, "
          f"{elapsed:.1f}s, {speed:.0f} MB/s)")
    return True

# ----------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------
def main():
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)

    _libcurl.curl_global_init(3)
    try:
        global_opts, tasks = parse_args(sys.argv[1:])
        exit_code = 0
        for local_opts, source in tasks:
            if not process_source(source, local_opts, global_opts):
                exit_code = 1
        sys.exit(exit_code)
    finally:
        _libcurl.curl_global_cleanup()

if __name__ == '__main__':
    main()
