"""机器现在忙不忙：唯一真源。关机守卫、手动关机检查、远程键鼠、派发闸门、看跑都只问这里，
不再各自抄一份进程名清单（原来 engine、winrun、winps、watch-run、dispatch_guard、
shutdown_guard、wingui 各写各的，互相对不上：认 ok-ww.exe 但自动跑时它根本不存在，
漏 Wuthering Waves.exe）。

三类原因，调用方按用途要哪几类：
- 在跑（总是查）：AUTO-MAS 说有任务、或脚本进程在（Engine._scripts_running，读不到算在跑）；
  中继自己的活：采集补跑、刷声骸、补跑、母本被临时改过还没改回。
- games：游戏或模拟器开着（config.GAME_PROCS）。关机、派发要看；远程键鼠不看（修游戏就得点它）。
- holds：故障留机锁、调试模式或留机锁两分钟内刚关。只关乎关不关机，不关乎在不在跑。

机器上的命令行（Mac 端脚本经 ssh 调）：
    "C:\\Program Files\\ArkRelay\\runtime\\python\\python.exe" "C:\\Program Files\\ArkRelay\\launch.py" busy [--games] [--holds] [--json]
空闲退出 0 并打印「空闲」；忙退出 1，每行一条「忙：原因」；出错不抓，非 0 退出，调用方按忙处理。
--json 只打一行 {"busy": [原因…]}，中文转成 \\u 转义：PowerShell 按本机代码页解码管道，原样中文会乱码。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from ark_relay.core import config, winproc
from ark_relay.core.config import SERVER_TZ

# 调试模式或留机锁刚关后，中继大约一分钟判一次关机；给它两轮，先做完被拦着的活
# （2026-10-22 台账 #110：关掉调试模式 2 秒后采集补跑就开始了，手动关机把它切断）。
JUST_OFF_GRACE = timedelta(minutes=2)


def reasons(state_dir, now: datetime, *, scripts_running, games: bool = False, holds: bool = False) -> list[str]:
    """不该关机 / 不该插手的原因；空表＝空闲。"""
    from ark_relay.features import collect_retry, echofarm, essence, makeup, modes  # noqa: PLC0415
    state_dir = Path(state_dir)
    why = []
    if scripts_running():
        why.append("调度程序有任务在跑")
    if games and config.IS_WINDOWS:
        state, matched = winproc.any_running(config.GAME_PROCS)
        if state is winproc.ProcState.UNKNOWN:
            why.append("读不到正在运行的程序列表，按游戏开着算")
        elif matched:
            why.append("游戏或模拟器开着：" + "、".join(n[:-4] for n in config.GAME_PROCS if n in matched))
    try:
        rec = json.loads((state_dir / "collect-retry" / f"{now:%Y-%m-%d}.json").read_text(encoding="utf-8"))
        begun = datetime.fromisoformat(rec["started"])
    except (OSError, ValueError, KeyError, TypeError):
        rec, begun = {}, None
    if rec and "finished" not in rec and begun and now - begun < collect_retry.STAMP_STALE:
        why.append(f"采集补跑在跑（{begun.astimezone(SERVER_TZ):%H:%M} 开始）")
    if farm := echofarm.current(state_dir):
        why.append(f"刷声骸在跑（{farm.get('name') or '?'}，到 {farm.get('until')}）")
    if going := makeup.in_flight(state_dir, now):
        why.append(f"补跑在跑（{'、'.join(going)}）")
    if makeup._narrow_file(state_dir).exists():
        why.append("补跑临时改过的母本还没改回")
    if essence._narrow_file(state_dir).exists():
        why.append("基质刷垫子补刷临时改过的母本还没改回")
    if holds:
        if hold := modes.alarm_hold_info(state_dir, now):
            why.append(f"故障留机锁开着（留机至 {hold.get('until') or '未知'}，{hold.get('reason') or '有未修完的故障'}）")
        for what, at in modes.just_switched_off(state_dir).items():
            if timedelta(0) <= now - at < JUST_OFF_GRACE:
                why.append(f"{what}刚关，先等中继判一次关机（它会先做该补的再自己关）")
    return why


def main(state_dir, argv: list[str]) -> int:
    """命令行：见模块说明。"""
    from ark_relay.core.engine import Engine  # noqa: PLC0415
    from ark_relay.features import echofarm  # noqa: PLC0415
    now = datetime.now(tz=SERVER_TZ)
    why = reasons(state_dir, now, scripts_running=Engine._scripts_running,
                  games="--games" in argv, holds="--holds" in argv)
    if "--json" in argv:
        print(json.dumps({"busy": why}), flush=True)
        return 1 if why else 0
    lines = [f"忙：{w}" for w in why] or ["空闲"]
    if why and (farm := echofarm.current(state_dir)):
        lines += [f"  {h}" for h in echofarm.order_hints(farm, now)]
    print("\n".join(lines), flush=True)
    return 1 if why else 0
