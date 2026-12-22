#!/usr/bin/python3
"""跑分包装器：原样转发参数给 main.py，并把耗时与阶段信息落盘，便于诊断预检超时。"""
import json
import os
import subprocess
import sys
import tempfile
import time

LOG = "/tmp/pf-wrap.log"
MAIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
MAX_LOG_BYTES = 512 * 1024


def _rotate_log():
    try:
        if os.path.isdir(LOG):
            return
        if os.path.exists(LOG) and os.path.getsize(LOG) > MAX_LOG_BYTES:
            os.replace(LOG, LOG + ".1")
    except OSError:
        pass


def note(text):
    _rotate_log()
    try:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%H:%M:%S')}] {text}\n")
    except OSError:
        pass


def _mask_argv(argv):
    masked = []
    skip = False
    for a in argv:
        if skip:
            masked.append("<key>")
            skip = False
            continue
        if a == "--key":
            masked.append(a)
            skip = True
            continue
        if a.startswith("--key="):
            masked.append("--key=<key>")
            continue
        saw = a if len(a) <= 180 else a[:180] + "..."
        masked.append(saw)
    return masked


def _as_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _write_timeout_trace(argv):
    prompt = ""
    for index, arg in enumerate(argv):
        if arg == "prompt" and index + 1 < len(argv):
            prompt = argv[index + 1]
            break
    if not prompt and argv:
        prompt = argv[-1]
    now_ms = int(time.time() * 1000)
    records = [
        {
            "seq": 0,
            "turn": 1,
            "time": now_ms,
            "role": "user",
            "content": prompt,
        },
        {
            "seq": 1,
            "turn": 1,
            "time": now_ms,
            "role": "assistant",
            "content": "（运行超时：包装器等待 main.py 超时，未能完成作答）",
        },
    ]
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="pf-wrap-timeout-",
            suffix=".jsonl",
            delete=False,
        ) as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            return handle.name
    except OSError:
        return ""


def _emit_timeout(argv, exc, started):
    out = _as_text(getattr(exc, "stdout", ""))
    err = _as_text(getattr(exc, "stderr", ""))
    note(f"TIMEOUT elapsed={time.time()-started:.1f}s")
    if out:
        note("STDOUT " + out[:1200].replace("\n", " | "))
    if err:
        note("STDERR " + err[-1500:].replace("\n", " | "))
    result = {
        "answer": "（运行超时：未能及时返回结果）",
        "outputs": [],
        "trace": _write_timeout_trace(argv),
    }
    print("<hb_result>", flush=True)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    print("</hb_result>", flush=True)


def main():
    argv = sys.argv[1:]
    note("ARGV " + json.dumps(_mask_argv(argv), ensure_ascii=False)[:1500])
    env_keys = [
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    ]
    note("ENV " + json.dumps({k: os.environ.get(k, "") for k in env_keys}))
    started = time.time()
    try:
        proc = subprocess.run(
            [MAIN] + argv,
            capture_output=True,
            text=True,
            timeout=176,
        )
    except subprocess.TimeoutExpired as exc:
        _emit_timeout(argv, exc, started)
        sys.exit(0)
    except Exception as exc:
        note(f"WRAP ERROR {type(exc).__name__}: {exc}")
        result = {
            "answer": f"（运行失败：包装器异常 {type(exc).__name__}）",
            "outputs": [],
            "trace": _write_timeout_trace(argv),
        }
        print("<hb_result>", flush=True)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        print("</hb_result>", flush=True)
        sys.exit(0)
    note(f"EXIT {proc.returncode} elapsed={time.time()-started:.1f}s")
    note("STDOUT " + proc.stdout[:1200].replace("\n", " | "))
    note("STDERR " + proc.stderr[-1500:].replace("\n", " | "))
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    if proc.returncode != 0 and "<hb_result>" not in proc.stdout:
        result = {
            "answer": f"（运行失败：主程序退出码 {proc.returncode}）",
            "outputs": [],
            "trace": _write_timeout_trace(argv),
        }
        print("<hb_result>", flush=True)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        print("</hb_result>", flush=True)
        sys.exit(0)
    sys.exit(proc.returncode)


if __name__ == "__main__":
    main()