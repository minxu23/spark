"""Ollama 的闸门：同一个 Ollama 地址同一时间只给一个任务用（见 docs/电脑端演进方案.md 决定 5）。

为什么按任务拿：两个任务用不同的模型交替发请求，Ollama 会同时把两个模型留在内存里，
48 GB 的 Mac 上两个 27B 模型就顶满了。只在单个请求上加锁防不住，所以重任务（流水线、
信息批次、报告……）在整个任务期间占着地址的闸门。

两层：
- 任务层：`hold(address, stop_flag)` 包住整个任务。等的时候不设超时，每 0.2 秒看一眼
  stop_flag，被停就抛 core.llm.Stopped。`try_hold(address)` 不等，占不到返回 None，给
  「忙就提示」的调用方用。
- 请求层：core/llm.py 每次往 Ollama 地址发请求时走 `request(...)`。当前任务已经占着这个
  地址，或者本进程里已经有人占着这个地址，就直接放行；本进程里没人占时才去拿跨进程的
  文件锁。这样 tools/ 下另起进程的脚本也被挡住，而任务自己分出去、忘了 carry 的线程不会
  等自己（不锁死）。代价：本进程里没包 hold 的调用路径不会和本进程的任务互斥。

「持有者」的定义：一个任务令牌（_Token）。`hold`/`try_hold` 进入时，当前上下文
（contextvar）里没有令牌就新建一个，退出时撤掉。同一个令牌可以对同一个地址重复 hold
（计深度）。令牌跟着 contextvar 走，不跟线程走：ThreadPoolExecutor 不会自动把 contextvar
带进工作线程，所以任务里分线程调模型的地方要用 `carry(fn)` 包一下，工作线程就算同一个
持有者。

哪些地址算 Ollama：后端是 ollama 时就是它的地址（没填用默认地址）；openai_compatible、
openrouter 填的地址，规范化以后等于设置里的 Ollama 地址才算。规范化只看 scheme、主机、
端口，不看路径；localhost、127.0.0.1、::1 当成同一个。cli 和云端后端不碰闸门，也不建锁文件。

锁：进程内一把互斥锁管状态，跨进程用 flock（锁文件在 Spark 设置目录下的 locks/，跟
core/manifest.py 的 manifest_lock 同一个目录）；进程崩了系统自动放掉。每个地址并发 1。

已知限制：
- 只管任务和任务之间。同一个任务里先用小模型、再换总结模型（overall_model、brief_model）时，
  Ollama 默认会把前一个模型在内存里留几分钟，两个大模型仍可能同时在内存里。这里不处理。
- 原生客户端（手机、Mac App）自己直接调 Ollama 时管不到。
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import os
import threading
import time
from typing import Callable, Iterator, Optional
from urllib.parse import urlsplit

POLL_SECONDS = 0.2
WAIT_MESSAGE = "等 Ollama 空出来（另一个任务正在用）"
BUSY_MESSAGE = "Ollama 正在跑别的任务，等它跑完再试"
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_DEFAULT_PORTS = {"http": 80, "https": 443}

StopFlag = Optional[Callable[[], bool]]
OnWait = Optional[Callable[[], None]]


# ---------------------------------------------------------------- 地址

def normalise(address: str) -> str:
    """规范化成 scheme://主机:端口。路径、末尾斜杠、大小写都不算；回环地址统一写成 127.0.0.1。"""
    raw = (address or "").strip()
    if "://" not in raw:
        raw = "http://" + raw
    parts = urlsplit(raw)
    scheme = (parts.scheme or "http").lower()
    host = (parts.hostname or "").lower()
    if host in _LOOPBACK:
        host = "127.0.0.1"
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = _DEFAULT_PORTS.get(scheme, 0)
    return f"{scheme}://{host}:{port}"


def ollama_address() -> str:
    """设置里的 Ollama 地址（没填用默认地址）。"""
    from core import settings
    from core.llm import DEFAULT_OLLAMA_HOST
    try:
        saved = settings.get("ai.api_bases.ollama") or ""
    except Exception:  # noqa: BLE001  设置坏了就按默认地址认
        saved = ""
    return saved.strip() or DEFAULT_OLLAMA_HOST


