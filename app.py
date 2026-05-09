import os
import re
import sqlite3
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import cv2
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, flash, redirect, render_template, request, url_for
from werkzeug.utils import secure_filename

try:
    from PIL import Image
    from pyzbar.pyzbar import decode as zbar_decode
except Exception:
    Image = None
    zbar_decode = None


BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
DB_PATH = BASE_DIR / "data.db"
LOCAL_ADB = BASE_DIR / "platform-tools" / "adb.exe"
XDT_PACKAGE = "com.longshine.xdt"

UPLOAD_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("APP_SECRET", "dev-secret-change-me")

scheduler = BackgroundScheduler(daemon=True)
scheduler.start()

CLICK_TARGETS = [
    "支付宝先充后付 | 启动充电",
    "支付宝先充后付",
    "先充后付 | 支付宝",
    "预付￥0启动充电",
    "预付并充电",
    "启动充电",
    "确认启动",
    "立即启动充电",
]

APP_CHOICES = {
    "xdt": "新电途",
    "alipay": "支付宝",
    "wechat": "微信",
    "other": "其他",
}


@dataclass
class AdbConfig:
    adb_path: str
    device_id: str
    wake_device: bool
    auto_click: bool
    click_timeout: int


def default_adb_path() -> str:
    if LOCAL_ADB.exists():
        return str(LOCAL_ADB)
    return os.environ.get("ADB_PATH", "adb")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                image_name TEXT NOT NULL,
                qr_text TEXT NOT NULL,
                app_type TEXT NOT NULL DEFAULT 'xdt',
                app_name TEXT NOT NULL DEFAULT '新电途',
                run_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                message TEXT NOT NULL DEFAULT '',
                auto_click INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )

        columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        migrations = {
            "message": "ALTER TABLE tasks ADD COLUMN message TEXT NOT NULL DEFAULT ''",
            "auto_click": "ALTER TABLE tasks ADD COLUMN auto_click INTEGER NOT NULL DEFAULT 1",
            "started_at": "ALTER TABLE tasks ADD COLUMN started_at TEXT",
            "finished_at": "ALTER TABLE tasks ADD COLUMN finished_at TEXT",
            "app_type": "ALTER TABLE tasks ADD COLUMN app_type TEXT NOT NULL DEFAULT 'xdt'",
            "app_name": "ALTER TABLE tasks ADD COLUMN app_name TEXT NOT NULL DEFAULT '新电途'",
        }
        for column, sql in migrations.items():
            if column not in columns:
                conn.execute(sql)

        defaults = {
            "adb_path": default_adb_path(),
            "device_id": os.environ.get("ADB_DEVICE_ID", ""),
            "wake_device": "1",
            "auto_click": "1",
            "click_timeout": "75",
        }
        for key, value in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )

        current_adb = conn.execute("SELECT value FROM settings WHERE key = 'adb_path'").fetchone()
        if current_adb and current_adb["value"] == "adb" and LOCAL_ADB.exists():
            conn.execute("UPDATE settings SET value = ? WHERE key = 'adb_path'", (str(LOCAL_ADB),))


def load_settings() -> dict[str, str]:
    with get_conn() as conn:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings")}


def save_settings(values: dict[str, str]) -> None:
    with get_conn() as conn:
        for key, value in values.items():
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )


def get_adb_config(task_auto_click: bool | None = None) -> AdbConfig:
    settings = load_settings()
    return AdbConfig(
        adb_path=settings.get("adb_path", default_adb_path()).strip() or default_adb_path(),
        device_id=settings.get("device_id", "").strip(),
        wake_device=settings.get("wake_device", "1") == "1",
        auto_click=(settings.get("auto_click", "1") == "1") if task_auto_click is None else task_auto_click,
        click_timeout=max(5, int(settings.get("click_timeout", "75") or "75")),
    )


