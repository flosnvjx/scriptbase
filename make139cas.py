#!/usr/bin/env python3
"""
make139cas CLI – 生成移动云盘(139) CAS 文件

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
"""

import base64
import ctypes
import ctypes.util
import ftplib
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.parse
from collections import OrderedDict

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
def encode_cas139(name, size, sha256_hex, create_time=None):
    """生成 Base64 紧凑 JSON CAS 字符串"""
    payload = OrderedDict([
        ("name", name),
        ("size", size),
        ("md5", ""),
        ("sliceMd5", ""),
        ("sha256", sha256_hex),
        ("recover_pass", ""),
        ("create_time", create_time or str(int(time.time()))),
    ])
    js = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return base64.b64encode(js.encode()).decode()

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
            if optname in ('output', 'retry', 'retry-delay', 'name'):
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
            if optchar in ('o', 'r', 'd'):
                i += 1
                if i >= n:
                    sys.exit(f"Option -{optchar} requires a value")
                val = argv[i]
                mapping = {'o': 'output', 'r': 'retry', 'd': 'retry_delay'}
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
        self.sha256_hash = hashlib.sha256()
        self._finished = False

    def derive_name_and_output(self):
        """子类实现：设置 self.name 和 self.default_output"""
        raise NotImplementedError

    def download_and_hash(self):
        """执行下载/读取并计算哈希，完成后设置 total_bytes 和 sha256_hash"""
        raise NotImplementedError

    def get_result(self):
        """返回 (name, size, sha256_hex)"""
        return self.name, self.total_bytes, self.sha256_hash.hexdigest()

class LocalFileSource(DataSource):
    def __init__(self, path, opts):
        super().__init__(path, opts)
        self.path = path
        self.derive_name_and_output()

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
                self.sha256_hash.update(chunk)
                self.total_bytes += len(chunk)

class StdinSource(DataSource):
    def __init__(self, opts):
        super().__init__('-', opts)
        self.derive_name_and_output()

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
            self.sha256_hash.update(chunk)
            self.total_bytes += len(chunk)

class HTTPSource(DataSource):
    """HTTP/HTTPS 源，使用 libcurl"""
    def __init__(self, url, opts):
        super().__init__(url, opts)
        self.url = url
        self._headers = {}
        self._supports_range = False
        self._resume_pos = 0
        self.derive_name_and_output()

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
                self.sha256_hash.update(chunk)
                self.total_bytes += len(chunk)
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

            if resume_from > 0:
                if self._supports_resume:
                    ftp.sendcmd(f'REST {resume_from}')
                else:
                    raise RuntimeError("Server does not support REST")

            if resume_from == 0:
                self.total_bytes = 0
                self.sha256_hash = hashlib.sha256()

            buf = bytearray()
            def callback(data):
                nonlocal buf
                buf.extend(data)
                self.sha256_hash.update(data)
                self.total_bytes += len(data)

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
    print(f"[HASH] {src.name} ...", flush=True)
    t0 = time.perf_counter()
    try:
        src.download_and_hash()
    except Exception as e:
        print(f"[ERROR] {source_str}: {e}", file=sys.stderr)
        return False
    elapsed = time.perf_counter() - t0

    name, size, sha256_hex = src.get_result()
    cas_str = encode_cas139(name, size, sha256_hex)

    with open(final_path, 'w', encoding='ascii') as f:
        f.write(cas_str)

    speed = size / 1024**2 / elapsed if elapsed > 0 else 0
    print(f"[OK] {final_path} ({size:,} B, sha256={sha256_hex[:16]}..., "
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