def gate_key(backend: str, api_base: str = "", *, ollama_base: Optional[str] = None) -> Optional[str]:
    """这个后端加地址要不要过闸门：要的话返回规范化后的地址，不要返回 None。

    ollama_base：调用方自己给的 Ollama 地址。不传（None）时读设置（ollama_address()），跟以前一样；
    传了就只拿它比，不读设置。传空串表示「没有 Ollama 地址」：只有后端本身是 ollama 时才过闸门。
    地址是 OpenRouter 官方地址时直接返回 None，不读设置（Ollama 不会在那个地址上）。"""
    from core.llm import DEFAULT_OLLAMA_HOST, OPENROUTER_API_BASE
    if backend == "ollama":
        return normalise(api_base or DEFAULT_OLLAMA_HOST)
    if backend in ("openai_compatible", "openrouter") and (api_base or "").strip():
        key = normalise(api_base)
        if key == normalise(OPENROUTER_API_BASE):
            return None
        known = ollama_address() if ollama_base is None else ollama_base
        if (known or "").strip() and key == normalise(known):
            return key
    return None


# ---------------------------------------------------------------- 状态

class _Token:
    """一个任务的持有者身份。held：地址 → 深度；suspended：暂停时让出去、继续时要重新拿的地址。"""

    def __init__(self) -> None:
        self.held: dict[str, int] = {}
        self.suspended: set[str] = set()


class _Gate:
    def __init__(self) -> None:
        self.holder: Optional[_Token] = None   # 占着这个地址的任务
        self.requests = 0                      # 请求层正在放行中的请求数
        self.fd: Optional[int] = None          # 持有 flock 的文件；holder 或 requests 在时才开着


_CURRENT: contextvars.ContextVar[Optional[_Token]] = contextvars.ContextVar("spark_llm_gate_token", default=None)
_GATES: dict[str, _Gate] = {}
_GUARD = threading.Lock()


def lock_path(key: str) -> str:
    from core import manifest
    folder = manifest.lock_dir()
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "ollama-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16] + ".lock")