def log(task_id: int | None, level: str, message: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO logs (task_id, level, message, created_at) VALUES (?, ?, ?, ?)",
            (task_id, level, message, datetime.now().isoformat(timespec="seconds")),
        )


def mark_task(task_id: int, status: str, message: str = "") -> None:
    timestamp = datetime.now().isoformat(timespec="seconds")
    fields = ["status = ?", "message = ?"]
    values: list[object] = [status, message]
    if status == "running":
        fields.append("started_at = ?")
        values.append(timestamp)
    if status in {"done", "failed"}:
        fields.append("finished_at = ?")
        values.append(timestamp)
    values.append(task_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?", values)


def decode_qr(image_path: Path) -> str:
    image = cv2.imread(str(image_path))
    if image is None:
        raise ValueError("无法读取图片，请确认文件格式正确。")

    found: list[str] = []
    if Image is not None and zbar_decode is not None:
        pil_image = Image.open(image_path)
        for result in zbar_decode(pil_image):
            text = result.data.decode("utf-8", "ignore").strip()
            if text:
                found.append(text)

    candidates = [image]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    candidates.extend(
        [
            gray,
            cv2.resize(gray, None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC),
            cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1],
        ]
    )

    detector = cv2.QRCodeDetector()
    for candidate in candidates:
        if hasattr(detector, "detectAndDecodeMulti"):
            ok, decoded, _, _ = detector.detectAndDecodeMulti(candidate)
            if ok:
                found.extend([text.strip() for text in decoded if text and text.strip()])
        data, points, _ = detector.detectAndDecode(candidate)
        if points is not None and data and data.strip():
            found.append(data.strip())

    unique = list(dict.fromkeys(found))
    if not unique:
        raise ValueError("没有识别到二维码。请上传清晰、正对、无遮挡的二维码图片。")
    return unique[0]


def adb_base(config: AdbConfig) -> list[str]:
    args = [config.adb_path]
    if config.device_id:
        args.extend(["-s", config.device_id])
    return args


