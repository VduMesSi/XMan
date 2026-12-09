from __future__ import annotations

import copy
import json
import os
import re
import secrets
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/v1/config-editor", tags=["config-editor"])


def _config_dir() -> Path:
    return Path(os.getenv("XMAN_CONFIG_DIR", "/opt/xray-manager/config")).resolve()


def _auth(authorization: str | None = Header(default=None)) -> None:
    expected = os.getenv("XMAN_API_TOKEN", "").strip()
    supplied = authorization or ""
    if not expected:
        raise HTTPException(status_code=503, detail="XMAN_API_TOKEN is not configured")
    if not supplied.startswith("Bearer ") or not secrets.compare_digest(supplied[7:], expected):
        raise HTTPException(status_code=401, detail="invalid bearer token")


def _key(value: str) -> str:
    key = value.strip().lower()
    if not re.fullmatch(r"(?:cf|g)[a-z0-9_-]*[a-z0-9]", key) and not re.fullmatch(r"(?:cf|g)", key):
        raise HTTPException(status_code=400, detail="配置名称必须以 cf 或 g 开头，且仅包含字母、数字、_、-")
    return key


def _config_files() -> list[tuple[str, Path]]:
    """Use the same case-insensitive filename rules as Dashboard discovery."""
    root = _config_dir()
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    if not root.is_dir():
        return found
    for path in sorted(root.iterdir(), key=lambda item: item.name.lower()):
        match = re.fullmatch(r"config_(.+)\.json", path.name, flags=re.IGNORECASE)
        if not match or not path.is_file():
            continue
        key = match.group(1).strip().lower()
        if not re.fullmatch(r"(?:cf|g)[a-z0-9_-]*[a-z0-9]|(?:cf|g)", key):
            continue
        if key in seen:
            continue
        resolved = path.resolve()
        if resolved.parent != root:
            raise HTTPException(status_code=400, detail=f"配置文件路径不能指向 config 目录之外：{path.name}")
        seen.add(key)
        found.append((key, resolved))
    return found


def _path(key: str) -> Path:
    """Resolve config names case-insensitively, preserving the actual on-disk filename."""
    root = _config_dir()
    normalized = _key(key)
    matches = [path for found_key, path in _config_files() if found_key == normalized]
    if matches:
        return matches[0]
    filename = {"cf12": "config_CF12.json", "cfu": "config_CFU.json"}.get(
        normalized, f"config_{normalized}.json"
    )
    target = (root / filename).resolve()
    if target.parent != root:
        raise HTTPException(status_code=400, detail="invalid config path")
    return target


def _source_file(section: str) -> Path | None:
    if section not in {"log", "dns", "inbounds", "routing"}:
        raise HTTPException(status_code=400, detail="不支持的 source 配置类型")
    root = _config_dir()
    candidate = root / "config-manager" / "source" / f"{section}.json"
    resolved = candidate.resolve()
    if resolved.is_file() and root in resolved.parents:
        return resolved
    return None


