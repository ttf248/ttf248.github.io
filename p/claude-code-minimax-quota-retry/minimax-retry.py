"""在 MiniMax 套餐额度窗口切换后唤醒当前 Claude Code 交互会话。"""

import json
import os
import re
import sys
import time
from contextlib import ExitStack, suppress
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID


CHINA_TIME = timezone(timedelta(hours=8))
RESET_HOURS = (0, 5, 10, 15, 20)
RESET_GRACE = timedelta(seconds=10)
MINIMAX_HOSTS = {"api.minimaxi.com", "api.minimax.cn", "api.minimax.io"}
REWAKE_NOTICE = "[MiniMax 2056] The scheduled quota reset time has passed."
USER_RECORD = re.compile(rb'"type"\s*:\s*"user"')
TURN_RECORD = re.compile(rb'"type"\s*:\s*"(?:user|assistant|api-request)"')
RECEIPT_LOOKBACK = 4 * 1024 * 1024


def next_retry_at(now):
    """按北京时间取严格晚于当前时刻的重置点，给服务端留出刷新余量。"""
    now = now.astimezone(CHINA_TIME)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for hour in RESET_HOURS:
        reset_at = midnight + timedelta(hours=hour)
        if reset_at > now:
            return reset_at + RESET_GRACE
    return midnight + timedelta(days=1) + RESET_GRACE


def is_minimax(base_url):
    try:
        upstream = urlsplit(base_url)
    except ValueError:
        return False
    return upstream.scheme == "https" and upstream.hostname in MINIMAX_HOSTS


def is_quota_error(event, base_url):
    if event.get("hook_event_name") != "StopFailure" or event.get("error") != "rate_limit":
        return False
    if not is_minimax(base_url):
        return False

    # Claude Code 通常把供应商正文放在 last_assistant_message。
    return any(
        re.search(r"\(2056\)\s*$", event.get(field) or "")
        for field in ("last_assistant_message", "error_details")
    )


def records_from_end(transcript, record_pattern, limit=None):
    """分块逆读 JSONL，保留跨块行并忽略尚未写完整的记录。"""
    with open(transcript, "rb") as stream:
        offset = stream.seek(0, os.SEEK_END)
        earliest = max(0, offset - limit) if limit else 0
        partial = b""
        while offset > earliest:
            size = min(offset - earliest, 64 * 1024)
            offset -= size
            stream.seek(offset)
            lines = (stream.read(size) + partial).split(b"\n")
            partial = lines.pop(0) if offset else b""
            for line in reversed(lines):
                if not record_pattern.search(line):
                    continue
                try:
                    record = json.loads(line)
                except (UnicodeError, ValueError):
                    continue
                if isinstance(record, dict):
                    yield record


def latest_prompt_id(transcript):
    """从会话记录末尾查找最近的提示，避免重启已经手动续跑的任务。"""
    for record in records_from_end(transcript, USER_RECORD):
        if record.get("type") == "user" and record.get("promptId"):
            return record["promptId"]
    return None


def state_prefix(session_id):
    """按会话隔离等候状态，刷新状态栏时只读取当前会话的数据。"""
    config = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    root = Path(config) / "state" / "minimax-retry"
    return root / str(UUID(session_id))


def read_state(path):
    with suppress(OSError, ValueError):
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict):
            return state
    return {}


def write_state(path, state):
    staging = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        staging.write_text(json.dumps(state), encoding="utf-8")
        staging.replace(path)
    finally:
        with suppress(OSError):
            staging.unlink(missing_ok=True)


def lock_file(stream, blocking):
    """锁由系统在文件句柄关闭或进程退出时释放，状态文件可安全保留。"""
    if os.name == "nt":
        import msvcrt

        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        mode = fcntl.LOCK_EX
        fcntl.flock(stream.fileno(), mode if blocking else mode | fcntl.LOCK_NB)


def process_running(pid):
    if os.name == "nt":
        from ctypes import WinDLL, wintypes

        # Windows 的 os.kill(pid, 0) 不是只读探测。通过进程句柄检查退出信号。
        kernel = WinDLL("kernel32")
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258
        finally:
            kernel.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def active_owner(state):
    pid = state.get("pid")
    return type(pid) is int and pid > 0 and process_running(pid)


def legacy_wait(prefix):
    """升级时保留已经由旧脚本开始的等待，直至旧进程退出。"""
    for path in prefix.parent.glob(f"{prefix.name}-*.json"):
        state = read_state(path)
        if active_owner(state):
            return state
        with suppress(OSError):
            path.unlink()
    return {}


