"""终末地需求表（needtable.py）去海外源专项单测：
- 本机 <maaend_dir>/assets/locales/interface/zh_cn.json 与平铺目录直读（0 外网）；
- get_maaend() 本机目录缺失时直接报错而非静默爬 GitHub；
- 第 3 顺位超前预览（FORESIGHT_URL）优先读本机缓存、无缓存优雅兜底（零海外请求、不炸表）；
- 运行期硬护栏严拒 GitHub / jsDelivr / gh-proxy 域名，同时保留原有函数签名与国内源可用性。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _parts import check, fx_dir, run_parts, tmpdir


def _part_needtable_local_and_no_github():
    from ark_relay.features import needtable as nt  # noqa: PLC0415

    print("[1. 源码静态断言：needtable.py 彻底清零海外 GitHub/jsDelivr URL 与 github_doors]")
    src_text = Path(nt.__file__).read_text(encoding="utf-8")
    overseas_hits = [
        tok for tok in (
            "raw.githubusercontent.com",
            "fastly.jsdelivr.net",
            "cdn.jsdelivr.net",
            "gcore.jsdelivr.net",
            "https://github.com/",
        )
        if tok in src_text
    ]
    check("needtable.py 源码零海外下载 URL", overseas_hits, [])
    check("github_doors 与 MAAEND_RAW 已移除",
          (hasattr(nt, "github_doors"), hasattr(nt, "MAAEND_RAW")), (False, False))

    # 全程锁死 urlopen：任何发网行为立即暴露
    net_calls: list[str] = []
    real_urlopen = nt.urllib.request.urlopen

    def forbid_net(req, timeout=None):
        net_calls.append(getattr(req, "full_url", str(req)))
        raise AssertionError(f"意外发出外部网络请求: {net_calls[-1]}")

    nt.urllib.request.urlopen = forbid_net
    try:
        print("\n[2. ITEM_NAMES_URL 直读本机 <maaend_dir>/assets/locales/interface/zh_cn.json 与平铺目录]")
        d_assets = tmpdir("nt-assets-")
        zh_assets = d_assets / "assets" / "locales" / "interface" / "zh_cn.json"
        zh_assets.parent.mkdir(parents=True)
        zh_assets.write_text(json.dumps({
            "iconRecognition.name.item_gold": "折金票",
            "iconRecognition.name.item_prism": "协议棱柱",
            "other.key": "忽略项",
        }, ensure_ascii=False), encoding="utf-8")

        s_assets = nt.RulesSource.__new__(nt.RulesSource)
        s_assets.offline, s_assets.save, s_assets._memo, s_assets.maaend_from = None, None, {}, {}
        s_assets.maaend_dir, s_assets.state_dir = d_assets, None
        got_assets = s_assets.get_url("client-item-names", nt.ITEM_NAMES_URL, nt.trim_item_names)
        check("assets/locales/interface/zh_cn.json 正确解析并过滤",
              got_assets, {"item_gold": "折金票", "item_prism": "协议棱柱"})

        d_flat = tmpdir("nt-flat-")
        zh_flat = d_flat / "locales" / "interface" / "zh_cn.json"
        zh_flat.parent.mkdir(parents=True)
        zh_flat.write_text(json.dumps({"iconRecognition.name.item_gold": "折金票"}, ensure_ascii=False), encoding="utf-8")
        s_flat = nt.RulesSource.__new__(nt.RulesSource)
        s_flat.offline, s_flat.save, s_flat._memo, s_flat.maaend_from = None, None, {}, {}
        s_flat.maaend_dir, s_flat.state_dir = d_flat, None
        check("发布版平铺 locales/interface/zh_cn.json 同样 0 外网可读",
              s_flat.get_url("client-item-names", nt.ITEM_NAMES_URL, nt.trim_item_names),
              {"item_gold": "折金票"})

        print("\n[3. get_maaend() 本机目录缺失直接报错，绝不静默爬 GitHub]")
        s_missing = nt.RulesSource.__new__(nt.RulesSource)
        s_missing.offline, s_missing.save, s_missing._memo, s_missing.maaend_from = None, None, {}, {}
        s_missing.maaend_dir, s_missing.state_dir = None, None
        try:
            s_missing.get_maaend(nt.ESSENCE_MATCHER, nt.trim_essence_matcher)
            err_missing = None
        except FileNotFoundError as exc:
            err_missing = str(exc)
        check("maaend_dir=None 时 get_maaend 抛 FileNotFoundError（0 外网）",
              (err_missing is not None, "不再绕 GitHub" in (err_missing or ""), net_calls),
              (True, True, []))

        # essence_advice 捕获 FileNotFoundError 后优雅落入 reason，不炸整张需求表
        advice = nt.essence_advice(s_missing, "玉中身")
        check("essence_advice 在缺少本机 MaaEnd 时返回空建议与白话原因（0 外网）",
              (advice["terms"], advice["points"], "FileNotFoundError" in advice["reason"], net_calls),
              (None, None, True, []))

        print("\n[4. 第 3 顺位超前预览（FORESIGHT_URL）：本机缓存可读、缺缓存优雅返回空表]")
        fx15 = fx_dir(Path(__file__), "fixtures") / "skland-endfield-1015"
        sample_fs = json.loads((fx15 / "client-foresight.json").read_text(encoding="utf-8"))
        sd_hit = tmpdir("nt-state-hit-")
        (sd_hit / "needtable").mkdir(parents=True)
        (sd_hit / "needtable" / nt.FORESIGHT_LOCAL_FILE).write_text(
            json.dumps(sample_fs, ensure_ascii=False), encoding="utf-8")

        s_fs_hit = nt.RulesSource.__new__(nt.RulesSource)
        s_fs_hit.offline, s_fs_hit.save, s_fs_hit._memo, s_fs_hit.maaend_from = None, None, {}, {}
        s_fs_hit.maaend_dir, s_fs_hit.state_dir = d_assets, sd_hit
        loaded_fs = s_fs_hit.get_url("client-foresight", nt.FORESIGHT_URL, nt.trim_foresight)
        check("本地 state/needtable/ForesightCharGrowthTable.json 命中且完整保留预览条目",
              (bool(loaded_fs), "chr_0037_minghe" in loaded_fs, net_calls),
              (True, True, []))

        sd_empty = tmpdir("nt-state-empty-")
        s_fs_empty = nt.RulesSource.__new__(nt.RulesSource)
        s_fs_empty.offline, s_fs_empty.save, s_fs_empty._memo, s_fs_empty.maaend_from = None, None, {}, {}
        s_fs_empty.maaend_dir, s_fs_empty.state_dir = d_assets, sd_empty
        empty_fs = s_fs_empty.get_url("client-foresight", nt.FORESIGHT_URL, nt.trim_foresight)
        check("本地无预览表缓存时优雅返回 {}（0 外网，由上层按 unpublished 兜底）",
              (empty_fs, net_calls), ({}, []))

        print("\n[5. 硬护栏：显式传海外 GitHub/jsDelivr/gh-proxy URL 一律拒绝]")
        rejected = 0
        for bad in (
            "https://raw.githubusercontent.com/rmxlinux/EndfieldData/main/TableCfg/ForesightCharGrowthTable.json",
            "https://fastly.jsdelivr.net/gh/MaaEnd/MaaEnd@v2/assets/locales/interface/zh_cn.json",
            "https://cdn.jsdelivr.net/gh/MaaEnd/MaaEnd@v2/assets/locales/interface/zh_cn.json",
            "https://gh-proxy.com/https://raw.githubusercontent.com/a/b/c.json",
        ):
            try:
                s_fs_empty.get_url(f"bad-{rejected}", bad)
            except ValueError:
                rejected += 1
        check("4 类海外 URL 全部触发 ValueError 且全程 0 网络请求", (rejected, net_calls), (4, []))
    finally:
        nt.urllib.request.urlopen = real_urlopen


if __name__ == "__main__":
    sys.exit(run_parts([_part_needtable_local_and_no_github]))
