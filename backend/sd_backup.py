"""Create a raw, bootable clone of this Pi's system disk onto a USB disk."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import threading
import time
from typing import Any, Final


_BUFFER_SIZE: Final[int] = 4 * 1024 * 1024
_ZERO_BUFFER: Final[bytes] = bytes(_BUFFER_SIZE)
_JOB_LOCK = threading.Lock()
_UPDATE_IN_PROGRESS = False
_JOB: dict[str, Any] = {
    "state": "idle",
    "bytes_copied": 0,
    "total_bytes": 0,
    "progress_percent": 0,
    "error": None,
}


class BackupError(RuntimeError):
    pass


class BackupBusyError(BackupError):
    pass


def _run(command: list[str], timeout: int = 10) -> str:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BackupError(f"{command[0]} konnte nicht ausgeführt werden: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise BackupError(detail or f"{command[0]} ist fehlgeschlagen.")
    return result.stdout.strip()


def _flatten(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for device in devices:
        result.append(device)
        result.extend(_flatten(device.get("children") or []))
    return result


def _device_index(devices: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    index = {}
    for device in _flatten(devices):
        for value in (device.get("path"), device.get("name")):
            if value:
                index[str(value)] = device
                index[os.path.basename(str(value))] = device
    return index


def _root_disk(index: dict[str, dict[str, Any]]) -> dict[str, Any]:
    source = _run(["findmnt", "-n", "-o", "SOURCE", "--target", "/"]).split("[", 1)[0].strip()
    if not source.startswith("/dev/"):
        source = _run(["findfs", source])
    device = (
        index.get(os.path.realpath(source))
        or index.get(source)
        or index.get(os.path.basename(source))
    )
    if not device:
        raise BackupError("Das Systemlaufwerk konnte nicht sicher erkannt werden.")

    while device.get("type") != "disk":
        parent = str(device.get("pkname") or "")
        device = index.get(parent) or index.get("/dev/" + parent)
        if not device:
            raise BackupError("Das Systemlaufwerk konnte nicht sicher erkannt werden.")
    return device


def _run_lsblk_tree() -> list[dict[str, Any]]:
    raw = _run([
        "lsblk", "--json", "--bytes", "--paths", "--output",
        "NAME,PATH,TYPE,SIZE,RO,TRAN,MODEL,SERIAL,PKNAME,MOUNTPOINTS",
    ])
    try:
        tree = json.loads(raw).get("blockdevices")
    except (AttributeError, json.JSONDecodeError) as exc:
        raise BackupError(f"Datenträgerliste ist ungültig: {exc}") from exc
    if not isinstance(tree, list):
        raise BackupError("Datenträgerliste ist ungültig.")
    return tree


def _target_id(device: dict[str, Any], path: str, size: int) -> str:
    identity = "\0".join((
        path,
        str(size),
        str(device.get("model") or ""),
        str(device.get("serial") or ""),
    ))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def _mountpoints(device: dict[str, Any]) -> list[str]:
    mounts = []
    for child in _flatten([device]):
        value = child.get("mountpoints")
        for mount in value if isinstance(value, list) else [value]:
            if isinstance(mount, str) and mount.startswith("/") and mount not in mounts:
                mounts.append(mount)
    return mounts


def discover_devices() -> dict[str, Any]:
    tree = _run_lsblk_tree()
    index = _device_index(tree)
    source = _root_disk(index)
    source_path = str(source.get("path") or source.get("name") or "")
    source_size = int(source.get("size") or 0)
    if not source_path.startswith("/dev/") or source_size <= 0:
        raise BackupError("Größe oder Gerät des Systemlaufwerks ist ungültig.")

    targets = []
    for device in tree:
        path = str(device.get("path") or device.get("name") or "")
        if (
            device.get("type") != "disk"
            or str(device.get("tran") or "").lower() != "usb"
            or os.path.realpath(path) == os.path.realpath(source_path)
        ):
            continue
        size = int(device.get("size") or 0)
        read_only = str(device.get("ro") or "0").lower() in {"1", "true"}
        eligible = size >= source_size and not read_only
        targets.append({
            "id": _target_id(device, path, size),
            "device": path,
            "model": str(device.get("model") or "USB-Datenträger").strip(),
            "size_bytes": size,
            "eligible": eligible,
            "reason": (
                "Zielkarte ist kleiner als das Systemlaufwerk."
                if size < source_size else
                "Zielkarte ist schreibgeschützt."
                if read_only else None
            ),
            "mounted": bool(_mountpoints(device)),
        })

    return {
        "source": {
            "device": source_path,
            "model": str(source.get("model") or "System-SD").strip(),
            "size_bytes": source_size,
        },
        "targets": targets,
    }


def is_running() -> bool:
    with _JOB_LOCK:
        return _JOB["state"] == "running"


def status() -> dict[str, Any]:
    with _JOB_LOCK:
        job = copy.deepcopy(_JOB)
        updating = _UPDATE_IN_PROGRESS
    if updating:
        return {"job": job, "update_in_progress": True}
    if job["state"] == "running":
        return {
            "job": job,
            "source": job.get("source"),
            "targets": [job["target"]],
            "update_in_progress": False,
        }
    devices = discover_devices()
    return {"job": job, **devices, "update_in_progress": False}


def begin_update() -> bool:
    global _UPDATE_IN_PROGRESS
    with _JOB_LOCK:
        if _UPDATE_IN_PROGRESS or _JOB["state"] == "running":
            return False
        _UPDATE_IN_PROGRESS = True
        return True


def end_update() -> None:
    global _UPDATE_IN_PROGRESS
    with _JOB_LOCK:
        _UPDATE_IN_PROGRESS = False


def _set_job(**updates: Any) -> None:
    with _JOB_LOCK:
        _JOB.update(updates)


def _unmount_target(target: dict[str, Any]) -> None:
    for mount in _mountpoints(target["_device"]):
        _run(["umount", "--", mount], timeout=30)


def _copy_disk(source_path: str, target_path: str, source_bytes: int, target_bytes: int) -> None:
    if source_bytes <= 0 or target_bytes < source_bytes:
        raise BackupError("Größe des System- oder Ziellaufwerks ist ungültig.")
    binary_flag = getattr(os, "O_BINARY", 0)
    source_fd = os.open(source_path, os.O_RDONLY | binary_flag)
    target_fd = None
    copied = 0
    try:
        target_fd = os.open(target_path, os.O_WRONLY | binary_flag)
        os.sync()
        while copied < source_bytes:
            data = os.read(source_fd, min(_BUFFER_SIZE, source_bytes - copied))
            if not data:
                raise BackupError("Systemlaufwerk lieferte unerwartet keine Daten.")
            offset = 0
            while offset < len(data):
                written = os.write(target_fd, data[offset:])
                if written <= 0:
                    raise BackupError("Schreiben auf die Zielkarte fehlgeschlagen.")
                offset += written
            copied += len(data)
            _set_job(
                bytes_copied=copied,
                progress_percent=min(100, copied * 100 // target_bytes),
            )
        while copied < target_bytes:
            data = _ZERO_BUFFER[:min(_BUFFER_SIZE, target_bytes - copied)]
            offset = 0
            while offset < len(data):
                written = os.write(target_fd, data[offset:])
                if written <= 0:
                    raise BackupError("Schreiben auf die Zielkarte fehlgeschlagen.")
                offset += written
            copied += len(data)
            _set_job(
                bytes_copied=copied,
                progress_percent=min(100, copied * 100 // target_bytes),
            )
        os.fsync(target_fd)
        os.sync()
    finally:
        try:
            if target_fd is not None:
                os.close(target_fd)
        finally:
            os.close(source_fd)


def _run_backup(source: dict[str, Any], target: dict[str, Any]) -> None:
    try:
        current = discover_devices()
        if (
            current["source"]["device"] != source["device"]
            or current["source"]["size_bytes"] != source["size_bytes"]
        ):
            raise BackupError("Das Systemlaufwerk hat sich seit der Auswahl geändert.")
        selected = next((item for item in current["targets"] if item["id"] == target["id"]), None)
        if selected is None or not selected["eligible"]:
            raise BackupError("Zielkarte wurde entfernt oder ist nicht mehr geeignet.")

        target_device = next(
            device for device in _flatten(_run_lsblk_tree())
            if str(device.get("path") or device.get("name") or "") == selected["device"]
        )
        _unmount_target({"_device": target_device})
        refreshed = discover_devices()
        if not any(
            item["id"] == target["id"] and item["eligible"] and not item["mounted"]
            for item in refreshed["targets"]
        ):
            raise BackupError("Zielkarte hat sich während der Vorbereitung geändert.")
        _set_job(total_bytes=selected["size_bytes"])
        _copy_disk(
            source["device"], selected["device"],
            source["size_bytes"], selected["size_bytes"],
        )
        _set_job(
            state="completed",
            bytes_copied=selected["size_bytes"],
            progress_percent=100,
            finished_at=time.time(),
            error=None,
        )
    except Exception as exc:
        _set_job(
            state="failed",
            finished_at=time.time(),
            error=str(exc) or exc.__class__.__name__,
        )

def start(target_id: str, confirmation: str) -> dict[str, Any]:
    if not target_id or confirmation != target_id:
        raise BackupError("Bestätigung der Zielkarte fehlt.")
    with _JOB_LOCK:
        if _UPDATE_IN_PROGRESS:
            raise BackupBusyError("Ein Pi-Update läuft; SD-Backup ist vorübergehend gesperrt.")
        if _JOB["state"] == "running":
            raise BackupBusyError("Ein SD-Karten-Backup läuft bereits.")

    inventory = discover_devices()
    target = next((item for item in inventory["targets"] if item["id"] == target_id), None)
    if target is None or not target["eligible"]:
        raise BackupError("Zielkarte ist nicht verfügbar oder nicht geeignet.")

    with _JOB_LOCK:
        if _UPDATE_IN_PROGRESS:
            raise BackupBusyError("Ein Pi-Update läuft; SD-Backup ist vorübergehend gesperrt.")
        if _JOB["state"] == "running":
            raise BackupBusyError("Ein SD-Karten-Backup läuft bereits.")
        _JOB.clear()
        _JOB.update({
            "state": "running",
            "bytes_copied": 0,
            "total_bytes": target["size_bytes"],
            "progress_percent": 0,
            "source": inventory["source"],
            "target": target,
            "started_at": time.time(),
            "error": None,
        })
        worker = threading.Thread(
            target=_run_backup,
            args=(inventory["source"], target),
            name="sd-card-backup",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError as exc:
            _JOB["state"] = "failed"
            _JOB["error"] = f"Backup konnte nicht gestartet werden: {exc}"
            _JOB["finished_at"] = time.time()
            raise BackupError(_JOB["error"]) from exc

    return status()