def pending_wait(event):
    prefix = state_prefix(event["session_id"])
    state = read_state(prefix.with_suffix(".json"))
    if not active_owner(state):
        state = legacy_wait(prefix)
    if state and state["prompt_id"] == latest_prompt_id(event["transcript_path"]):
        return datetime.fromtimestamp(state["retry_at"], CHINA_TIME)
    return None


def is_turn_prompt(record):
    if not record.get("promptId") or "toolUseResult" in record or record.get("isMeta"):
        return False
    message = record.get("message") or {}
    content = message.get("content")
    return not (
        isinstance(content, list)
        and any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content)
    )


def retry_receipt_from_history(transcript):
    """用系统生成的唤醒提示定位同一轮的真实模型响应。"""
    result = None
    sent = False
    for record in records_from_end(transcript, TURN_RECORD, RECEIPT_LOOKBACK):
        if record.get("isSidechain"):
            continue
        kind = record.get("type")
        if kind == "assistant" and result is None:
            if record.get("isApiErrorMessage"):
                result = "重试失败"
            elif record.get("madeBy") == "model" or record.get("requestRef"):
                result = "已收到响应"
        elif kind == "api-request" and record.get("querySource") == "repl_main_thread":
            sent = True
        elif kind == "user" and is_turn_prompt(record):
            origin = record.get("origin") or {}
            content = (record.get("message") or {}).get("content")
            text = content if isinstance(content, str) else " ".join(
                block.get("text") or ""
                for block in (content or [])
                if isinstance(block, dict)
            )
            if (
                origin.get("kind") == "task-notification"
                and record.get("promptSource") == "system"
                and REWAKE_NOTICE in text
            ):
                timestamp = datetime.fromisoformat(record["timestamp"]).timestamp()
                return {"at": timestamp, "label": result or ("已发起请求" if sent else "已唤醒，等待请求")}
            # 用户后来独立发起的请求，及其结果，都属于另一轮。
            result, sent = None, False
    return None


def retry_receipt(event, prefix):
    transcript = Path(event["transcript_path"])
    file_stat = transcript.stat()
    stamp = [file_stat.st_dev, file_stat.st_ino, file_stat.st_size, file_stat.st_mtime_ns]
    cache_path = prefix.with_suffix(".receipt.json")
    cached = read_state(cache_path)
    if cached.get("stamp") == stamp:
        return cached.get("receipt")

    receipt = retry_receipt_from_history(transcript)
    previous = cached.get("stamp") or []
    if (
        receipt is None and len(previous) == 4
        and previous[:2] == stamp[:2] and previous[2] < stamp[2]
    ):
        # 日志仍在追加时，保留已经滑出扫描范围的终态。
        old_receipt = cached.get("receipt")
        if old_receipt and old_receipt["label"] in {"已收到响应", "重试失败"}:
            receipt = old_receipt
    with suppress(OSError):
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        write_state(cache_path, {"stamp": stamp, "receipt": receipt})
    return receipt


