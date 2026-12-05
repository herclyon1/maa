"""The relay updates its own code at boot — domestic Tencent COS only.

Domestic game machine cannot reach GitHub/jsDelivr, so the dead 4-door overseas
fallback has been removed completely. Deploy writes `relay/latest.json` and
`relay/<version>/{manifest.json, bundle.zip}` to Tencent COS (`evidence.Cos`).

All or nothing: every changed file is extracted and verified against the
manifest (SHA-256 preferred, SHA-1 legacy), staged under `STAGING_DIR`, then
swapped in atomically (`_write_staged`); a failed swap rolls back and never
wipes a preserved rollback backup in `STAGING_DIR/.pruned`.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import zipfile
from io import BytesIO
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from ark_relay.core.config import SERVER_TZ, atomic_write_bytes, quarantine_corrupt_file
from ark_relay.core.statestore import StateCorruptError

log = logging.getLogger("ark.selfupdate")

MANIFEST = "manifest.json"
BUDGET_SECONDS = 240
COS_PREFIX = "relay"
COS_LATEST = "latest.json"
COS_BUNDLE = "bundle.zip"
COS_TIMEOUT = 20

# Sentinel returned when rolled-back-from.txt exists but cannot be read/parsed:
# blocks auto-update so the relay never reinstalls a rolled-back bad version.
_ROLLBACK_FLOOR_CORRUPT = -1


def _cos():
    """The evidence bucket's client, or None when COS is not configured on this machine."""
    from ark_relay.features import evidence  # noqa: PLC0415
    keys = [os.environ.get(k, "") for k in ("COS_SECRET_ID", "COS_SECRET_KEY", "COS_BUCKET", "COS_REGION")]
    if not all(keys):
        return None
    return evidence.Cos(*keys, prefix=COS_PREFIX)