def run_adb(config: AdbConfig, *args: str, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    command = adb_base(config) + list(args)
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def check_adb() -> tuple[bool, str]:
    config = get_adb_config()
    try:
        version = subprocess.run(
            [config.adb_path, "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
    except FileNotFoundError:
        return False, f"未找到 ADB：{config.adb_path}"
    except Exception as exc:
        return False, f"ADB 检测失败：{exc}"

    if version.returncode != 0:
        return False, version.stderr.strip() or version.stdout.strip()

    devices = run_adb(config, "devices", timeout=8)
    if devices.returncode != 0:
        return False, devices.stderr.strip() or devices.stdout.strip()
    online = [
        line.split()[0]
        for line in devices.stdout.splitlines()[1:]
        if line.strip() and "\tdevice" in line
    ]
    if not online:
        return False, "ADB 可用，但没有发现已授权的安卓设备。"
    if config.device_id and config.device_id not in online:
        return False, f"指定设备 {config.device_id} 未在线，当前在线：{', '.join(online)}"
    return True, f"已连接设备：{', '.join(online)}"


def wake_device(config: AdbConfig) -> None:
    if not config.wake_device:
        return
    run_adb(config, "shell", "input", "keyevent", "KEYCODE_WAKEUP", timeout=8)
    run_adb(config, "shell", "wm", "dismiss-keyguard", timeout=8)


def parse_rect(bounds: str) -> tuple[int, int, int, int] | None:
    match = re.match(r"\[(\d+),(\d+)]\[(\d+),(\d+)]", bounds or "")
    if not match:
        return None
    return tuple(map(int, match.groups()))


def parse_bounds(bounds: str) -> tuple[int, int] | None:
    rect = parse_rect(bounds)
    if not rect:
        return None
    left, top, right, bottom = rect
    return (left + right) // 2, (top + bottom) // 2


def dump_ui(config: AdbConfig) -> ET.Element:
    run_adb(config, "shell", "uiautomator", "dump", "/sdcard/window.xml", timeout=10)
    xml_result = run_adb(config, "exec-out", "cat", "/sdcard/window.xml", timeout=10)
    if xml_result.returncode != 0 or not xml_result.stdout.strip():
        raise RuntimeError("无法读取手机当前界面，请确认手机已解锁且开启 USB 调试。")
    return ET.fromstring(xml_result.stdout)


def node_text(node: ET.Element) -> str:
    return ((node.attrib.get("text") or "") + " " + (node.attrib.get("content-desc") or "")).strip()


def current_texts(config: AdbConfig) -> list[str]:
    root = dump_ui(config)
    texts = []
    for node in root.iter("node"):
        text = node_text(node)
        if text:
            texts.append(text)
    return texts


def tap(config: AdbConfig, x: int, y: int, pause: float = 1.0) -> None:
    run_adb(config, "shell", "input", "tap", str(x), str(y), timeout=8)
    time.sleep(pause)


def click_node(config: AdbConfig, predicate, timeout: float = 20, pause: float = 1.0) -> ET.Element | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root = dump_ui(config)
        for node in root.iter("node"):
            if predicate(node):
                center = parse_bounds(node.attrib.get("bounds", ""))
                if center:
                    tap(config, center[0], center[1], pause=pause)
                    return node
        time.sleep(1)
    return None


def click_text(config: AdbConfig, targets: list[str], timeout: float = 20, pause: float = 1.0) -> str | None:
    def matches(node: ET.Element) -> bool:
        text = node_text(node)
        return any(target in text for target in targets)

    node = click_node(config, matches, timeout=timeout, pause=pause)
    if node is None:
        return None
    text = node_text(node)
    return next((target for target in targets if target in text), text)


def click_resource(config: AdbConfig, resource_suffix: str, timeout: float = 20, pause: float = 1.0) -> bool:
    node = click_node(
        config,
        lambda n: (n.attrib.get("resource-id") or "").endswith(resource_suffix),
        timeout=timeout,
        pause=pause,
    )
    return node is not None


def is_selection_ready(config: AdbConfig) -> bool:
    root = dump_ui(config)
    for node in root.iter("node"):
        resource_id = node.attrib.get("resource-id") or ""
        if resource_id.endswith("id/ps_complete_select") and node.attrib.get("enabled") == "true":
            return True
        if resource_id.endswith("id/ps_tv_complete") and "完成" in node.attrib.get("text", ""):
            return True
    return False


def wait_for_selection_ready(config: AdbConfig, timeout: float = 8) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_selection_ready(config):
            return True
        time.sleep(0.5)
    return False


def click_enabled_resource(config: AdbConfig, resource_suffix: str, timeout: float = 8, pause: float = 1.0) -> bool:
    node = click_node(
        config,
        lambda n: (n.attrib.get("resource-id") or "").endswith(resource_suffix)
        and n.attrib.get("enabled") == "true",
        timeout=timeout,
        pause=pause,
    )
    return node is not None


def click_first_photo_checkbox(config: AdbConfig, timeout: float = 8, pause: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root = dump_ui(config)
        candidates: list[tuple[int, int, int, int]] = []
        for node in root.iter("node"):
            resource_id = node.attrib.get("resource-id") or ""
            if not (resource_id.endswith("id/tvCheck") or resource_id.endswith("id/btnCheck")):
                continue
            rect = parse_rect(node.attrib.get("bounds", ""))
            if not rect:
                continue
            left, top, right, bottom = rect
            # The first cell is normally the camera tile. The pushed QR is the newest
            # real image, usually the first checkbox to the right of that tile.
            if top < 250 or left < 250:
                continue
            candidates.append((top, left, right, bottom))
        if candidates:
            top, left, right, bottom = sorted(candidates)[0]
            tap(config, (left + right) // 2, (top + bottom) // 2, pause=pause)
            return True
        time.sleep(1)
    return False


def select_picture_in_preview(config: AdbConfig, timeout: float = 4) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root = dump_ui(config)
        has_preview = False
        for node in root.iter("node"):
            resource_id = node.attrib.get("resource-id") or ""
            if resource_id.endswith("id/ps_tv_title") and "/" in node.attrib.get("text", ""):
                has_preview = True
                break
        if has_preview:
            if click_resource(config, "id/select_click_area", timeout=1, pause=1):
                return True
            if click_resource(config, "id/ps_tv_selected", timeout=1, pause=1):
                return True
        time.sleep(0.5)
    return False


def push_qr_image(config: AdbConfig, image_path: Path, task_id: int) -> str:
    suffix = image_path.suffix or ".jpg"
    remote_path = f"/sdcard/Download/xdt_qr_task_{task_id}{suffix}"
    result = run_adb(config, "push", str(image_path), remote_path, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "推送二维码图片到手机失败。")
    run_adb(
        config,
        "shell",
        "am",
        "broadcast",
        "-a",
        "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
        "-d",
        f"file://{remote_path}",
        timeout=10,
    )
    return remote_path


def launch_xdt(config: AdbConfig) -> None:
    run_adb(config, "shell", "am", "force-stop", XDT_PACKAGE, timeout=8)
    result = run_adb(
        config,
        "shell",
        "monkey",
        "-p",
        XDT_PACKAGE,
        "-c",
        "android.intent.category.LAUNCHER",
        "1",
        timeout=15,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "无法启动新电途 App。")


def wait_for_package(config: AdbConfig, package_name: str, timeout: float = 20) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root = dump_ui(config)
        for node in root.iter("node"):
            if node.attrib.get("package") == package_name:
                return True
        time.sleep(1)
    return False


def wait_for_text(config: AdbConfig, targets: list[str], timeout: float = 20) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for text in current_texts(config):
            for target in targets:
                if target in text:
                    return target
        time.sleep(1)
    return None


def open_xdt_scan_page(config: AdbConfig, task_id: int) -> None:
    launch_xdt(config)
    if not wait_for_package(config, XDT_PACKAGE, timeout=25):
        raise RuntimeError("新电途没有进入前台。")
    log(task_id, "info", "新电途已打开")

    for attempt in range(3):
        if wait_for_text(config, ["选择图片", "打开手电筒"], timeout=2):
            break
        if click_resource(config, "id/ll_icon3", timeout=5, pause=3):
            continue
        if click_text(config, ["扫码充电"], timeout=3, pause=3):
            continue
        # Bottom text is close to the gesture bar on some Huawei phones; use stable inner points.
        tap(config, 540, 2115, pause=3)
        if wait_for_text(config, ["选择图片", "打开手电筒"], timeout=3):
            break
        tap(config, 540, 2065, pause=3)
        log(task_id, "info", f"第 {attempt + 1} 次尝试点击扫码充电入口")
    if not wait_for_text(config, ["选择图片", "打开手电筒"], timeout=20):
        raise RuntimeError("未进入新电途扫码页。")
    log(task_id, "info", "已进入扫码页")


def select_latest_qr_picture(config: AdbConfig, task_id: int) -> None:
    if not click_resource(config, "id/ll_choose_pic", timeout=15, pause=4):
        if not click_text(config, ["选择图片"], timeout=8, pause=4):
            raise RuntimeError("扫码页没有找到“选择图片”入口。")

    if not wait_for_text(config, ["相机胶卷", "拍摄"], timeout=20):
        raise RuntimeError("未打开新电途图片选择器。")
    log(task_id, "info", "已打开图片选择器")

    # Some devices open a preview when the thumbnail is tapped; others only select
    # when the checkbox overlay is tapped. Support both picker states explicitly.
    if not wait_for_selection_ready(config, timeout=2):
        if not select_picture_in_preview(config, timeout=2):
            if not click_first_photo_checkbox(config, timeout=8, pause=1):
                raise RuntimeError("图片选择器里没有找到可勾选的二维码图片。")
            if not wait_for_selection_ready(config, timeout=2):
                select_picture_in_preview(config, timeout=3)

    if not wait_for_selection_ready(config, timeout=8):
        raise RuntimeError("二维码图片没有被选中，完成按钮仍不可用。")

    if not click_enabled_resource(config, "id/ps_complete_select", timeout=8, pause=4):
        raise RuntimeError("已选中二维码图片，但没有找到可点击的完成按钮。")

    if wait_for_text(config, ["裁剪"], timeout=20):
        if not click_resource(config, "id/menu_crop", timeout=10, pause=8):
            tap(config, 1008, 200, pause=8)
    log(task_id, "info", "已选择并裁剪二维码图片")


def wait_for_charge_page(config: AdbConfig, task_id: int) -> None:
    target = wait_for_text(config, ["启动充电", "小可乐华富小区门口充电站", "2号 - 2号"], timeout=45)
    if not target:
        raise RuntimeError("新电途未能识别二维码或未进入充电启动页。")
    log(task_id, "info", f"已进入充电页：{target}")


def click_start_charge(config: AdbConfig, task_id: int) -> str:
    first = click_text(config, CLICK_TARGETS, timeout=15, pause=5)
    if not first:
        # Stable point inside the bottom pay button on the tested Huawei device.
        tap(config, 540, 2128, pause=5)
        first = "底部启动按钮"

    safe_popup = wait_for_text(config, ["放弃保障", "普通充电", "单次安心充电"], timeout=8)
    if safe_popup:
        log(task_id, "info", "检测到安心充弹窗，选择普通充电")
        if not click_text(config, ["放弃保障  普通充电", "放弃保障", "普通充电"], timeout=8, pause=3):
            tap(config, 540, 2145, pause=3)
        second = click_text(config, CLICK_TARGETS, timeout=12, pause=5)
        if not second:
            tap(config, 540, 2128, pause=5)
            second = "底部启动按钮"
        return f"已处理安心充弹窗，并点击：{second}"

    return f"已点击：{first}"


def run_xdt_image_flow(task_id: int, image_name: str, auto_click: bool) -> str:
    config = get_adb_config(task_auto_click=auto_click)
    image_path = UPLOAD_DIR / image_name
    if not image_path.exists():
        raise RuntimeError(f"任务图片不存在：{image_path}")

    wake_device(config)
    push_qr_image(config, image_path, task_id)
    log(task_id, "info", "二维码图片已推送到手机 Download 目录")
    open_xdt_scan_page(config, task_id)
    select_latest_qr_picture(config, task_id)
    wait_for_charge_page(config, task_id)

    if not config.auto_click:
        return "已进入新电途充电页，未启用自动点击启动。"

    return click_start_charge(config, task_id)


def run_task(task_id: int, image_name: str, auto_click: bool) -> None:
    try:
        with get_conn() as conn:
            task = conn.execute("SELECT app_type, app_name FROM tasks WHERE id = ?", (task_id,)).fetchone()
        app_type = task["app_type"] if task else "xdt"
        app_name = task["app_name"] if task else "新电途"

        if app_type != "xdt":
            raise RuntimeError(f"{app_name} 自动扫码流程尚未适配。当前已实现新电途。")

        mark_task(task_id, "running", f"正在执行{app_name}扫码流程")
        log(task_id, "info", "任务开始")
        message = run_xdt_image_flow(task_id, image_name, auto_click)
        mark_task(task_id, "done", message)
        log(task_id, "info", message)
    except Exception as exc:
        message = str(exc)
        mark_task(task_id, "failed", message)
        log(task_id, "error", message)


def schedule_job(task_id: int, image_name: str, run_at: datetime, auto_click: bool) -> None:
    scheduler.add_job(
        func=lambda: threading.Thread(
            target=run_task,
            args=(task_id, image_name, auto_click),
            daemon=True,
        ).start(),
        trigger="date",
        run_date=run_at,
        id=f"task-{task_id}",
        replace_existing=True,
    )


def restore_pending_jobs() -> None:
    now = datetime.now()
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM tasks WHERE status = 'pending'").fetchall()
    for row in rows:
        run_at = datetime.fromisoformat(row["run_at"])
        if run_at > now:
            schedule_job(row["id"], row["image_name"], run_at, bool(row["auto_click"]))
        else:
            mark_task(row["id"], "failed", "程序启动时发现该任务已过期，未执行。")


def get_tasks() -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()


def get_logs(limit: int = 80) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        file = request.files.get("qr_image")
        run_at_text = (request.form.get("run_at") or "").strip()
        app_type = (request.form.get("app_type") or "xdt").strip()
        app_name = (request.form.get("app_name") or "").strip()
        auto_click = request.form.get("auto_click") == "1"

        if app_type not in APP_CHOICES:
            app_type = "other"
        if app_type == "other":
            app_name = app_name or "其他"
        else:
            app_name = APP_CHOICES[app_type]

        if not file or not file.filename:
            flash("请上传充电桩二维码图片。", "error")
            return redirect(url_for("index"))
        if not run_at_text:
            flash("请选择定时启动时间。", "error")
            return redirect(url_for("index"))

        try:
            run_at = datetime.strptime(run_at_text, "%Y-%m-%dT%H:%M")
        except ValueError:
            flash("时间格式不正确。", "error")
            return redirect(url_for("index"))
        if run_at <= datetime.now():
            flash("定时时间必须晚于当前时间。", "error")
            return redirect(url_for("index"))

        filename = datetime.now().strftime("%Y%m%d%H%M%S_") + secure_filename(file.filename)
        image_path = UPLOAD_DIR / filename
        file.save(image_path)

        try:
            qr_text = decode_qr(image_path)
        except ValueError as exc:
            image_path.unlink(missing_ok=True)
            flash(str(exc), "error")
            return redirect(url_for("index"))

        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO tasks (image_name, qr_text, app_type, app_name, run_at, auto_click, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    filename,
                    qr_text,
                    app_type,
                    app_name,
                    run_at.isoformat(timespec="seconds"),
                    1 if auto_click else 0,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            task_id = cur.lastrowid

        schedule_job(task_id, filename, run_at, auto_click)
        flash(f"已创建任务 #{task_id}，将在 {run_at.strftime('%Y-%m-%d %H:%M')} 执行。", "ok")
        return redirect(url_for("index"))

    adb_ok, adb_message = check_adb()
    return render_template(
        "index.html",
        tasks=get_tasks(),
        logs=get_logs(),
        settings=load_settings(),
        adb_ok=adb_ok,
        adb_message=adb_message,
        click_targets=CLICK_TARGETS,
        app_choices=APP_CHOICES,
    )


@app.post("/settings")
def settings():
    save_settings(
        {
            "adb_path": (request.form.get("adb_path") or default_adb_path()).strip() or default_adb_path(),
            "device_id": (request.form.get("device_id") or "").strip(),
            "wake_device": "1" if request.form.get("wake_device") == "1" else "0",
            "auto_click": "1" if request.form.get("auto_click_default") == "1" else "0",
            "click_timeout": (request.form.get("click_timeout") or "75").strip() or "75",
        }
    )
    flash("设置已保存。", "ok")
    return redirect(url_for("index"))


@app.post("/tasks/<int:task_id>/run")
def run_now(task_id: int):
    with get_conn() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not task:
        flash("任务不存在。", "error")
        return redirect(url_for("index"))
    threading.Thread(
        target=run_task,
        args=(task["id"], task["image_name"], bool(task["auto_click"])),
        daemon=True,
    ).start()
    flash(f"已立即执行任务 #{task_id}。", "ok")
    return redirect(url_for("index"))


if __name__ == "__main__":
    init_db()
    restore_pending_jobs()
    app.run(host="0.0.0.0", port=5000, debug=True, use_reloader=False)