def _is_proxy(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    protocol = item.get("protocol")
    settings = item.get("settings")
    if not isinstance(settings, dict):
        return False
    return (protocol == "vless" and isinstance(settings.get("address"), str)) or (
        isinstance(settings.get("vnext"), list) and bool(settings["vnext"])
    )


def _split(config: dict[str, Any]) -> dict[str, Any]:
    outbounds = config.get("outbounds")
    if not isinstance(outbounds, list):
        raise HTTPException(status_code=400, detail="outbounds 必须是数组")
    proxies = [item for item in outbounds if _is_proxy(item)]
    if not proxies:
        raise HTTPException(status_code=400, detail="未找到支持的 VLESS/VMess 代理 outbound")
    return {
        "log": config.get("log", {}),
        "dns": config.get("dns", {}),
        "inbounds": config.get("inbounds", []),
        "routing": config.get("routing", {}),
        "proxy_template": copy.deepcopy(proxies[0]),
        "proxy_nodes": copy.deepcopy(proxies),
        "other_outbounds": [copy.deepcopy(item) for item in outbounds if not _is_proxy(item)],
        "proxy_count": len(proxies),
        "other_root": {key: copy.deepcopy(value) for key, value in config.items()
                       if key not in {"log", "dns", "inbounds", "routing", "outbounds"}},
    }


def _sync_shared_proxy_fields(source: dict[str, Any], target: dict[str, Any]) -> None:
    """Apply Config Manager's shared VLESS/transport fields while retaining node-specific values."""
    target["protocol"] = source.get("protocol", target.get("protocol"))

    source_settings = source.get("settings")
    target_settings = target.setdefault("settings", {})
    if isinstance(source_settings, dict) and isinstance(target_settings, dict):
        source_is_vnext = isinstance(source_settings.get("vnext"), list) and bool(source_settings["vnext"])
        target_is_vnext = isinstance(target_settings.get("vnext"), list) and bool(target_settings["vnext"])
        source_user = (
            (source_settings["vnext"][0].get("users") or [{}])[0]
            if source_is_vnext and isinstance(source_settings["vnext"][0], dict)
            else source_settings
        )
        target_users = (
            [user for server in target_settings["vnext"] if isinstance(server, dict)
             for user in (server.get("users") or []) if isinstance(user, dict)]
            if target_is_vnext else [target_settings]
        )
        if isinstance(source_user, dict):
            for user in target_users:
                for field in ("id", "encryption", "flow"):
                    if field in source_user:
                        user[field] = copy.deepcopy(source_user[field])
                    else:
                        user.pop(field, None)

    source_stream = source.get("streamSettings")
    if not isinstance(source_stream, dict):
        return
    target_stream = target.setdefault("streamSettings", {})
    if not isinstance(target_stream, dict):
        target_stream = {}
        target["streamSettings"] = target_stream

    for field in ("network", "security"):
        if field in source_stream:
            target_stream[field] = copy.deepcopy(source_stream[field])
        else:
            target_stream.pop(field, None)

    for section in ("tlsSettings", "realitySettings"):
        source_section = source_stream.get(section)
        target_section = target_stream.get(section)
        if isinstance(source_section, dict):
            if not isinstance(target_section, dict):
                target_section = {}
                target_stream[section] = target_section
            if "serverName" in source_section:
                target_section["serverName"] = copy.deepcopy(source_section["serverName"])
            else:
                target_section.pop("serverName", None)
        elif isinstance(target_section, dict):
            target_section.pop("serverName", None)

    source_ws = source_stream.get("wsSettings")
    target_ws = target_stream.get("wsSettings")
    if isinstance(source_ws, dict):
        if not isinstance(target_ws, dict):
            target_ws = {}
            target_stream["wsSettings"] = target_ws
        if "path" in source_ws:
            target_ws["path"] = copy.deepcopy(source_ws["path"])
        else:
            target_ws.pop("path", None)
        server_name = None
        for section in ("tlsSettings", "realitySettings"):
            settings = source_stream.get(section)
            if isinstance(settings, dict) and settings.get("serverName"):
                server_name = settings["serverName"]
                break
        if server_name:
            target_ws["host"] = copy.deepcopy(server_name)
        else:
            target_ws.pop("host", None)
    elif isinstance(target_ws, dict):
        target_stream.pop("wsSettings", None)

    source_xhttp = source_stream.get("xhttpSettings")
    target_xhttp = target_stream.get("xhttpSettings")
    if isinstance(source_xhttp, dict):
        if not isinstance(target_xhttp, dict):
            target_xhttp = {}
            target_stream["xhttpSettings"] = target_xhttp
        for field in ("path", "host", "mode", "extra"):
            if field in source_xhttp:
                target_xhttp[field] = copy.deepcopy(source_xhttp[field])
            else:
                target_xhttp.pop(field, None)
    elif isinstance(target_xhttp, dict):
        target_stream.pop("xhttpSettings", None)


def _build(payload: dict[str, Any]) -> dict[str, Any]:
    key = _key(str(payload.get("key", "")))
    other_root = payload.get("other_root", {})
    if not isinstance(other_root, dict):
        raise HTTPException(status_code=400, detail="other_root 必须是 JSON 对象")
    config: dict[str, Any] = copy.deepcopy(other_root)
    for field in ("log", "dns", "inbounds", "routing"):
        value = payload.get(field)
        if field == "inbounds" and not isinstance(value, list):
            raise HTTPException(status_code=400, detail=f"{field} 必须是 JSON 数组")
        if field != "inbounds" and not isinstance(value, dict):
            raise HTTPException(status_code=400, detail=f"{field} 必须是 JSON 对象")
        config[field] = copy.deepcopy(value)
    template = payload.get("proxy_template")
    if not _is_proxy(template):
        raise HTTPException(status_code=400, detail="代理模板不是受支持的 VLESS/VMess outbound")
    others = payload.get("other_outbounds", [])
    if not isinstance(others, list) or any(not isinstance(x, dict) for x in others):
        raise HTTPException(status_code=400, detail="other_outbounds 必须是对象数组")
    # WS Host is intentionally canonicalized from TLS/Reality serverName,
    # including the first node which is copied directly from the editable template.
    template_stream = template.get("streamSettings")
    if isinstance(template_stream, dict):
        template_ws = template_stream.get("wsSettings")
        if isinstance(template_ws, dict):
            server_name = None
            for section in ("tlsSettings", "realitySettings"):
                section_settings = template_stream.get(section)
                if isinstance(section_settings, dict) and section_settings.get("serverName"):
                    server_name = section_settings["serverName"]
                    break
            if server_name:
                template_ws["host"] = copy.deepcopy(server_name)
            else:
                template_ws.pop("host", None)

    original_tag = template.get("tag")
    if not isinstance(original_tag, str) or not original_tag:
        raise HTTPException(status_code=400, detail="代理模板必须包含 tag")
    # Preserve independently configured node parameters when all six are supplied.
    supplied_nodes = payload.get("proxy_nodes")
    if supplied_nodes is not None:
        if (not isinstance(supplied_nodes, list) or len(supplied_nodes) != 6
                or any(not _is_proxy(node) for node in supplied_nodes)):
            raise HTTPException(status_code=400, detail="proxy_nodes 必须是包含六个有效代理 outbound 的数组")
        source_nodes = copy.deepcopy(supplied_nodes)
    else:
        source_nodes = [copy.deepcopy(template) for _ in range(6)]

    if key == "cf12":
        node_tags = [
            *(f"cf12-cf1-{index}" for index in range(1, 4)),
            *(f"cf12-cf2-{index}" for index in range(1, 4)),
        ]
    elif key == "cfu":
        node_tags = [
            "cfu-5x-1", "cfu-5x-2",
            "cfu-6x-1", "cfu-6x-2",
            "cfu-7x-1", "cfu-7x-2",
        ]
    else:
        node_tags = [f"proxy-{index}" for index in range(1, 7)]

    nodes = []
    for index, (node, tag) in enumerate(zip(source_nodes, node_tags)):
        if index == 0:
            # The editable template is authoritative for shared fields on the first node too.
            # Keep its node-specific address/port as the first node's own connection parameters.
            node = copy.deepcopy(template)
        else:
            _sync_shared_proxy_fields(template, node)
        node["tag"] = tag
        nodes.append(node)
    tags = [x.get("tag") for x in others if isinstance(x.get("tag"), str)]
    generated_tags = [x["tag"] for x in nodes]
    if len(set(generated_tags + tags)) != len(generated_tags + tags):
        raise HTTPException(status_code=400, detail="生成的六组代理 tag 与其他 outbound tag 冲突")
    config["outbounds"] = nodes + copy.deepcopy(others)
    return config

class SaveBody(BaseModel):
    key: str
    log: dict[str, Any]
    dns: dict[str, Any]
    inbounds: list[Any]
    routing: dict[str, Any]
    proxy_template: dict[str, Any]
    proxy_nodes: list[dict[str, Any]] | None = None
    other_outbounds: list[dict[str, Any]] = Field(default_factory=list)
    other_root: dict[str, Any] = Field(default_factory=dict)


class SaveAsBody(SaveBody):
    overwrite: bool = False


@router.get("/source", dependencies=[Depends(_auth)])
async def load_source_defaults() -> dict[str, Any]:
    """Read shared source JSON files independently so one bad file does not block the others."""
    values: dict[str, Any] = {}
    found: list[str] = []
    errors: dict[str, str] = {}
    for section in ("log", "dns", "inbounds", "routing"):
        path = _source_file(section)
        if path is None:
            errors[section] = f"{section}.json 不存在（应放在 config/config-manager/source/）"
            continue
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if section == "inbounds":
                if isinstance(value, dict) and set(value) == {"inbounds"} and isinstance(value["inbounds"], list):
                    value = value["inbounds"]
                if not isinstance(value, list):
                    raise ValueError("顶层应为数组，或仅包含 inbounds 数组的 JSON 对象")
            elif not isinstance(value, dict):
                raise ValueError("顶层必须是 JSON 对象")
            values[section] = value
            found.append(str(path.relative_to(_config_dir())))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            errors[section] = f"{section}.json 读取错误：{exc}"
    return {"source": values, "files": found, "errors": errors}


@router.put("/source/{section}", dependencies=[Depends(_auth)])
async def save_source(section: str, payload: dict[str, Any]) -> dict[str, Any]:
    if section not in {"log", "dns", "inbounds", "routing"}:
        raise HTTPException(status_code=400, detail="不支持的 source 配置类型")
    value = payload.get("value")
    if section == "inbounds":
        if not isinstance(value, list):
            raise HTTPException(status_code=400, detail="inbounds 必须是 JSON 数组")
    elif not isinstance(value, dict):
        raise HTTPException(status_code=400, detail=f"{section} 必须是 JSON 对象")

    source_path = _source_file(section)
    if source_path is None:
        raise HTTPException(status_code=404, detail=f"{section}.json 不存在，无法保存")

    root = _config_dir()
    config_updates: list[tuple[Path, dict[str, Any]]] = []
    for _, resolved in _config_files():
        config_path = resolved
        try:
            config = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail=f"配置文件 {resolved.name} 读取失败，未执行任何更新：{exc}") from exc
        if not isinstance(config, dict):
            raise HTTPException(status_code=400, detail=f"配置文件 {resolved.name} 根节点不是 JSON 对象，未执行任何更新")
        config[section] = copy.deepcopy(value)
        config_updates.append((resolved, config))

    source_output = value
    if section == "inbounds":
        try:
            current_source = json.loads(source_path.read_text(encoding="utf-8"))
            if isinstance(current_source, dict) and set(current_source) == {"inbounds"}:
                source_output = {"inbounds": value}
        except (OSError, json.JSONDecodeError):
            pass

    backup_root = (root / "config-manager").resolve()
    if backup_root.parent != root:
        raise HTTPException(status_code=400, detail="invalid backup directory")
    backup_dir = (backup_root / "backup").resolve()
    if backup_dir.parent != backup_root:
        raise HTTPException(status_code=400, detail="invalid backup directory")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")

    staged: list[tuple[Path, Path]] = []
    backups: dict[Path, Path] = {}
    replaced: list[Path] = []
    try:
        targets = [(source_path, source_output)] + [(path, config) for path, config in config_updates]
        for target, output in targets:
            fd, tmp = tempfile.mkstemp(prefix=f".{target.stem}-", suffix=".json", dir=target.parent)
            temp_path = Path(tmp)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(output, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            staged.append((target, temp_path))

        for target, _ in staged:
            backup_name = (
                f"source-{section}.{stamp}.json" if target == source_path
                else f"{target.stem}.{stamp}.json"
            )
            backup_path = backup_dir / backup_name
            shutil.copy2(target, backup_path)
            backups[target] = backup_path

        for target, temp_path in staged:
            os.replace(temp_path, target)
            replaced.append(target)
    except Exception as exc:
        for target in reversed(replaced):
            backup_path = backups.get(target)
            if backup_path and backup_path.exists():
                try:
                    shutil.copy2(backup_path, target)
                except OSError:
                    pass
        raise HTTPException(status_code=500, detail=f"公共 JSON 更新失败，已尝试回滚：{exc}") from exc
    finally:
        for _, temp_path in staged:
            temp_path.unlink(missing_ok=True)

    return {
        "ok": True,
        "section": section,
        "updated_configs": len(config_updates),
        "files": [path.name for path, _ in config_updates],
        "backup_dir": str(backup_dir.relative_to(root)),
    }


@router.post("/merge-cloudflare", dependencies=[Depends(_auth)])
async def merge_cloudflare_configs(payload: dict[str, Any]) -> dict[str, Any]:
    """Create CF12/CFU templates from legacy configs without discarding node-specific settings."""
    target_key = str(payload.get("target", "")).strip().lower()
    plans = {
        "cf12": [("cf1", 3, "cf12-cf1-"), ("cf2", 3, "cf12-cf2-")],
        "cfu": [("cf5x", 2, "cfu-5x-"), ("cf6x", 2, "cfu-6x-"), ("cf7x", 2, "cfu-7x-")],
    }
    if target_key not in plans:
        raise HTTPException(status_code=400, detail="target 仅支持 cf12 或 cfu")
    target = _path(target_key)
    if target.exists():
        raise HTTPException(status_code=409, detail=f"{target.name} 已存在；请先备份或在 Config Manager 中另行处理")
    files = {key: path for key, path in _config_files()}
    merged: dict[str, Any] | None = None
    nodes: list[dict[str, Any]] = []
    other_by_tag: dict[str, dict[str, Any]] = {}
    legacy_proxy_tags: set[str] = set()
    for source_key, count, prefix in plans[target_key]:
        source_path = files.get(source_key)
        if source_path is None:
            raise HTTPException(status_code=404, detail=f"缺少旧配置 config_{source_key.upper()}.json")
        try:
            source = json.loads(source_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail=f"{source_path.name} 读取失败：{exc}") from exc
        if not isinstance(source, dict):
            raise HTTPException(status_code=400, detail=f"{source_path.name} 根节点必须是 JSON 对象")
        if merged is None:
            merged = copy.deepcopy(source)
        source_outbounds = source.get("outbounds")
        if not isinstance(source_outbounds, list):
            raise HTTPException(status_code=400, detail=f"{source_path.name} outbounds 必须是数组")
        proxy_nodes = [copy.deepcopy(item) for item in source_outbounds if _is_proxy(item)]
        if len(proxy_nodes) < count:
            raise HTTPException(status_code=400, detail=f"{source_path.name} 只有 {len(proxy_nodes)} 个代理节点，需要至少 {count} 个")
        for index, node in enumerate(proxy_nodes[:count], 1):
            node["tag"] = f"{prefix}{index}"
            nodes.append(node)
        for item in source_outbounds:
            if isinstance(item, dict) and not _is_proxy(item):
                tag = item.get("tag")
                if isinstance(tag, str):
                    other_by_tag.setdefault(tag, copy.deepcopy(item))
    assert merged is not None
    # Shared Source JSON is authoritative when present; otherwise keep the first source's common sections.
    for section in ("log", "dns", "inbounds", "routing"):
        source_path = _source_file(section)
        if source_path is not None:
            try:
                value = json.loads(source_path.read_text(encoding="utf-8"))
                if section == "inbounds" and isinstance(value, dict) and set(value) == {"inbounds"}:
                    value = value["inbounds"]
                if (section == "inbounds" and isinstance(value, list)) or (
                    section != "inbounds" and isinstance(value, dict)
                ):
                    merged[section] = value
            except (OSError, json.JSONDecodeError):
                raise HTTPException(status_code=400, detail=f"公共 {section}.json 无法读取")
    routing = merged.setdefault("routing", {})
    if not isinstance(routing, dict):
        raise HTTPException(status_code=400, detail="routing 必须是 JSON 对象")
    balancer_tag = f"{target_key}-balancer"
    selector = [f"{target_key}-"]
    balancers = routing.setdefault("balancers", [])
    if not isinstance(balancers, list):
        raise HTTPException(status_code=400, detail="routing.balancers 必须是数组")
    balancers = [item for item in balancers if not (isinstance(item, dict) and item.get("tag") == balancer_tag)]
    balancers.append({"tag": balancer_tag, "selector": selector, "strategy": {"type": "roundRobin"}})
    routing["balancers"] = balancers
    rules = routing.setdefault("rules", [])
    if not isinstance(rules, list):
        raise HTTPException(status_code=400, detail="routing.rules 必须是数组")
    rewritten = False
    for rule in rules:
        if isinstance(rule, dict):
            route_target = rule.get("outboundTag")
            if isinstance(route_target, str) and (route_target in legacy_proxy_tags or route_target.startswith("proxy-")):
                rule.pop("outboundTag", None)
                rule["balancerTag"] = balancer_tag
                rewritten = True
    if not rewritten:
        rules.append({"type": "field", "network": "tcp,udp", "balancerTag": balancer_tag})
    merged["outbounds"] = nodes + list(other_by_tag.values())
    fd, temp_name = tempfile.mkstemp(prefix=".merge-", suffix=".json", dir=_config_dir())
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(merged, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    finally:
        Path(temp_name).unlink(missing_ok=True)
    return {"ok": True, "key": target_key, "filename": target.name,
            "proxy_count": len(nodes), "node_tags": [node["tag"] for node in nodes],
            "sources": [key for key, _, _ in plans[target_key]]}


@router.get("/files", dependencies=[Depends(_auth)])
async def list_files() -> dict[str, Any]:
    root = _config_dir()
    files = [{"key": key, "filename": path.name} for key, path in _config_files()]
    return {"files": files}


@router.get("/files/{key}", dependencies=[Depends(_auth)])
async def load_file(key: str) -> dict[str, Any]:
    path = _path(key)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="配置文件不存在")
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"配置读取失败：{exc}") from exc
    if not isinstance(config, dict):
        raise HTTPException(status_code=400, detail="配置根节点必须是 JSON 对象")
    return {"key": _key(key), **_split(config)}