def _cos_get(cos, key: str, timeout: int = COS_TIMEOUT) -> bytes | None:
    """One signed GET from Tencent COS. Non-404 HTTP errors log WARNING."""
    full = f"{cos.prefix}/{key}"
    url = f"https://{cos.host}/" + urllib.parse.quote(full, safe="/")
    try:
        req = urllib.request.Request(url, headers={"Authorization": cos.authorization("GET", full),
                                                   "User-Agent": "ark-relay"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            log.info("腾讯云更新包没有 %s（404）", key)
        else:
            log.debug("取不到腾讯云更新文件 %s（HTTP %s）", key, exc.code)
            log.warning("取不到腾讯云更新文件（状态码 %s）", exc.code)
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        log.debug("取不到腾讯云更新文件 %s: %s", key, exc)
        log.warning("取不到腾讯云更新文件", exc_info=True)
    except Exception as exc:  # noqa: BLE001
        log.debug("请求腾讯云更新文件 %s 失败: %s", key, exc)
        log.warning("请求腾讯云更新文件失败", exc_info=True)
    return None


def _cos_manifest(cos, local_ver: int) -> tuple[dict | None, int] | None:
    """What COS says about the latest deploy:
    * None: COS could not be used (missing, refused, dead link, malformed);
    * (None, N): COS answered and N is not newer than `local_ver`;
    * (manifest, N): N is newer and its manifest checked out.
    """
    data = _cos_get(cos, COS_LATEST)
    if data is None:
        return None
    try:
        parsed_latest = json.loads(data)
        ver = int(parsed_latest.get("version") or 0) if isinstance(parsed_latest, dict) else 0
        if ver <= 0:
            raise ValueError("missing version")
    except (ValueError, TypeError, AttributeError):
        log.warning("腾讯云上的最新版本号记录 latest.json 格式不对")
        return None
    if ver <= local_ver:
        return None, ver
    data = _cos_get(cos, f"{ver}/{MANIFEST}")
    if data is None:
        return None
    try:
        m = json.loads(data)
    except json.JSONDecodeError:
        log.warning("腾讯云上的更新清单 manifest.json 内容损坏，解析不出来")
        return None
    if not isinstance(m, dict) or not isinstance(m.get("files"), dict):
        log.warning("腾讯云上的更新清单 manifest.json 缺少文件表，本次不更新")
        return None
    if _manifest_version(m) != ver:
        log.warning("腾讯云上的 latest.json 说 v%s，清单里却是 v%s，不信它", ver, _manifest_version(m))
        return None
    return m, ver


def _cos_bundle(cos, ver: int, files: dict, wanted: list[str]) -> dict[str, bytes] | None:
    """Every wanted file out of one bundle.zip on COS, each verified against the manifest."""
    data = _cos_get(cos, f"{ver}/{COS_BUNDLE}", timeout=60)
    if data is None:
        return None
    out: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(BytesIO(data)) as z:
            names = set(z.namelist())
            for rel in wanted:
                if rel not in names:
                    log.warning("腾讯云更新包里缺少文件 %s", rel)
                    return None
                body = z.read(rel)
                if not _matches(body, files[rel]):
                    log.warning("腾讯云更新包里 %s 校验哈希不对", rel)
                    return None
                out[rel] = body
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        log.debug("腾讯云更新包 bundle.zip 读不了: %s", exc)
        log.warning("腾讯云更新压缩包读不了", exc_info=True)
        return None
    return out


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _matches(data: bytes, want) -> bool:
    """Does `data` hash to `want`? 64 hex = SHA-256, 40 hex = SHA-1."""
    if not isinstance(want, str):
        return False
    if len(want) == 64:
        return hashlib.sha256(data).hexdigest() == want
    if len(want) == 40:
        return _sha1(data) == want
    return False


_HEX = re.compile(r"[0-9a-f]+")


def _expected_hashes(manifest: dict) -> "dict | None":
    """The hash each file is checked against: `sha256` when present, else `files` (SHA-1)."""
    files = manifest["files"]
    s256 = manifest.get("sha256")
    if s256 is None:
        log.info("清单没有 SHA-256 表（旧格式），这一轮按 SHA-1 校验")
        return files
    if (not isinstance(s256, dict) or set(s256) != set(files)
            or not all(isinstance(h, str) and len(h) == 64 and _HEX.fullmatch(h) for h in s256.values())):
        log.warning("清单的 SHA-256 表和文件表对不上，这份清单不可信，本次不更新")
        return None
    return s256


def _swap_in(src: Path, dst: Path) -> None:
    """One staged file into place. Its own name so a test can make it fail."""
    os.replace(src, dst)


def _atomic_write(target: Path, data: bytes) -> None:
    """config.atomic_write_bytes. Its own name so a test can make it fail."""
    atomic_write_bytes(target, data)


def _safe_target(root: Path, rel: str) -> Path | None:
    """Resolve a manifest path inside `root`, or None if it escapes (absolute, `..`)."""
    if rel.startswith(("/", "\\")) or ".." in Path(rel).parts:
        return None
    target = (root / rel).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    return target


# ------------------------------------------------------------------ on-disk notes

def _stored_version(root: Path, key: str, *, strict: bool = False) -> int:
    """state versions.<key> as int; strict=True propagates StateCorruptError/OSError."""
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415
    try:
        raw = StateStore(root / "state").get("versions", key)
    except (StateCorruptError, OSError):
        if strict:
            raise
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("读取状态库版本号 versions.%s 失败", key)
        log.warning("读取状态库里的版本号失败", exc_info=True, extra=errwatch.no_hold())
        return 0
    try:
        return int(str(raw or 0).strip() or 0)
    except (TypeError, ValueError):
        from ark_relay.features import errwatch  # noqa: PLC0415
        log.debug("状态库版本号 versions.%s 格式不对（%r）", key, raw)
        log.warning("状态库里的版本号格式不对，暂按 0 处理", extra=errwatch.no_hold())
        return 0


def _applied_version(root: Path) -> int:
    """The code version this machine is running (state versions.code)."""
    return _stored_version(root, "code")


def _rollback_floor(root: Path) -> int:
    """The version a rollback moved away from (`state/rolled-back-from.txt`).

    Returns 0 when the file does not exist; returns `_ROLLBACK_FLOOR_CORRUPT` (-1)
    and logs ERROR when the file exists but cannot be read or parsed, so `check()`
    blocks auto-update instead of reinstalling a rolled-back bad version.
    """
    path = root / "state" / "rolled-back-from.txt"
    try:
        raw = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return 0
    except OSError:
        log.debug("回滚版本防线文件 %s 读不出来", path.name)
        log.error("回滚版本防线文件读不出来，暂停自动更新以免重新装回已回滚的坏版本", exc_info=True)
        return _ROLLBACK_FLOOR_CORRUPT
    if not raw:
        return 0
    try:
        val = int(raw)
        if val < 0:
            raise ValueError("negative version")
        return val
    except ValueError:
        log.debug("回滚版本防线文件 %s 内容损坏（%r）", path.name, raw[:40])
        log.error("回滚版本防线文件内容损坏，暂停自动更新以免重新装回已回滚的坏版本")
        return _ROLLBACK_FLOOR_CORRUPT


def _announced_version(root: Path) -> int:
    return _stored_version(root, "announced")


def _take_note(path: Path) -> dict | None:
    """Read a one-shot JSON note. Corrupt or non-dict files are quarantined to `.bad`
    with a WARNING instead of being silently deleted."""
    if not path.exists():
        return None
    try:
        note = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log.debug("读取更新记录文件 %s 失败或内容损坏", path.name)
        log.warning("读取更新记录文件失败或内容损坏，已隔离保留以便排查", exc_info=True)
        quarantine_corrupt_file(path)
        return None
    if not isinstance(note, dict):
        log.debug("更新记录文件 %s 顶层不是对象", path.name)
        log.warning("更新记录文件格式不对，已隔离保留以便排查")
        quarantine_corrupt_file(path)
        return None
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.debug("删不掉状态记录 %s", path.name)
        log.warning("删不掉更新状态记录，下次启动会再读一次", exc_info=True)
    return note


def _failure_path(root: Path) -> Path:
    return root / "state" / "update-failed.json"


def take_failure(root: Path) -> dict | None:
    """The pending "an update was available and did not land" note, cleared."""
    return _take_note(_failure_path(root))


def _record_failure(root: Path, reason: str, remote: int, local: int,
                    pending: list[str]) -> None:
    try:
        _atomic_write(_failure_path(root), json.dumps({
            "reason": reason, "remote": remote, "local": local,
            "files": pending[:12], "count": len(pending),
            "at": datetime.now(tz=SERVER_TZ).isoformat(),
        }, ensure_ascii=False).encode("utf-8"))
    except OSError:
        log.warning("记不下更新失败的原因", exc_info=True)


def _clear_failure(root: Path) -> None:
    try:
        _failure_path(root).unlink(missing_ok=True)
    except OSError:
        log.warning("删不掉旧的更新失败记录，下次启动可能再报一次", exc_info=True)


def _announce_path(root: Path) -> Path:
    return root / "state" / "update-announce.json"


def take_announcement(root: Path) -> dict | None:
    """The pending "code was updated" note, once, cleared."""
    return _take_note(_announce_path(root))


def pending_announcement(root: Path) -> dict | None:
    """What to tell the user about a code update, or None if nothing new."""
    note = take_announcement(root)
    current = _applied_version(root)
    announced = _announced_version(root)
    if note is None:
        if not current or current == announced:
            return None
        note = {"version": current, "previous": announced or None, "files": []}
    _remember_announced(root, current or int(note.get("version") or 0))
    return note


def _remember_announced(root: Path, version: int) -> None:
    if not version:
        return
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415
    try:
        StateStore(root / "state").set("versions", "announced", str(version))
    except (StateCorruptError, OSError):
        log.warning("记不住已通知的版本号，可能重复推送一次", exc_info=True)


def _record_announcement(root: Path, note: dict) -> None:
    try:
        _atomic_write(_announce_path(root),
                      json.dumps(note, ensure_ascii=False).encode("utf-8"))
    except OSError:
        log.warning("记不下更新通知，本次更新不会有推送", exc_info=True)


def _remember_version(root: Path, version: int) -> None:
    from ark_relay.core.statestore import StateStore  # noqa: PLC0415
    try:
        StateStore(root / "state").set("versions", "code", str(version))
    except (StateCorruptError, OSError):
        log.warning("记不住代码版本号，下次可能重复检查", exc_info=True)


def _manifest_version(manifest: dict) -> int:
    """The version the manifest claims; no such field, or a non-number, is 0."""
    try:
        return int(manifest.get("version") or 0)
    except (TypeError, ValueError):
        return 0


def _is_downgrade(remote_ver: int, local_ver: int) -> bool:
    """Whether the manifest just fetched is older than the version already applied here."""
    return bool(local_ver and remote_ver < local_ver)


_NEW_FILE_SUFFIXES = (".py", ".md", ".txt", ".json")
STAGING_DIR = ".selfupdate-staging"


def _may_create(rel: str) -> bool:
    return rel.endswith(_NEW_FILE_SUFFIXES)


def _wanted_files(root: Path, files: dict) -> list[str]:
    """The files this round intends to change, worked out before any download."""
    wanted: list[str] = []
    for rel, want in sorted(files.items()):
        target = _safe_target(root, rel)
        if target is None:
            continue
        if not target.exists():
            if _may_create(rel):
                wanted.append(rel)
            continue
        if not _matches(target.read_bytes(), want):
            wanted.append(rel)
    return wanted


def _stage_files(root: Path, files: dict, remote_ver: int, local_ver: int,
                 cos) -> tuple[list[tuple[str, Path, bytes]] | None, list[str]]:
    """Compute changed files in a single hash pass, download and verify them from COS bundle.

    Returns `(staged_batch_or_None, wanted_list)`.
    """
    plan: list[tuple[str, Path]] = []
    wanted: list[str] = []
    for rel, want in sorted(files.items()):
        target = _safe_target(root, rel)
        if target is None:
            log.warning("更新清单里的路径越界，已忽略: %s", rel)
            continue
        if not target.exists() and not _may_create(rel):
            log.warning("清单里有本机没有的新文件 %s，不是源码文件，整轮更新放弃"
                        "（这种文件只能由部署脚本送上来）", rel)
            _record_failure(root, f"{rel}：清单里的新文件不是源码文件，自更新不创建它。"
                            "请跑一次部署脚本补上",
                            remote_ver, local_ver, wanted + [rel])
            return None, wanted + [rel]
        if target.exists() and _matches(target.read_bytes(), want):
            continue
        if not target.exists():
            log.info("清单里的新文件 %s 本机没有，这轮一起创建", rel)
        plan.append((rel, target))
        wanted.append(rel)
    if not plan:
        return [], []

    bodies: dict[str, bytes] = {}
    if cos is not None and remote_ver:
        got = _cos_bundle(cos, remote_ver, files, wanted)
        if got is not None:
            log.info("从腾讯云更新包里取到 %d 个文件", len(got))
            bodies = got

    missing = [rel for rel, _ in plan if rel not in bodies]
    if missing:
        log.warning("腾讯云更新包里拿不到 %d 个文件（例如 %s），本次不更新",
                    len(missing), missing[0])
        _record_failure(root, "腾讯云桶上的更新包拿不到或校验不对（原因见日志），"
                        "本次不更新；下次开机会再试", remote_ver, local_ver, wanted)
        return None, wanted
    return [(rel, target, bodies[rel]) for rel, target in plan], wanted


PRUNED_DIR = ".pruned"
PRUNE_ROOT = "ark_relay"


def _unlisted(root: Path, listed) -> list[str]:
    """What sits under PRUNE_ROOT that the manifest does not list, topmost first."""
    keep = {rel for rel in listed if rel.startswith(PRUNE_ROOT + "/")}
    top = root / PRUNE_ROOT
    if not keep or not top.is_dir():
        return []
    keep_dirs = {PRUNE_ROOT}
    for rel in keep:
        parts = rel.split("/")[:-1]
        keep_dirs.update("/".join(parts[:n]) for n in range(1, len(parts) + 1))
    out: list[str] = []
    for folder, dirs, names in os.walk(top):
        here = Path(folder).relative_to(root).as_posix()
        for name in sorted(dirs):
            full = Path(folder) / name
            link = full.is_symlink() or getattr(full, "is_junction", lambda: False)()
            if name == "__pycache__" or link:
                dirs.remove(name)
            elif f"{here}/{name}" not in keep_dirs:
                dirs.remove(name)
                out.append(f"{here}/{name}/")
        out.extend(f"{here}/{name}" for name in sorted(names)
                   if f"{here}/{name}" not in keep and not name.endswith(".pyc"))
    return out


def _park(src: Path, dst: Path) -> None:
    """One unlisted file or directory out of the tree. Its own name so a test can make it fail."""
    os.replace(src, dst)


def _has_preserved_pruned(stage: Path) -> bool:
    pruned = stage / PRUNED_DIR
    if not pruned.is_dir():
        return False
    try:
        return any(pruned.iterdir())
    except OSError:
        return True


def _clean_stage(stage: Path) -> None:
    if not stage.exists():
        return
    try:
        shutil.rmtree(stage)
    except OSError:
        log.debug("清理自更新暂存目录 %s 失败", stage.name)
        log.info("清理自更新暂存目录失败", exc_info=True)


def _write_staged(root: Path, staged: list[tuple[str, Path, bytes]],
                  remote_ver: int, local_ver: int, wanted: list[str],
                  listed=None) -> "list[str] | None":
    """Put the staged content in place, all of it or none; what changed, or None.

    Refuses to overwrite if `STAGING_DIR/.pruned` holds preserved rollback backup
    from an earlier incomplete rollback.
    """
    stage = root / STAGING_DIR
    if _has_preserved_pruned(stage):
        log.error("暂存区 %s/%s 里还留着上次未恢复的旧文件备份，拒绝清空覆盖，暂停自动更新",
                  STAGING_DIR, PRUNED_DIR)
        _record_failure(root, "上次更新回滚时有旧文件备份留在暂存区未恢复，已暂停本次自动更新以防丢备份",
                        remote_ver, local_ver, wanted)
        return None
    _clean_stage(stage)
    originals: list["bytes | None"] = []
    try:
        for rel, target, data in staged:
            tmp = stage / rel
            tmp.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(tmp, data)
            if tmp.read_bytes() != data:
                raise OSError(f"{rel}: 暂存区里读回来的内容和下载的不一样")
            originals.append(target.read_bytes() if target.exists() else None)
    except OSError:
        log.exception("暂存这一轮的新文件失败，原文件一个都没动，本次不更新")
        _clean_stage(stage)
        _record_failure(root, "写入新代码失败（磁盘或权限），原文件一个都没动，本次不更新；下次开机会再试",
                        remote_ver, local_ver, wanted)
        return None

    done = 0
    doomed = _unlisted(root, listed) if listed else []
    parked: list[str] = []
    created_dirs: list[Path] = []
    try:
        for rel, target, _data in staged:
            # 记录本轮新建的父目录，回滚时可一并清净空目录
            cur = target.parent
            missing_chain: list[Path] = []
            while cur != root and not cur.exists():
                missing_chain.append(cur)
                cur = cur.parent
            target.parent.mkdir(parents=True, exist_ok=True)
            created_dirs.extend(missing_chain)
            _swap_in(stage / rel, target)
            done += 1
        for rel in doomed:
            hold = stage / PRUNED_DIR / rel.rstrip("/")
            hold.parent.mkdir(parents=True, exist_ok=True)
            _park(root / rel.rstrip("/"), hold)
            parked.append(rel)
    except OSError:
        if done < len(staged):
            rel = staged[done][0]
            what = f"换上新代码时 {rel} 失败"
            log.exception("把新文件 %s 换上去失败，已换上的 %d 个改回原样", rel, done)
        else:
            rel = doomed[len(parked)]
            what = f"新代码都换上了，清掉清单里已经没有的旧文件 {rel} 时失败"
            log.exception("清掉清单里已经没有的 %s 失败，已换上的 %d 个改回原样，"
                          "已挪走的 %d 处挪回去", rel, done, len(parked))
        put_back = []
        for back_rel in reversed(parked):
            try:
                os.replace(stage / PRUNED_DIR / back_rel.rstrip("/"), root / back_rel.rstrip("/"))
            except OSError:
                log.exception("把 %s 挪回原处也失败了", back_rel)
                put_back.append(back_rel)
        for (back_rel, target, _data), orig in zip(staged[:done], originals[:done], strict=True):
            try:
                if orig is None:
                    target.unlink(missing_ok=True)
                else:
                    _atomic_write(target, orig)
            except OSError:
                log.exception("把 %s 改回原样也失败了", back_rel)
                put_back.append(back_rel)
        for new_dir in sorted(set(created_dirs), key=lambda p: len(p.parts), reverse=True):
            try:
                new_dir.rmdir()
            except OSError:
                pass
        if not any(r in parked for r in put_back):
            _clean_stage(stage)    # else it still holds what could not go back
        _record_failure(root, (f"{what}（磁盘或权限，或文件被占用），"
                               + (f"{'、'.join(put_back)} 没能改回原样，机器上新旧代码混着"
                                  if put_back else "已换上的都改回了原样")
                               + "，本次不更新；下次开机会再试"),
                        remote_ver, local_ver, wanted)
        return None
    _clean_stage(stage)
    if parked:
        log.info("清单里已经没有的旧文件清掉 %d 处: %s", len(parked), "、".join(parked))
    return [rel for rel, _target, _data in staged] + parked


def _clear_pycache(root: Path) -> None:
    """Remove compiled bytecode under `root` so the restart cannot run stale .pyc files."""
    skipped: list[str] = []
    try:
        caches = list(root.rglob("__pycache__"))
    except OSError:
        log.info("扫描旧编译残留目录失败，跳过清理", exc_info=True)
        return
    for cache in caches:
        try:
            pycs = list(cache.glob("*.pyc"))
        except OSError:
            continue
        for pyc in pycs:
            try:
                pyc.unlink(missing_ok=True)
            except OSError:
                skipped.append(pyc.name)
    if skipped:
        log.info("有 %d 个旧编译缓存文件删不掉，跳过：%s",
                 len(skipped), "、".join(skipped[:5]))


def check(root: Path, base_url: str = "",
          budget_s: float = BUDGET_SECONDS) -> list[str]:
    """Fetch and apply any changed files from Tencent COS only.

    `base_url` and `budget_s` are kept for signature compatibility; overseas
    GitHub/jsDelivr fallback is permanently removed.
    """
    del base_url, budget_s
    floor = _rollback_floor(root)
    if floor == _ROLLBACK_FLOOR_CORRUPT:
        _record_failure(root, "回滚版本防线文件损坏或读不出来，已暂停自动更新以免装回坏版本",
                        0, 0, [])
        return []
    try:
        applied = _stored_version(root, "code", strict=True)
    except (StateCorruptError, OSError):
        log.error("状态库读不出当前代码版本号，暂停本次自动更新以免误判版本", exc_info=True)
        _record_failure(root, "状态库读不出当前代码版本号，已暂停本次自动更新", 0, floor, [])
        return []
    local_ver = max(applied, floor)

    cos = None
    try:
        cos = _cos()
    except Exception:
        log.warning("腾讯云存储客户端建不起来", exc_info=True)
    if cos is None:
        log.warning("自更新没有可用线路：腾讯云存储没配置好，本次不更新")
        _record_failure(root, "腾讯云桶没配置好，这次没法更新", 0, local_ver, [])
        return []

    found = _cos_manifest(cos, local_ver)
    if found is None:
        log.warning("腾讯云上拿不到最新一次部署清单，本次不更新，下次开机再试")
        _record_failure(root, "腾讯云桶上拿不到这次部署的清单（原因见日志），"
                        "本次不更新；下次开机会再试", 0, local_ver, [])
        return []
    manifest, cos_ver = found
    if manifest is None:
        log.info("腾讯云上最新一次部署是 v%s，本机 v%s，已是最新", cos_ver, local_ver)
        _clear_failure(root)    # up to date means nothing is outstanding
        return []
    log.info("腾讯云上有新版 v%s（本机 v%s）", cos_ver, local_ver)

    remote_ver = _manifest_version(manifest)
    files = _expected_hashes(manifest)
    if files is None:
        _record_failure(root, "这次部署的清单自相矛盾（SHA-256 表和文件表对不上），本次不更新",
                        remote_ver, local_ver, [])
        return []

    if _is_downgrade(remote_ver, local_ver):
        log.warning("拿到的清单更旧（v%s < 本机 v%s，0 表示没有版本号），本次不更新",
                    remote_ver, local_ver)
        return []

    staged, wanted = _stage_files(root, files, remote_ver, local_ver, cos)
    if staged is None:
        return []

    updated = _write_staged(root, staged, remote_ver, local_ver, wanted, listed=set(files))
    if updated is None:
        return []

    if updated:
        _clear_pycache(root)
        log.info("代码已更新 %d 个文件: %s", len(updated), "、".join(updated))
    if remote_ver:
        _remember_version(root, remote_ver)
    # 仅在整轮下载、替换与清理全部完成后才清除旧失败记录
    _clear_failure(root)
    if updated:
        _record_announcement(root, {
            "version": remote_ver, "previous": local_ver, "files": updated,
            "at": datetime.now(tz=SERVER_TZ).isoformat(),
        })
    return updated
