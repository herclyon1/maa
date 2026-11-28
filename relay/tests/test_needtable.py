"""终末地需求表（needtable.py）去海外源专项单测：
- 本机 <maaend_dir>/assets/locales/interface/zh_cn.json 与平铺目录直读（0 外网）；
- get_maaend() 本机目录缺失时直接报错而非静默爬 GitHub；
- 第 3 顺位超前预览（FORESIGHT_URL）优先读本机缓存、无缓存优雅兜底（零海外请求、不炸表）；
- 运行期硬护栏严拒 GitHub / jsDelivr / gh-proxy 域名，同时保留原有函数签名与国内源可用性。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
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

        print("\n[5. 硬护栏：显式传海外 GitHub/Pages/jsDelivr/各类代理 URL 一律拒绝且纯中文]")
        from ark_relay.core import texts as _texts  # noqa: PLC0415
        bad_urls = (
            "https://raw.githubusercontent.com/rmxlinux/EndfieldData/main/TableCfg/ForesightCharGrowthTable.json",
            "https://fastly.jsdelivr.net/gh/MaaEnd/MaaEnd@v2/assets/locales/interface/zh_cn.json",
            "https://cdn.jsdelivr.net/gh/MaaEnd/MaaEnd@v2/assets/locales/interface/zh_cn.json",
            "https://gh-proxy.com/https://raw.githubusercontent.com/a/b/c.json",
            "https://kengxxiao.github.io/ArknightsGameData/a.json",
            "https://mirror.ghproxy.com/https://raw.githubusercontent.com/a/b.json",
            "https://ghfast.top/https://raw.githubusercontent.com/a/b.json",
            "https://ghp.ci/https://raw.githubusercontent.com/a/b.json",
            "https://gh-proxy.org/https://raw.githubusercontent.com/a/b.json",
            "https://sub.myghproxy.xyz/a.json",
            "https://github.moeyy.xyz/https://raw.githubusercontent.com/x/y.json",
            "https://raw.kkgithub.com/x/y/main/a.json",
            "https://raw.gitmirror.com/x/y/main/a.json",
            "https://gh.llkk.cc/https://raw.githubusercontent.com/x/y.json",
            "https://ghgo.xyz/https://raw.githubusercontent.com/x/y.json",
            "https://cdn.statically.io/gh/x/y/main/a.json",
            "https://jsdelivr.b-cdn.net/gh/x/y/a.json",
            "https://cdn.jsdmirror.com/gh/x/y/a.json",
            "https://ark.yituliu.cn@ghfast.top/a.json",
            "https://raw。githubusercontent。com/a/b.json",
        )
        rejected = 0
        plain_errs = []
        for bad in bad_urls:
            try:
                s_fs_empty.get_url(f"bad-{rejected}", bad)
            except nt.ForbiddenOverseasError as exc:
                rejected += 1
                plain_errs.extend(_texts.plain(str(exc)))
        check("20 类海外/未知代理/伪装 URL 全部触发 ForbiddenOverseasError、纯中文报错且 0 外网请求",
              (rejected, plain_errs, net_calls), (len(bad_urls), [], []))
        check("严格国内白名单：官方国内域与本机回环放行，未知外部域/海外 COS/畸形主机默认拒绝",
              ([nt.is_allowed_domestic_url(u) for u in (
                  "https://ark.yituliu.cn/assets/main.js",
                  "https://zonai.skland.com/web/v1/wiki/item/catalog",
                  "https://media-cdn-mingchao.kurogame.com/a.png",
                  "https://prts.wiki/api.php",
                  "https://fp-it.portal101.cn/deviceprofile/v4",
                  "https://b-1250000000.cos.ap-shanghai.myqcloud.com/a.json",
                  "https://b-1250000000.cos.ap-guangzhou.myqcloud.com/a.json",
                  "http://127.0.0.1:8080/ok",
              )],
               [nt._is_forbidden_overseas(u) for u in (
                   "https://notgithub.com/a.json",
                   "https://github.com.cn/a.json",
                   "https://github.moeyy.xyz/a.json",
                   "ftp://ark.yituliu.cn/a.json",
                   "https://x-125.cos.na-siliconvalley.myqcloud.com/a.json",
                   "https://anyone-1250000000.cos.ap-singapore.myqcloud.com/a.json",
                   "https://x-125.cos.ap-hongkong.myqcloud.com/a.json",
                   "https://evil.myqcloud.com/a.json",
                   r"https://evil.com\.yituliu.cn/x",
                   "https://evil.com%2f.yituliu.cn/x",
                   "https://evil.com%5c.yituliu.cn/x",
               )]),
              ([True] * 8, [True] * 11))
    finally:
        nt.urllib.request.urlopen = real_urlopen


def _part_needtable_redirect_guard():
    """硬伤 1 回归：HTTP 301/302/303/307/308 跳转目标命中海外域名一律拦截，零 CONNECT 落到外网代理。"""
    from ark_relay.features import needtable as nt  # noqa: PLC0415

    print("[6. HTTP 301/302/303/307/308 重定向防穿透护栏（含多跳与合法国内跳转）]")
    proxy_connects: list[str] = []
    routes: dict[str, tuple[int, str, bytes]] = {
        "/r301": (301, "https://raw.githubusercontent.com/x/y/main/a.json", b""),
        "/r302": (302, "https://cdn.jsdelivr.net/gh/a/b/c.json", b""),
        "/r303": (303, "https://gh-proxy.com/https://github.com/a/b.json", b""),
        "/r307": (307, "//RAW.GitHubUserContent.com/a/b.json", b""),
        "/r308": (308, "https://github.com:443/a/b.json", b""),
        "/rcos_us": (302, "https://x-125.cos.na-siliconvalley.myqcloud.com/a.json", b""),
        "/rcos_sg": (307, "https://anyone-1250000000.cos.ap-singapore.myqcloud.com/a.json", b""),
        "/rmal_bs": (302, r"https://evil.com\.yituliu.cn/x", b""),
        "/rmal_pct": (302, "https://evil.com%2f.yituliu.cn/x", b""),
        "/hop1": (302, "/r302", b""),
        "/bad_utf8": (200, "", b"\xff\xfe\x80\x81bad"),
        "/ok_redir": (302, "/ok_final", b""),
        "/ok_final": (200, "", b'{"ok": true}'),
    }

    class _RedirHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            code, loc, body = routes.get(self.path, (404, "", b""))
            self.send_response(code)
            if loc:
                self.send_header("Location", loc)
            if body:
                self.send_header("Content-Type", "application/json")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *a):
            pass

    class _ProxyTrap(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            proxy_connects.append(self.path)
            self.send_response(403)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _RedirHandler)
    prx = HTTPServer(("127.0.0.1", 0), _ProxyTrap)
    for s in (srv, prx):
        threading.Thread(target=s.serve_forever, daemon=True).start()

    env_keys = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
    saved_env = {k: os.environ.get(k) for k in env_keys}
    try:
        os.environ["HTTPS_PROXY"] = os.environ["https_proxy"] = f"http://127.0.0.1:{prx.server_port}"
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
        urllib.request.install_opener(urllib.request.build_opener())

        src = nt.RulesSource.__new__(nt.RulesSource)
        src.offline, src.save, src._memo, src.maaend_from = None, None, {}, {}
        src.maaend_dir, src.state_dir = None, None

        blocked = []
        block_paths = ("/r301", "/r302", "/r303", "/r307", "/r308", "/rcos_us", "/rcos_sg", "/rmal_bs", "/rmal_pct", "/hop1")
        for path in block_paths:
            try:
                src.get_url(f"redir-{path}", f"http://127.0.0.1:{srv.server_port}{path}")
            except nt.ForbiddenOverseasError:
                blocked.append(path)
        check("301/302/303/307/308 及海外 COS/畸形主机/两跳重定向全部被拦截且 0 次代理 CONNECT",
              (blocked, proxy_connects),
              (list(block_paths), []))

        # 非 UTF-8 响应正文抛出纯中文异常（texts.plain() == []）
        from ark_relay.core import texts as _texts  # noqa: PLC0415

        real_sleep = nt.time.sleep
        nt.time.sleep = lambda _s: None
        bad_utf8_err = ""
        try:
            src.get_url("bad-utf8", f"http://127.0.0.1:{srv.server_port}/bad_utf8")
        except ValueError as exc:
            bad_utf8_err = str(exc)
        finally:
            nt.time.sleep = real_sleep
        check("非 UTF-8 响应正文抛出纯中文异常且通过人话门禁",
              (bool(bad_utf8_err), _texts.plain(bad_utf8_err)),
              (True, []))

        ok_data = src.get_url("redir-ok", f"http://127.0.0.1:{srv.server_port}/ok_redir")
        check("合法本地/国内 302 重定向照常通过", ok_data, {"ok": True})
    finally:
        srv.shutdown()
        prx.shutdown()
        srv.server_close()
        prx.server_close()
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


if __name__ == "__main__":
    sys.exit(run_parts([_part_needtable_local_and_no_github, _part_needtable_redirect_guard]))
