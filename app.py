import os
import sqlite3
import threading
import webbrowser
from datetime import datetime
from pathlib import Path

import cv2
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, flash, redirect, render_template, request, url_for
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
DB_PATH = BASE_DIR / "data.db"

UPLOAD_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("APP_SECRET", "dev-secret-change-me")

scheduler = BackgroundScheduler(daemon=True)
scheduler.start()


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                image_name TEXT NOT NULL,
                qr_text TEXT NOT NULL,
                run_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
            """
        )


def decode_qr(image_path: Path) -> str:
    detector = cv2.QRCodeDetector()
    image = cv2.imread(str(image_path))
    if image is None:
        raise ValueError("无法读取图片，请重新上传清晰照片。")

    data, points, _ = detector.detectAndDecode(image)
    if points is None or not data:
        raise ValueError("未识别到二维码，请尽量正对二维码并提高亮度。")
    return data.strip()


def mark_status(task_id: int, status: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))


def run_task(task_id: int, qr_text: str) -> None:
    try:
        mark_status(task_id, "running")
        webbrowser.open(qr_text)
        mark_status(task_id, "done")
    except Exception:
        mark_status(task_id, "failed")


def schedule_job(task_id: int, qr_text: str, run_at: datetime) -> None:
    scheduler.add_job(
        func=lambda: threading.Thread(target=run_task, args=(task_id, qr_text), daemon=True).start(),
        trigger="date",
        run_date=run_at,
        id=f"task-{task_id}",
        replace_existing=True,
    )


def get_tasks():
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
    return rows


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        file = request.files.get("qr_image")
        run_at_text = request.form.get("run_at", "").strip()

        if not file or not file.filename:
            flash("请先上传二维码照片。", "error")
            return redirect(url_for("index"))

        if not run_at_text:
            flash("请设置执行时间。", "error")
            return redirect(url_for("index"))

        try:
            run_at = datetime.strptime(run_at_text, "%Y-%m-%dT%H:%M")
        except ValueError:
            flash("时间格式错误，请重新选择。", "error")
            return redirect(url_for("index"))

        if run_at <= datetime.now():
            flash("执行时间必须晚于当前时间。", "error")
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

        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "INSERT INTO tasks (image_name, qr_text, run_at, created_at) VALUES (?, ?, ?, ?)",
                (filename, qr_text, run_at.isoformat(), datetime.now().isoformat()),
            )
            task_id = cur.lastrowid

        schedule_job(task_id, qr_text, run_at)
        flash(f"已创建任务 #{task_id}，将在 {run_at.strftime('%Y-%m-%d %H:%M')} 执行。", "ok")
        return redirect(url_for("index"))

    tasks = get_tasks()
    return render_template("index.html", tasks=tasks)


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=5000, debug=True)