def retry_status(event):
    if not is_minimax(os.environ.get("ANTHROPIC_BASE_URL", "")):
        return ""
    with suppress(OSError, ValueError, TypeError, KeyError, AttributeError):
        prefix = state_prefix(event["session_id"])
        retry_at = pending_wait(event)
        if retry_at is not None:
            seconds = ceil((retry_at - datetime.now(CHINA_TIME)).total_seconds())
            if seconds <= 0:
                return "MiniMax 定点重试 · 正在唤醒"
            hours, remainder = divmod(seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            return (
                f"MiniMax 定点重试 · 等待 {retry_at:%m-%d %H:%M:%S}（北京时间）"
                f" · 剩余 {hours:02}:{minutes:02}:{seconds:02}"
            )
        receipt = retry_receipt(event, prefix)
        plan = read_state(prefix.with_suffix(".json"))
        dispatched = plan.get("dispatched_at")
        if (
            dispatched and (receipt is None or dispatched > receipt["at"])
            and plan["prompt_id"] == latest_prompt_id(event["transcript_path"])
        ):
            label = "已提交唤醒" if time.time() - dispatched < 30 else "唤醒未确认"
            receipt = {"at": dispatched, "label": label}
        if receipt:
            when = datetime.fromtimestamp(receipt["at"], CHINA_TIME)
            return f"MiniMax 定点重试 · 上次 {when:%m-%d %H:%M:%S} · {receipt['label']}"
    return "MiniMax 定点重试 · 待命"


def token_count(count):
    for unit, divisor in (("M", 1_000_000), ("k", 1_000)):
        if count >= divisor:
            return f"{count / divisor:.1f}".rstrip("0").rstrip(".") + unit
    return str(count)


def context_status(window):
    used = window.get("total_input_tokens")
    capacity = window.get("context_window_size")
    pressure = window.get("used_percentage")
    if (
        not isinstance(used, int) or not isinstance(capacity, int)
        or capacity <= 0 or (used == 0 and pressure is None)
    ):
        return "上下文待统计"

    # 2.1.336 起，CLI 的百分比跟随有效压缩窗口。模型占用单独按总容量计算。
    status = f"上下文 {token_count(used)}/{token_count(capacity)}（{used / capacity:.0%}）"
    alternate_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    global_json = (Path(alternate_dir) if alternate_dir else Path.home()) / ".claude.json"
    compact_disabled = read_state(global_json).get("autoCompactEnabled") is False
    for key in ("DISABLE_AUTO_COMPACT", "DISABLE_COMPACT"):
        compact_disabled |= os.environ.get(key, "").lower() in {"1", "true", "yes", "on"}
    if isinstance(pressure, (int, float)) and not compact_disabled:
        status += f" · 压缩进度 {pressure:g}%"
    return status


def status_line():
    """原状态栏的模型与上下文信息，再附一行定点重试状态。"""
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    event = json.load(sys.stdin.buffer)
    window = event.get("context_window") or {}
    model = (event.get("model") or {}).get("display_name") or "?"
    print(f"[{model}] {context_status(window)}")
    status = retry_status(event)
    if status:
        print(status)
    return 0


def wait_for_session(event):
    """同一会话只有持有计时锁的进程可以等待和唤醒。"""
    prompt_id, transcript = event["prompt_id"], event["transcript_path"]
    prefix = state_prefix(event["session_id"])
    prefix.parent.mkdir(parents=True, exist_ok=True)
    # 更新锁串行化状态交接。计时锁在整个等待期间只由一个进程持有。
    update_lock = prefix.with_suffix(".update.lock")
    wait_lock = prefix.with_suffix(".wait.lock")
    plan_path = prefix.with_suffix(".json")

    with ExitStack() as worker:
        with update_lock.open("a+b") as update:
            lock_file(update, blocking=True)
            if latest_prompt_id(transcript) != prompt_id or legacy_wait(prefix):
                return False
            plan = read_state(plan_path)
            if plan.get("prompt_id") == prompt_id and (plan.get("dispatched") or active_owner(plan)):
                return False

            owner = worker.enter_context(wait_lock.open("a+b"))
            try:
                lock_file(owner, blocking=False)
            except OSError:
                # 新请求也失败时，转交请求目标，沿用当前的唤醒时间。
                if not active_owner(plan):
                    raise
                write_state(plan_path, {**plan, "prompt_id": prompt_id})
                return False

            write_state(plan_path, {
                "pid": os.getpid(),
                "prompt_id": prompt_id,
                "retry_at": next_retry_at(datetime.now(CHINA_TIME)).timestamp(),
            })

        while True:
            with update_lock.open("a+b") as update:
                lock_file(update, blocking=True)
                plan = read_state(plan_path)
                remaining = plan["retry_at"] - time.time()
                newest = latest_prompt_id(transcript)
                if newest != plan["prompt_id"]:
                    plan_path.unlink(missing_ok=True)
                    worker.close()
                    return False
                if remaining <= 0:
                    write_state(plan_path, {"prompt_id": newest, "dispatched": True, "dispatched_at": time.time()})
                    worker.close()
                    return True
            time.sleep(min(remaining, 5))


def main():
    try:
        event = json.load(sys.stdin.buffer)
        if not is_quota_error(event, os.environ.get("ANTHROPIC_BASE_URL", "")):
            return 0
        if not all(event.get(key) for key in ("session_id", "prompt_id", "transcript_path")):
            return 0
        if not wait_for_session(event):
            return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return 0

    # asyncRewake 将退出码 2 和 stderr 交给原交互会话，开启下一轮请求。
    print(
        f"{REWAKE_NOTICE} "
        "Continue the previous unfinished user request from the existing session state. "
        "Check completed work before repeating any action and follow normal permissions.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(status_line() if sys.argv[1:] == ["--status-line"] else main())
