#!/bin/bash
# 已停用旧版自动重试循环（原脚本固定 websearch-bench@v1，且可能在不知情时消耗跑分次数）。
# 默认只打印提示，不做任何提交；确实需要显式启用时：
#   PURR_ALLOW_AUTORETRY=1 ./autoretry.sh
if [ "${PURR_ALLOW_AUTORETRY:-0}" != "1" ]; then
  echo "autoretry.sh 已停用：请手动执行 harness-bench，或显式设置 PURR_ALLOW_AUTORETRY=1 后再运行。" >&2
  exit 0
fi
cd /home/agent || exit 1
LOG=/tmp/pf-autoretry.log
: > "$LOG"
for i in $(seq 1 10); do
  ts=$(date '+%m-%d %H:%M:%S')
  HARNESS_BENCH_ALLOW_INSPECTION=1 PURRFORGE_BENCH_DEBUG=/tmp/pf-bench-debug.jsonl \
    timeout 480 ~/.local/bin/harness-bench run --data-id websearch-bench@v2 --rerun \
    -- /home/agent/purrforge/my-harness/bench_wrap.py > "/tmp/pf-auto-$i.log" 2>&1
  ec=$?
  if grep -q "预检未通过" "/tmp/pf-auto-$i.log"; then
    echo "[$ts] attempt $i: preflight FAILED (ec=$ec), retry in 300s" >> "$LOG"
    sleep 300
  else
    echo "[$ts] attempt $i: preflight PASSED (ec=$ec)" >> "$LOG"
    tail -40 "/tmp/pf-auto-$i.log" >> "$LOG"
    echo "=== FINREPORT ===" >> "$LOG"
    cat /tmp/pf-finreport.log 2>/dev/null >> "$LOG"
    break
  fi
done
echo "[$(date '+%m-%d %H:%M:%S')] autoretry loop ended" >> "$LOG"