def _flock_nb(key: str) -> Optional[int]:
    """试一次跨进程的文件锁；拿到返回 fd。调用方持有 _GUARD。"""
    fd = os.open(lock_path(key), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _drop_fd_if_idle(gate: _Gate) -> None:
    """没人占、也没有请求在放行时放掉文件锁。调用方持有 _GUARD。"""
    if gate.holder is None and gate.requests == 0 and gate.fd is not None:
        try:
            fcntl.flock(gate.fd, fcntl.LOCK_UN)
        finally:
            os.close(gate.fd)
            gate.fd = None


def _try_take(key: str, token: _Token) -> bool:
    """任务层试一次：没有别的任务占着、没有请求在放行、跨进程的锁也拿得到，才算拿到。"""
    with _GUARD:
        gate = _GATES.setdefault(key, _Gate())
        if gate.holder is token:
            return True
        if gate.holder is not None or gate.requests:
            return False
        if gate.fd is None:
            gate.fd = _flock_nb(key)
            if gate.fd is None:
                return False
        gate.holder = token
        return True


def _give_up(key: str, token: _Token) -> None:
    with _GUARD:
        gate = _GATES.get(key)
        if gate is not None and gate.holder is token:
            gate.holder = None
            _drop_fd_if_idle(gate)


def _wait_take(key: str, token: _Token, stop_flag: StopFlag, on_wait: OnWait) -> None:
    from core.llm import Stopped
    told = False
    while not _try_take(key, token):
        if stop_flag and stop_flag():
            raise Stopped("已停止")
        if not told and on_wait:
            told = True
            on_wait()
        time.sleep(POLL_SECONDS)


# ---------------------------------------------------------------- 任务层

def holds(address: str) -> bool:
    """当前上下文的任务占着这个地址吗。"""
    token = _CURRENT.get()
    if token is None:
        return False
    key = normalise(address)
    with _GUARD:
        return bool(token.held.get(key) and key not in token.suspended)


def _enter(key: str) -> tuple[_Token, Optional[contextvars.Token], bool]:
    """拿到当前令牌（没有就新建并装进 contextvar）。返回 (令牌, contextvar 的还原记号, 是否重入)。"""
    token = _CURRENT.get()
    reset = None
    if token is None:
        token = _Token()
        reset = _CURRENT.set(token)
    with _GUARD:
        again = token.held.get(key, 0) > 0 and key not in token.suspended
    return token, reset, again


def _leave(key: str, token: _Token, reset: Optional[contextvars.Token]) -> None:
    with _GUARD:
        depth = token.held.get(key, 0) - 1
        if depth > 0:
            token.held[key] = depth
            last = False
        else:
            token.held.pop(key, None)
            token.suspended.discard(key)
            last = True
    if last:
        _give_up(key, token)
    if reset is not None:
        _CURRENT.reset(reset)


@contextlib.contextmanager
def hold(address: str, stop_flag: StopFlag = None, on_wait: OnWait = None) -> Iterator[None]:
    """整个任务期间占着这个地址的闸门。别人占着就等，不设超时；等的时候 stop_flag 为真就抛
    Stopped。第一次需要等的时候调一次 on_wait（任务用它报一行进度）。同一个持有者可以嵌套。"""
    key = normalise(address)
    token, reset, again = _enter(key)
    try:
        if not again:
            _wait_take(key, token, stop_flag, on_wait)
        with _GUARD:
            token.held[key] = token.held.get(key, 0) + 1
            token.suspended.discard(key)
    except BaseException:
        if reset is not None:
            _CURRENT.reset(reset)
        raise
    try:
        yield
    finally:
        _leave(key, token, reset)


class _Held:
    """try_hold 拿到时返回的对象：必须马上用 with，退出时放掉。"""

    def __init__(self, key: str, token: _Token) -> None:
        self._key = key
        self._token = token
        self._reset: Optional[contextvars.Token] = None

    def __enter__(self) -> "_Held":
        if _CURRENT.get() is not self._token:
            self._reset = _CURRENT.set(self._token)
        return self

    def __exit__(self, *exc) -> None:
        _leave(self._key, self._token, self._reset)


def try_hold(address: str) -> Optional[_Held]:
    """不等，试一次。拿到返回一个要马上 with 的对象，占不到返回 None（调用方提示「Ollama 正在跑别的任务」）。"""
    key = normalise(address)
    token = _CURRENT.get()
    if token is None:
        token = _Token()
    with _GUARD:
        again = token.held.get(key, 0) > 0 and key not in token.suspended
    if not again and not _try_take(key, token):
        return None
    with _GUARD:
        token.held[key] = token.held.get(key, 0) + 1
        token.suspended.discard(key)
    return _Held(key, token)


def try_hold_for(backend: str, api_base: str = "", *, ollama_base: Optional[str] = None):
    """不等，试一次：不是 Ollama 地址返回空上下文（不建锁文件）；是 Ollama 地址则 try_hold，
    占不到返回 None。拿到的对象必须用 with 释放（可移交给后台工作线程 with）。
    ollama_base 同 gate_key：不传时读设置。"""
    key = gate_key(backend, api_base, ollama_base=ollama_base)
    if key is None:
        return contextlib.nullcontext()
    return try_hold(key)


def default_target(default_backend: str = "api") -> tuple[str, str]:
    """读取设置里的默认模型后端与地址，供不带表单参数的调用方传给 try_hold_for / hold_for。"""
    from core import llm_config
    try:
        cfg = llm_config.resolve({}, default_backend=default_backend)
        return cfg.get("backend") or "", cfg.get("api_base") or ""
    except llm_config.ConfigError:
        return "", ""


@contextlib.contextmanager
def hold_for(backend: str, api_base: str = "", stop_flag: StopFlag = None, on_wait: OnWait = None, *,
             ollama_base: Optional[str] = None) -> Iterator[None]:
    """任务入口用：后端加地址是 Ollama 地址才 hold，别的直接放行（不建锁文件）。
    ollama_base 同 gate_key：不传时读设置。"""
    key = gate_key(backend, api_base, ollama_base=ollama_base)
    if key is None:
        yield
        return
    with hold(key, stop_flag=stop_flag, on_wait=on_wait):
        yield


@contextlib.contextmanager
def released(stop_flag: StopFlag = None, on_wait: OnWait = None) -> Iterator[None]:
    """暂停时用：让出当前任务占着的所有地址，退出时重新拿。重新拿时要等就调一次 on_wait；
    等的过程中被停，就不再拿（不抛异常，任务接着看到 stop_flag 自己收尾；之后的请求走请求层）。"""
    token = _CURRENT.get()
    with _GUARD:
        keys = [k for k, d in (token.held.items() if token else []) if d > 0 and k not in token.suspended]
        for k in keys:
            token.suspended.add(k)
    for k in keys:
        _give_up(k, token)
    try:
        yield
    finally:
        for k in keys:
            try:
                _wait_take(k, token, stop_flag, on_wait)
            except Exception:  # noqa: BLE001  被停了：不再拿
                continue
            with _GUARD:
                token.suspended.discard(k)


def carry(fn: Callable) -> Callable:
    """把当前任务的持有者身份带进别的线程：ThreadPoolExecutor 不会自动带 contextvar。

    已知限制：带过去的是同一个令牌，令牌上的暂停状态（suspended）也是共用的。子任务暂停时
    （wait_if_paused 里的 released）会让出持有者的闸门；持有者暂停时，子任务也跟着没了闸门。
    现在会暂停的有三处：summit 的流水线（pipeline.process_job）、信息跟进（tracking.run_batch）、
    转写批次（transcribe_batch.run）。转写批次自己占着闸门（hold_for），又在同一个线程里调 process_job 并把
    pause_flag 交下去：process_job 暂停时让出的就是转写批次这个令牌，这正是要的（整批停下、闸门空出来）。
    三处都只在条目之间暂停，那时没有 carry 起的子线程在跑，所以共用令牌碰不到。以后让别的任务暂停、
    或者在条目中途（有子线程时）暂停，要先给子任务单独的令牌。"""
    token = _CURRENT.get()

    def run(*args, **kwargs):
        reset = _CURRENT.set(token)
        try:
            return fn(*args, **kwargs)
        finally:
            _CURRENT.reset(reset)
    return run


# ---------------------------------------------------------------- 请求层

@contextlib.contextmanager
def request(backend: str, api_base: str = "", stop_flag: StopFlag = None, *,
            ollama_base: Optional[str] = None) -> Iterator[None]:
    """core/llm.py 每次发请求时用。不是 Ollama 地址就直接放行。当前任务占着、或本进程已经有人
    占着这个地址就放行；本进程没人占时去拿跨进程的文件锁（等的时候看 stop_flag）。
    ollama_base 同 gate_key：不传时读设置。"""
    from core.llm import Stopped
    key = gate_key(backend, api_base, ollama_base=ollama_base)
    if key is None:
        yield
        return
    token = _CURRENT.get()
    while True:
        with _GUARD:
            gate = _GATES.setdefault(key, _Gate())
            in_held = (token is not None and token.held.get(key) and key not in token.suspended)
            if in_held:
                if gate.fd is None:
                    gate.fd = _flock_nb(key)
                if gate.fd is not None or gate.holder is token:
                    gate.requests += 1
                    break
            elif gate.holder is not None:
                # 无 contextvar 的本进程子线程保留防自锁放行；带其他/挂起令牌的线程必须等待
                if token is None and gate.fd is not None:
                    gate.requests += 1
                    break
            elif gate.requests == 0:
                if gate.fd is None:
                    gate.fd = _flock_nb(key)
                if gate.fd is not None:
                    gate.requests += 1
                    break
        if stop_flag and stop_flag():
            raise Stopped("已停止")
        time.sleep(POLL_SECONDS)
    try:
        yield
    finally:
        with _GUARD:
            gate.requests -= 1
            _drop_fd_if_idle(gate)
