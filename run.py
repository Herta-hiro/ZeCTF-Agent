#!/usr/bin/env python
"""CTF 自动解题 Agent 入口。

用法：
  python run.py probe                 # 环境自检：VPN / 平台 / 模型
  python run.py list                  # 拉题单并按预期收益排序
  python run.py solve <unique_code>   # 只跑一道题（调试用）
  python run.py start                 # 正式跑分：三槽位并发
  python run.py status                # 查看历史进度
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from agent.config import CFG, setup_stdout
from agent.llm import LLMClient, ping_chat, probe_models
from agent.log import get_logger
from agent.platform import Platform, PlatformError, TaskEnded, vpn_healthcheck
from agent.scheduler import Scheduler
from agent.state import StateStore

setup_stdout()
log = get_logger("main")


def cmd_probe() -> int:
    ok_all = True
    print("=" * 60)
    print("1) VPN 预检", CFG.vpn_check_url)
    ok, msg = vpn_healthcheck()
    print(("   ✅ " if ok else "   ❌ ") + msg)
    ok_all &= ok

    print("2) 平台连通")
    missing = CFG.validate()
    if missing:
        print("   ❌ 缺少环境变量: " + ", ".join(missing))
        print("   请在 ctf_agent/.env 里补齐（参考 .env.example）")
        ok_all = False
    else:
        try:
            api = Platform()
            chs = api.list_challenges()
            print(f"   ✅ 题单 {len(chs)} 道，"
                  f"总分 {sum(c.total_score for c in chs)}，"
                  f"已完成 {sum(1 for c in chs if c.is_completed)}")
            api.close()
        except Exception as e:
            print(f"   ❌ {type(e).__name__}: {e}")
            ok_all = False

    print("3) 模型 API")
    if not CFG.llm_base_url or not CFG.llm_api_key:
        print("   ❌ 缺少 LLM_BASE_URL / LLM_API_KEY")
        ok_all = False
    else:
        ok, msg = probe_models(CFG.llm_base_url, CFG.llm_api_key)
        print(("   ✅ " if ok else "   ❌ ") + msg)
        ok_all &= ok
        if CFG.llm_model:
            ok2, msg2 = ping_chat(CFG.llm_base_url, CFG.llm_api_key, CFG.llm_model)
            print(("   ✅ " if ok2 else "   ❌ ") + msg2)
            ok_all &= ok2
        else:
            print("   ⚠️ 未设置 LLM_MODEL（上面列表里挑一个填进 .env）")
            ok_all = False

    print("=" * 60)
    print("剩余比赛时间: %.0f 分钟" % (CFG.seconds_left() / 60))
    print("自检结果: " + ("全部通过，可以开跑" if ok_all else "有未通过项"))
    return 0 if ok_all else 1


def cmd_list() -> int:
    api = Platform()
    store = StateStore()
    try:
        chs = api.list_challenges()
    except Exception as e:
        print(f"获取题单失败: {type(e).__name__}: {e}")
        return 1
    sched = Scheduler(api, LLMClient(), store)
    rows = []
    for ch in chs:
        st = store.get(ch.unique_code)
        rows.append((sched.score(ch), ch, st))
    rows.sort(key=lambda r: r[0], reverse=True)
    print(f"{'优先级':>7} {'题目':<34} {'类型':<10} {'难度':<8} {'分':>5} {'flag':>7} {'状态':<10} {'历史'}")
    print("-" * 110)
    for s, ch, st in rows:
        flagp = f"{ch.correct_flag_count}/{ch.flag_count}"
        print(f"{s:>7.3f} {ch.unique_code:<34} {ch.category:<10} {ch.difficulty:<8} "
              f"{ch.total_score:>5} {flagp:>7} {ch.container_status:<10} {st.status}({st.attempts}轮)")
    api.close()
    return 0


def cmd_status() -> int:
    store = StateStore()
    allst = store.all()
    if not allst:
        print("暂无历史记录")
        return 0
    for code, st in sorted(allst.items()):
        print(f"\n=== {code} :: {st.status} ({st.attempts} 轮, 提交 {len(st.submitted)} 次)")
        if st.summary:
            print("  结论:", st.summary[:300])
        for f in st.findings[-8:]:
            print("   -", f[:200])
    return 0


def cmd_solve(code: str) -> int:
    ok, msg = vpn_healthcheck()
    if not ok:
        print(f"❌ VPN 未连通：{msg}\n先连靶场 VPN 再跑。")
        return 1
    api = Platform()
    llm = LLMClient()
    store = StateStore()
    sched = Scheduler(api, llm, store, max_slots=1, single=code)
    try:
        sched.run()
    finally:
        api.close()
        llm.close()
    return 0


def cmd_start() -> int:
    ok, msg = vpn_healthcheck()
    if not ok:
        print(f"❌ VPN 未连通：{msg}\n先连靶场 VPN 再跑。")
        return 1
    missing = CFG.validate()
    if missing:
        print("❌ 缺少环境变量: " + ", ".join(missing))
        return 1
    api = Platform()
    llm = LLMClient()
    store = StateStore()
    sched = Scheduler(api, llm, store)
    try:
        sched.run()
    except KeyboardInterrupt:
        print("\n中断，正在关闭容器…")
        sched._close_all()
        store.save_all()
    finally:
        api.close()
        llm.close()
        print(json.dumps(llm.usage, ensure_ascii=False))
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="CTF 自动解题 Agent")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("probe")
    sub.add_parser("list")
    sub.add_parser("status")
    s = sub.add_parser("solve")
    s.add_argument("unique_code")
    sub.add_parser("start")
    args = p.parse_args()

    if args.cmd == "probe":
        return cmd_probe()
    if args.cmd == "list":
        return cmd_list()
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "solve":
        return cmd_solve(args.unique_code)
    if args.cmd == "start":
        return cmd_start()
    p.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