def _save(body: SaveBody, allow_overwrite: bool) -> dict[str, Any]:
    key = _key(body.key)
    target = _path(key)
    root = _config_dir()
    root.mkdir(parents=True, exist_ok=True)
    if target.exists() and not allow_overwrite:
        raise HTTPException(status_code=409, detail="目标配置已存在；确认覆盖后重试")
    config = _build(body.model_dump())
    backup_root = (root / "config-manager").resolve()
    if backup_root.parent != root:
        raise HTTPException(status_code=400, detail="invalid backup directory")
    backup_dir = (backup_root / "backup").resolve()
    if backup_dir.parent != backup_root:
        raise HTTPException(status_code=400, detail="invalid backup directory")
    if target.exists():
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        shutil.copy2(target, backup_dir / f"{target.stem}.{stamp}.json")
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(config, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return {"ok": True, "key": key, "filename": target.name, "proxy_count": 6}


@router.put("/files/{key}", dependencies=[Depends(_auth)])
async def save_file(key: str, body: SaveBody) -> dict[str, Any]:
    if _key(key) != _key(body.key):
        raise HTTPException(status_code=400, detail="URL 配置名与请求配置名不一致")
    return _save(body, allow_overwrite=True)


@router.post("/files", dependencies=[Depends(_auth)])
async def save_as(body: SaveAsBody) -> dict[str, Any]:
    return _save(body, allow_overwrite=body.overwrite)
