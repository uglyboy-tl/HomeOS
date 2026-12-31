"""米家：设备表（config/mijia.yaml）+ 读值、写开关、播报。

调用方在线程池里（routes 是 sync def），别改成 async；`_device_lock` 按 did 串行。"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial
from pathlib import Path
from typing import Any

import yaml

from .. import config
from ..lib import health

mijiaAPI: Any
mijiaDevice: Any
_IMPORT_ERROR: Exception | None
try:
    from mijiaAPI import mijiaAPI as _mijiaAPI
    from mijiaAPI import mijiaDevice as _mijiaDevice
except Exception as e:  # noqa: BLE001 — 没装、装坏了：只有米家页不可用
    mijiaAPI = mijiaDevice = None
    _IMPORT_ERROR = e
else:
    mijiaAPI, mijiaDevice = _mijiaAPI, _mijiaDevice
    _IMPORT_ERROR = None

# 缓存时长（秒）。温湿度、烟感变化慢 + 烟感是 BLE 设备，少读省电
SWITCH_TTL = 3
SENSOR_TTL = 300
SMOKE_TTL = 900
# 烟感 status：规格里 1=Busy 2=Fault，但实测 mcn02 常态就是 1（待机），按 2 才算故障
SMOKE_FAULT = 2

CACHE_FILE = config.DATA_DIR / "mijia" / "state.json"
CACHE_VERSION = 2  # 缓存值的形状变了就加一，旧文件自动作废

_cache_lock = threading.Lock()
_client_lock = threading.Lock()
_device_locks: dict[str, threading.RLock] = {}
_disk: dict = {}
_dirty = False  # 缓存有新增才落盘，别每个请求都重写文件
_api: Any = None
_devices: dict = {}


class MijiaError(RuntimeError):
    """米家这一层不可用：没登录、装不上 mijiaAPI、设备表写错、云接口一直失败。"""


class UnknownDevice(LookupError):
    """请求里给的设备 id 不在设备表里。"""


# 顶层 `tts` 指播报音箱；没有 kind 的是开关，th/smoke 是传感器
KIND_PROPS = {"th": ("temperature", "humidity"), "smoke": ("status", "battery")}
SEP = "/"  # 房间/设备 拼 id 用，所以名字里不能有它

_table_cache: tuple[tuple[Path, int], dict] | None = None


class TableError(MijiaError, ValueError):
    """设备表写错了。消息里带确切位置，照着改 YAML 就行。"""


def _str(obj: dict, key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TableError(f"{where} 的 {key} 必须是非空字符串")
    return value.strip()


def _name(raw, where: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise TableError(f"{where} 必须是非空名字")
    name = raw.strip()
    if SEP in name:
        raise TableError(f"{where} 不能含 {SEP!r}")
    return name


def _device(name: str, raw, where: str) -> dict:
    """一台设备：有 kind 是传感器，没有是开关。"""
    if not isinstance(raw, dict):
        raise TableError(f"{where} 必须是对象")
    did = _str(raw, "did", where)
    if "kind" not in raw:
        return {
            "id": name,
            "label": name,
            "did": did,
            "prop": _str(raw, "prop", where),
        }
    kind = _str(raw, "kind", where)
    if kind not in KIND_PROPS:
        raise TableError(f"{where} 的 kind 只能是 {'/'.join(KIND_PROPS)}")
    props = raw.get("props")
    if not isinstance(props, dict):
        raise TableError(f"{where} 缺 props")
    return {
        "id": name,
        "label": name,
        "kind": kind,
        "did": did,
        "props": {key: _str(props, key, f"{where}.props") for key in KIND_PROPS[kind]},
    }


def _tts(doc) -> dict | None:
    """播报音箱：只有 did，动作与参数是代码的事。不写就代表没有播报能力。"""
    raw = doc.get("tts")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise TableError('顶层 tts 必须是对象，如 tts: { did: "380188346" }')
    return {"did": _str(raw, "did", "tts")}


def _parse(doc) -> dict:
    rooms_raw = doc.get("rooms") if isinstance(doc, dict) else None
    if not isinstance(rooms_raw, dict) or not rooms_raw:
        raise TableError("顶层要有 rooms，且至少一个房间")

    rooms: list[dict] = []
    switches: dict[str, dict] = {}
    sensors: dict[str, dict] = {}
    for room_label, devices in rooms_raw.items():
        room_name = _name(room_label, "房间名")
        if not isinstance(devices, dict) or not devices:
            raise TableError(f"房间 {room_name} 下面要至少一台设备")
        room = {"id": room_name, "label": room_name, "switches": [], "sensors": []}
        for device_label, raw in devices.items():
            device_name = _name(device_label, f"{room_name} 下的设备名")
            where = f"{room_name}.{device_name}"
            item = _device(device_name, raw, where)
            full_id = f"{room_name}{SEP}{device_name}"
            item["id"] = full_id
            sensor = "kind" in item
            (sensors if sensor else switches)[full_id] = item
            room["sensors" if sensor else "switches"].append(item)
        rooms.append(room)
    return {"rooms": rooms, "switches": switches, "sensors": sensors, "tts": _tts(doc)}


def _load_table() -> dict:
    """读设备表（按 mtime 缓存）：房间顺序 + 开关/传感器索引 + 顶层 tts。"""
    global _table_cache
    path = Path(config.MIJIA_CONFIG)
    try:
        mtime = path.stat().st_mtime_ns
    except OSError as e:
        raise TableError(f"读不到设备表 {path}：{e}") from e
    key = (path, mtime)
    if _table_cache and _table_cache[0] == key:
        return _table_cache[1]
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise TableError(f"设备表 {path} 解析失败：{e}") from e
    data = _parse(doc)
    _table_cache = (key, data)
    return data


def _load_disk() -> None:
    # 没缓存、文件坏了、或版本对不上：当空缓存跑
    try:
        doc = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return
    if isinstance(doc, dict) and doc.get("version") == CACHE_VERSION:
        entries = doc.get("entries")
        if isinstance(entries, dict):
            with _cache_lock:  # 读路径拿的是这把锁，写也得是它
                _disk.update(entries)


def _save_disk() -> None:
    global _dirty
    if not _dirty:
        return
    with _cache_lock:  # 拷贝快照：另一个线程可能正在往 _disk 插新键
        if not _dirty:
            return
        entries = dict(_disk)
        _dirty = False
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".tmp")
        payload = {"version": CACHE_VERSION, "entries": entries}
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CACHE_FILE)  # 原子替换，断电不会写出半截文件
    except OSError:
        with _cache_lock:
            _dirty = True  # 没写成，下回再试


def _entry(key: str) -> dict | None:
    with _cache_lock:
        raw = _disk.get(key)
    if not isinstance(raw, dict):
        return None
    if not isinstance(raw.get("v"), dict) or not isinstance(raw.get("ts"), (int, float)):
        return None
    return raw


def _cached(key: str, ttl: float, fetch: Callable[[], dict]) -> dict:
    """带落盘缓存的读：新鲜就用缓存，过期才调云接口；调失败退回旧值并标记 stale。"""
    global _dirty
    entry = _entry(key)
    if entry is not None and time.time() - entry["ts"] < ttl:
        return entry["v"]
    try:
        value = fetch()
    except Exception:
        if entry is not None:
            return {**entry["v"], "stale": True}
        raise
    with _cache_lock:
        _disk[key] = {"ts": time.time(), "v": value}
        _dirty = True
    return value


def _client() -> Any:
    """懒加载 mijiaAPI：没登录/没装也只影响米家页，不影响别的页面。"""
    global _api
    if _api is not None:
        return _api
    with _client_lock:
        if _api is None:
            if mijiaAPI is None:
                raise MijiaError(f"米家库不可用：{_IMPORT_ERROR}") from _IMPORT_ERROR
            try:
                api = mijiaAPI()
                # 每次构造都会拉一遍设备列表（~0.8s），缓存住；新增设备要重启
                devices = api.get_devices_list()
                api.get_devices_list = lambda *a, **kw: devices
            except Exception as e:  # noqa: BLE001 — 多半是没登录（auth.json 不在）
                raise MijiaError(f"米家没登录：{e}") from e
            _load_disk()
            _api = api
        return _api


def warm() -> None:
    """预热：把登录态与设备列表准备好（约 0.8s）。失败就算了，第一个请求会再试。"""
    _client()


def _device_lock(did: str) -> threading.RLock:
    with _cache_lock:
        return _device_locks.setdefault(did, threading.RLock())


def _dev(did: str) -> Any:
    with _cache_lock:
        dev = _devices.get(did)
    if dev is not None:
        return dev
    with _device_lock(did):
        with _cache_lock:
            dev = _devices.get(did)
        if dev is None:
            dev = mijiaDevice(_client(), did=did, sleep_time=0)
            with _cache_lock:
                _devices[did] = dev
        return dev


def _read(did: str, prop: str) -> Any:
    with _device_lock(did):
        return _dev(did).get(prop)


def _sensor_values(sensor: dict) -> dict:
    """传感器的原始数值。显示成「24.4° 34%」是前端的事，这里只给数。"""
    did, props = sensor["did"], sensor["props"]
    with _device_lock(did):
        dev = _dev(did)
        if sensor["kind"] == "th":
            return {
                "temperature": round(float(dev.get(props["temperature"])), 1),
                "humidity": round(float(dev.get(props["humidity"]))),
            }
        status = dev.get(props["status"])
        return {
            "status": status,
            "fault": status == SMOKE_FAULT,
            "battery": dev.get(props["battery"]),
        }


def _cached_sensor(sensor: dict) -> dict:
    ttl = SENSOR_TTL if sensor["kind"] == "th" else SMOKE_TTL
    return _cached(f"sensor:{sensor['id']}", ttl, partial(_sensor_values, sensor))


def _cached_switch(sw: dict) -> dict:
    return _cached(f"switch:{sw['id']}", SWITCH_TTL, partial(_switch_values, sw))


def _switch_values(sw: dict) -> dict:
    return {"on": bool(_read(sw["did"], sw["prop"]))}


def devices() -> dict:
    """设备清单（纯数据，不碰云），任何前端都用这一份，排版由它自己定。"""
    table = _load_table()
    rooms = [{"id": room["id"], "name": room["label"]} for room in table["rooms"]]

    def item(entry: dict, room_id: str, kind: str) -> dict:
        return {"id": entry["id"], "name": entry["label"], "room": room_id, "kind": kind}

    items = []
    for room in table["rooms"]:
        items.extend(item(sw, room["id"], "switch") for sw in room["switches"])
        items.extend(item(sensor, room["id"], sensor["kind"]) for sensor in room["sensors"])
    return {"rooms": rooms, "devices": items}


def values(ids: list[str] | None = None) -> dict:
    """按设备 id 给原始值（不含显示格式）；ids 为空就全读。单台失败只标它自己。"""
    _client()  # 没登录就在这一行失败，别等到每个设备各失败一次
    table = _load_table()
    jobs = [(sw, _cached_switch) for sw in table["switches"].values()]
    jobs += [(sensor, _cached_sensor) for sensor in table["sensors"].values()]
    if ids is not None:
        wanted = set(ids)
        known = {item["id"] for item, _ in jobs}
        unknown = sorted(wanted - known)
        if unknown:
            raise UnknownDevice(f"未知设备：{'、'.join(unknown)}")
        jobs = [(item, fn) for item, fn in jobs if item["id"] in wanted]

    found = {}
    if jobs:
        with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
            futures = {pool.submit(_read_one, fn, item): item for item, fn in jobs}
            for future in as_completed(futures):
                found[futures[future]["id"]] = future.result()
    _save_disk()
    return {"ts": int(time.time()), "values": found}


def _read_one(fn: Callable[[dict], dict], item: dict) -> dict:
    """读一台设备，失败只影响它自己。"""
    try:
        return fn(item)
    except Exception as e:  # noqa: BLE001 — 云接口的失败种类不可枚举
        return {"error": str(e)[:80]}


SAY_ACTION = "play-text"  # miot 里“念一段话”的动作名，各家音箱一致


def _tts_did() -> str:
    tts = _load_table()["tts"]
    if tts is None:
        raise config.NotConfigured("没配播报喇叭：填 config/mijia.yaml 顶层的 tts")
    return str(tts["did"])


def speak(text: str, device: str = "") -> dict:
    """把已经处理好的文本推给喇叭；device 为空就用设备表里的 tts.did。云端没有播放回执。"""
    did = device or _tts_did()
    _client()
    with _device_lock(did):
        # 参数名必须是 `in`：动作走 /miotspec/action，放 `value` 会被回“参数个数不匹配”
        _dev(did).run_action(SAY_ACTION, **{"in": [text]})
    return {"text": text, "did": did}


def set_power(sid: str, on: bool) -> dict:
    """开/关一个设备，并且**读回确认**——只看写接口的 ack 不算成功。"""
    switch = _load_table()["switches"].get(sid)
    if switch is None:
        raise UnknownDevice(f"未知设备：{sid}")
    _client()
    did, prop = switch["did"], switch["prop"]
    with _device_lock(did):
        dev = _dev(did)
        dev.set(prop, on)
        # 云接口读状态有约 1s 延迟，第一次读回常常还是旧值，所以间隔重读几次
        actual = on
        for _ in range(4):
            time.sleep(0.4)
            actual = bool(dev.get(prop))
            if actual == on:
                break
    with _cache_lock:
        _disk.pop(f"switch:{sid}", None)  # 只作废这一台的缓存，别的设备照常命中
    return {"id": sid, "on": actual}


AUTH_FILE = Path.home() / ".config" / "mijia-api" / "auth.json"


def check_table() -> None:
    """静态：设备表能解析（本地文件，不碰云）。"""
    _load_table()


def check_tts() -> None:
    """静态：设备表顶层有没有播报喇叭（没有就没有播报这个能力）。"""
    _tts_did()


def check_cloud() -> None:
    """静态：登录态文件在不在（只 stat，不解析）。"""
    if not AUTH_FILE.exists():
        raise config.NotConfigured(f"米家没登录：{AUTH_FILE} 不存在，先扫码登录")


def probe() -> None:
    """运行期：真的登一次、拉一遍设备列表。"""
    warm()


health.register("mijia.table", check=check_table)
health.register("mijia.cloud", check=check_cloud, probe=probe)
