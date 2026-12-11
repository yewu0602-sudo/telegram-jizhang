
# -*- coding: utf-8 -*-
"""
Telegram 智能记账机器人 - Wispbyte 网页版
仅支持 Telegram Bot；网页后台负责配置、启停、账单、权限、指令和日志。
"""
import os
import re
import time
import sqlite3
import asyncio
import threading
import logging
import shutil
import ast
import math

from datetime import datetime, timezone, timedelta
from contextlib import contextmanager
from functools import wraps
from logging.handlers import RotatingFileHandler

from flask import (
    Flask, request, redirect, url_for, session, flash,
    send_file, render_template_string
)
from dotenv import load_dotenv

load_dotenv(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
    override=True
)

from telegram import Update, InputFile
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    ContextTypes, filters
)

# =========================================================
# 基础配置
# =========================================================

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "accounting.db")
LOG_PATH = os.path.join(ROOT, "operation.log")
ERROR_PATH = os.path.join(ROOT, "error.log")
EXPORT_DIR = os.path.join(ROOT, "exports")

os.makedirs(EXPORT_DIR, exist_ok=True)

PORT = int(os.getenv("PORT", "11267"))
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "")

if len(DASHBOARD_PASSWORD) < 12:
    raise RuntimeError(
        "请在 .env 中设置至少12位的 DASHBOARD_PASSWORD"
    )

if len(FLASK_SECRET_KEY) < 32:
    raise RuntimeError(
        "请在 .env 中设置至少32位的 FLASK_SECRET_KEY"
    )

app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax"
)

# =========================================================
# 日志
# =========================================================

logger = logging.getLogger("accounting")
logger.setLevel(logging.INFO)

formatter = logging.Formatter(
    "%(asctime)s | %(levelname)s | %(message)s"
)

for path, level in (
    (LOG_PATH, logging.INFO),
    (ERROR_PATH, logging.ERROR)
):
    handler = RotatingFileHandler(
        path,
        maxBytes=2_000_000,
        backupCount=3,
        encoding="utf-8"
    )
    handler.setLevel(level)
    handler.setFormatter(formatter)
    logger.addHandler(handler)

CHINA_TZ = timezone(
    timedelta(hours=8),
    "China Standard Time"
)

formatter.converter = lambda timestamp: datetime.fromtimestamp(
    timestamp, CHINA_TZ
).timetuple()

for handler in logger.handlers:
    handler.setFormatter(formatter)


def china_now():
    return datetime.now(CHINA_TZ)


def china_today():
    return china_now().date()


def log(message):
    logger.info(str(message))


# =========================================================
# 数据库
# =========================================================

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row

    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")

    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")

        yield conn

        conn.commit()

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS records(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            user_name TEXT,
            chat_title TEXT,
            expression TEXT NOT NULL,
            amount REAL NOT NULL,
            remark TEXT,
            source TEXT DEFAULT 'bot',
            message_id INTEGER,
            created_at TEXT NOT NULL,
            UNIQUE(chat_id, message_id)
        );

        CREATE TABLE IF NOT EXISTS whitelist(
            user_id INTEGER PRIMARY KEY
        );

        CREATE TABLE IF NOT EXISTS admins(
            user_id INTEGER PRIMARY KEY
        );

        CREATE TABLE IF NOT EXISTS custom_commands(
            name TEXT PRIMARY KEY,
            description TEXT DEFAULT '',
            reply TEXT NOT NULL,
            enabled INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_records_chat_id_id
        ON records(chat_id, id);
        """)

        c.execute(
            """
            INSERT OR IGNORE INTO settings(key,value)
            VALUES('restart_hours','5')
            """
        )

        c.execute(
            """
            INSERT OR IGNORE INTO settings(key,value)
            VALUES('bot_token','')
            """
        )

        c.execute(
            """
            INSERT OR IGNORE INTO settings(key,value)
            VALUES('reminder_chat_id','')
            """
        )

        c.execute(
            """
            INSERT OR IGNORE INTO settings(key,value)
            VALUES('reminder_last_sent_date','')
            """
        )


def setting(key, default=""):
    with db() as c:
        row = c.execute(
            "SELECT value FROM settings WHERE key=?",
            (key,)
        ).fetchone()

        return row["value"] if row else default


def set_setting(key, value):
    with db() as c:
        c.execute(
            """
            INSERT INTO settings(key,value)
            VALUES(?,?)
            ON CONFLICT(key)
            DO UPDATE SET value=excluded.value
            """,
            (key, str(value))
        )


def is_allowed(uid):
    with db() as c:
        return c.execute(
            "SELECT 1 FROM whitelist WHERE user_id=?",
            (int(uid),)
        ).fetchone() is not None


def is_admin(uid):
    with db() as c:
        return c.execute(
            "SELECT 1 FROM admins WHERE user_id=?",
            (int(uid),)
        ).fetchone() is not None


# =========================================================
# 群账单缓存
# =========================================================

# SQLite 是永久账单数据源。
# 内存缓存按 chat_id 隔离，只用于加快重复查询。
ledger_cache = {}

ledger_cache_lock = threading.RLock()


def invalidate_ledger_cache(chat_id=None):
    with ledger_cache_lock:
        if chat_id is None:
            ledger_cache.clear()
        else:
            ledger_cache.pop(int(chat_id), None)


def get_cached_ledger(chat_id):
    chat_id = int(chat_id)

    with ledger_cache_lock:
        cached = ledger_cache.get(chat_id)

        if cached is not None:
            return cached

        with db() as c:
            rows = c.execute(
                """
                SELECT
                    id,
                    created_at,
                    expression,
                    amount,
                    remark
                FROM records
                WHERE chat_id=?
                ORDER BY id ASC
                """,
                (chat_id,)
            ).fetchall()

            total = c.execute(
                """
                SELECT COALESCE(SUM(amount),0)
                FROM records
                WHERE chat_id=?
                """,
                (chat_id,)
            ).fetchone()[0]

        cached = {
            "rows": [
                {
                    "id": int(r["id"]),
                    "created_at": str(r["created_at"]),
                    "expression": str(r["expression"] or ""),
                    "amount": float(r["amount"]),
                    "remark": str(r["remark"] or "")
                }
                for r in rows
            ],
            "total": float(total or 0)
        }

        ledger_cache[chat_id] = cached

        return cached


# =========================================================
# 记账表达式计算
# =========================================================

def parse_account_message(text):
    """
    支持：
    +100
    -20
    +100*6
    +1000/6+2
    +(100+200)*3
    *2
    /2
    表达式后可添加 #备注
    """

    raw, _, remark = text.partition("#")

    raw = raw.strip().replace(",", "").replace(" ", "")

    if not raw or len(raw) > 200:
        return None

    # 单独 *2 或 /2 表示当前余额乘除。
    if re.fullmatch(r"[*/]\d+(?:\.\d+)?", raw):
        op = raw[0]
        number = float(raw[1:])

        if not math.isfinite(number) or number <= 0:
            return None

        return (
            number,
            raw,
            remark.strip(),
            op
        )

    if not raw.startswith(("+", "-")):
        return None

    try:
        tree = ast.parse(raw, mode="eval")

        if sum(1 for _ in ast.walk(tree)) > 100:
            return None

        def calculate(node):

            if isinstance(node, ast.Expression):
                return calculate(node.body)

            if isinstance(node, ast.Constant):

                if isinstance(node.value, bool):
                    raise ValueError("不支持布尔值")

                if isinstance(node.value, (int, float)):
                    value = float(node.value)

                    if not math.isfinite(value):
                        raise ValueError("数字无效")

                    return value

                raise ValueError("只允许数字")

            if isinstance(node, ast.UnaryOp):
                value = calculate(node.operand)

                if isinstance(node.op, ast.UAdd):
                    return value

                if isinstance(node.op, ast.USub):
                    return -value

                raise ValueError("不支持的运算符")

            if isinstance(node, ast.BinOp):
                left = calculate(node.left)
                right = calculate(node.right)

                if isinstance(node.op, ast.Add):
                    result = left + right

                elif isinstance(node.op, ast.Sub):
                    result = left - right

                elif isinstance(node.op, ast.Mult):
                    result = left * right

                elif isinstance(node.op, ast.Div):

                    if right == 0:
                        raise ValueError("除数不能为零")

                    result = left / right

                else:
                    raise ValueError("只支持加减乘除")

                if not math.isfinite(result):
                    raise ValueError("计算结果无效")

                if abs(result) > 1_000_000_000_000:
                    raise ValueError("金额超出允许范围")

                return result

            raise ValueError("表达式不合法")

        result = calculate(tree)

        if result == 0:
            return None

        op = "+" if result > 0 else "-"

        return (
            result,
            raw,
            remark.strip(),
            op
        )

    except (
        ValueError,
        SyntaxError,
        TypeError,
        OverflowError,
        ZeroDivisionError
    ):
        return None


def calculate_total(c, chat_id, parsed):
    number, expression, remark, op = parsed

    row = c.execute(
        """
        SELECT COALESCE(SUM(amount),0) total
        FROM records
        WHERE chat_id=?
        """,
        (chat_id,)
    ).fetchone()

    current = float(row["total"])

    if op == "*":
        amount = current * (number - 1)

    elif op == "/":
        if number == 0:
            raise ValueError("除数不能为零")

        amount = current / number - current

    else:
        amount = number if op == "+" else -number

    return amount, current + amount


def record_message(
    uid,
    cid,
    amount,
    expression,
    remark,
    user_name,
    chat_title,
    message_id
):
    now = china_now().strftime("%Y-%m-%d %H:%M:%S")

    # 写入数据库和缓存失效使用同一把锁。
    with ledger_cache_lock:

        with db() as c:
            try:
                c.execute(
                    """
                    INSERT INTO records(
                        user_id,
                        chat_id,
                        user_name,
                        chat_title,
                        expression,
                        amount,
                        remark,
                        message_id,
                        created_at
                    )
                    VALUES(?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        uid,
                        cid,
                        user_name,
                        chat_title,
                        expression,
                        amount,
                        remark,
                        message_id,
                        now
                    )
                )

            except sqlite3.IntegrityError:
                return None, None

            total = c.execute(
                """
                SELECT COALESCE(SUM(amount),0)
                FROM records
                WHERE chat_id=?
                """,
                (cid,)
            ).fetchone()[0]

        # 新增记录后使当前群缓存失效。
        ledger_cache.pop(int(cid), None)

        return amount, float(total)


def command_reply(name, default=""):
    with db() as c:
        row = c.execute(
            """
            SELECT reply,enabled
            FROM custom_commands
            WHERE name=?
            """,
            (name,)
        ).fetchone()

        return (
            row["reply"]
            if row and row["enabled"]
            else default
        )


# =========================================================
# 账单 TXT 导出
# =========================================================

def format_amount(value):
    return f"{float(value):g}"


def format_record_time(value):
    try:
        dt = datetime.strptime(
            str(value),
            "%Y-%m-%d %H:%M:%S"
        )

        return dt.strftime("%m-%d %H:%M")

    except (TypeError, ValueError):
        return str(value)


def build_ledger_lines(chat_title, rows, total):
    lines = [
        "当前群聊账单：",
        "",
        f"群名称：{chat_title or '未知群聊'}",
        ""
    ]

    for index, row in enumerate(rows, 1):
        timestamp = format_record_time(row["created_at"])

        expression = (
            row["expression"]
            or format_amount(row["amount"])
        )

        amount = format_amount(row["amount"])

        lines.append(
            f"{index}. {timestamp} | {expression}={amount}"
        )

    lines.extend([
        "",
        f"总计：{total:.2f}"
    ])

    return lines


def write_ledger_exports(chat_id, lines):
    """
    将完整账单保存在 exports 文件夹。
    单个文件按约10MB分卷，避免单文件过大导致发送失败。
    不限制账单记录笔数。
    """

    max_bytes = 10 * 1024 * 1024

    stamp = china_now().strftime("%Y%m%d_%H%M%S")

    files = []
    current_lines = []
    current_size = 0

    def save_part(part_lines, part_number):
        filename = (
            f"ledger_{chat_id}_{stamp}_part{part_number:03d}.txt"
        )

        path = os.path.join(EXPORT_DIR, filename)

        with open(
            path,
            "w",
            encoding="utf-8",
            newline="\n"
        ) as f:
            f.write("\n".join(part_lines))
            f.write("\n")

        files.append(path)

    for line in lines:
        line_size = len(
            (line + "\n").encode("utf-8")
        )

        if current_lines and current_size + line_size > max_bytes:
            save_part(current_lines, len(files) + 1)

            current_lines = [
                "当前群聊账单（续）：",
                ""
            ]

            current_size = sum(
                len((x + "\n").encode("utf-8"))
                for x in current_lines
            )

        current_lines.append(line)
        current_size += line_size

    if current_lines:
        save_part(current_lines, len(files) + 1)

    return files


# =========================================================
# Telegram Bot 服务
# =========================================================

class BotService:

    def __init__(self):
        self.thread = None
        self.loop = None
        self.stop_event = None
        self.app = None

        self.running = False
        self.status = "已停止"
        self.started_at = None
        self.last_error = ""

        self.restart_count = 0
        self.restart_requested = False

        self.lock = threading.RLock()

    def snapshot(self):
        with self.lock:
            return {
                "running": self.running,
                "status": self.status,
                "started_at": self.started_at,
                "last_error": self.last_error,
                "restart_count": self.restart_count,
                "restart_hours": setting(
                    "restart_hours",
                    "5"
                )
            }

    def start(self):
        token = setting("bot_token").strip()

        if not token:
            raise ValueError(
                "请先在网页后台填写 Bot Token"
            )

        with self.lock:

            if self.running:
                return

            self.running = True
            self.status = "正在启动"
            self.last_error = ""

            self.thread = threading.Thread(
                target=self._thread_main,
                daemon=True
            )

            self.thread.start()

        log("收到 Bot 启动请求")

    def stop(self):
        with self.lock:
            loop = self.loop
            event = self.stop_event

            if not self.running:
                return

            self.status = "正在停止"

        if loop and event:
            loop.call_soon_threadsafe(event.set)

        log("收到 Bot 停止请求")

    def restart(self):
        self.restart_count += 1

        with self.lock:
            self.restart_requested = True

        self.stop()

        log("正在执行手动安全重启")

    def _thread_main(self):
        try:
            asyncio.run(self._main())

        except Exception as e:
            with self.lock:
                self.last_error = repr(e)
                self.status = "启动失败"

            logger.exception("Bot 主线程异常")

        finally:
            with self.lock:
                self.running = False

                if self.status != "启动失败":
                    self.status = "已停止"

                self.loop = None
                self.stop_event = None
                self.app = None

    async def _main(self):
        self.loop = asyncio.get_running_loop()
        self.stop_event = asyncio.Event()

        while not self.stop_event.is_set():

            token = setting("bot_token").strip()

            if not token:
                raise ValueError(
                    "请先在网页后台填写 Bot Token"
                )

            bot_app = (
                Application.builder()
                .token(token)
                .concurrent_updates(8)
                .build()
            )

            self.app = bot_app

            bot_app.add_handler(
                CommandHandler("start", self.cmd_start)
            )

            bot_app.add_handler(
                CommandHandler("apply", self.cmd_apply)
            )

            bot_app.add_handler(
                CommandHandler("help", self.cmd_help)
            )

            bot_app.add_handler(
                CommandHandler("list", self.cmd_list)
            )

            bot_app.add_handler(
                CommandHandler("clear", self.cmd_clear)
            )

            bot_app.add_handler(
                CommandHandler(
                    "wispbyte_done",
                    self.cmd_wispbyte_done
                )
            )

            bot_app.add_handler(
                CommandHandler(
                    "wispbyte_status",
                    self.cmd_wispbyte_status
                )
            )

            bot_app.add_handler(
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    self.handle_message
                )
            )

            bot_app.add_handler(
                MessageHandler(
                    filters.COMMAND,
                    self.handle_custom
                )
            )

            should_retry = False

            try:
                await bot_app.initialize()
                await bot_app.start()

                await bot_app.updater.start_polling(
                    drop_pending_updates=False
                )

                with self.lock:
                    self.status = "运行中"

                    self.started_at = china_now().strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )

                    self.last_error = ""

                cycle_started = time.monotonic()

                restart_seconds = (
                    max(
                        1,
                        int(setting("restart_hours", "5"))
                    ) * 3600
                )

                last_reminder_check = 0.0

                log("Telegram Bot 已连接并开始轮询")

                while not self.stop_event.is_set():

                    try:
                        await asyncio.wait_for(
                            self.stop_event.wait(),
                            timeout=5
                        )

                    except asyncio.TimeoutError:
                        pass

                    if self.stop_event.is_set():
                        break

                    if (
                        time.monotonic() - last_reminder_check
                        >= 60
                    ):
                        last_reminder_check = time.monotonic()

                        await self.check_wispbyte_reminder(
                            bot_app.bot
                        )

                    if (
                        bot_app.updater
                        and bot_app.updater.running is False
                    ):
                        raise ConnectionError(
                            "Telegram polling 已停止"
                        )

                    if (
                        time.monotonic() - cycle_started
                        >= restart_seconds
                    ):
                        log(
                            f"达到 {setting('restart_hours','5')} "
                            "小时维护周期，执行安全重启"
                        )

                        self.restart_count += 1
                        should_retry = True
                        break

            except Exception as e:
                self.last_error = repr(e)

                logger.exception(
                    "Bot 连接/运行异常"
                )

                with self.lock:
                    self.status = "连接异常，准备恢复"

                should_retry = not self.stop_event.is_set()

            finally:
                await self._shutdown(bot_app)

            if self.stop_event.is_set():

                if self.restart_requested:
                    self.restart_requested = False
                    self.stop_event.clear()
                    should_retry = True

                else:
                    break

            if should_retry:
                with self.lock:
                    self.status = "正在重新连接"

                await asyncio.sleep(5)

        with self.lock:
            self.status = "已停止"

    async def _shutdown(self, bot_app):
        try:
            if (
                bot_app.updater
                and bot_app.updater.running
            ):
                await asyncio.wait_for(
                    bot_app.updater.stop(),
                    timeout=20
                )

        except Exception:
            logger.exception("停止轮询失败")

        try:
            if bot_app.running:
                await asyncio.wait_for(
                    bot_app.stop(),
                    timeout=20
                )

        except Exception:
            logger.exception("停止 Bot 应用失败")

        try:
            await asyncio.wait_for(
                bot_app.shutdown(),
                timeout=20
            )

        except Exception:
            logger.exception("关闭 Bot 连接失败")

        log("Bot 连接已关闭")

    # =====================================================
    # Wispbyte 提醒
    # =====================================================

    async def check_wispbyte_reminder(self, bot):
        """每12天仅向后台指定的一个 Telegram 私聊 ID 发送提醒。"""

        target = setting("reminder_chat_id").strip()

        if not target or not target.isdigit():
            return

        today = china_today()
        last_text = setting(
            "reminder_last_sent_date"
        ).strip()

        try:
            last_date = (
                datetime.strptime(
                    last_text,
                    "%Y-%m-%d"
                ).date()
                if last_text
                else today
            )

        except ValueError:
            last_date = today

        if (today - last_date).days < 12:
            return

        message = (
            "🔔 Wispbyte 免费服务器登录提醒\n\n"
            "请登录 Wispbyte 网站面板，确认服务器保持活跃。"
            "\n本提醒按中国北京时间计算，每 12 天发送一次。"
        )

        try:
            await bot.send_message(
                chat_id=int(target),
                text=message
            )

            set_setting(
                "reminder_last_sent_date",
                today.isoformat()
            )

            log(
                f"Wispbyte 登录提醒已发送至指定账户 "
                f"ID={target}"
            )

        except Exception:
            logger.exception(
                "发送 Wispbyte 专属提醒失败"
            )

    async def cmd_wispbyte_done(self, update, context):
        target = setting("reminder_chat_id").strip()
        user = update.effective_user

        if (
            not target
            or not target.isdigit()
            or str(user.id) != target
        ):
            return

        set_setting(
            "reminder_last_sent_date",
            china_today().isoformat()
        )

        await update.effective_message.reply_text(
            "已记录你完成 Wispbyte 登录。"
            "下一次提醒将在 12 天后（北京时间）发送。"
        )

    async def cmd_wispbyte_status(self, update, context):
        target = setting("reminder_chat_id").strip()
        user = update.effective_user

        if not target or str(user.id) != target:
            return

        last_text = (
            setting("reminder_last_sent_date")
            or china_today().isoformat()
        )

        await update.effective_message.reply_text(
            f"Wispbyte 专属提醒已启用。\n"
            f"接收账户：{target}\n"
            f"上次提醒/确认日期：{last_text}\n"
            f"时间标准：中国北京时间（Asia/Shanghai）\n"
            f"提醒周期：12天。"
        )

    # =====================================================
    # 基础指令
    # =====================================================

    async def cmd_start(self, update, context):
        user = update.effective_user

        await update.effective_message.reply_text(
            f"欢迎使用记账机器人！\n"
            f"用户 ID：{user.id}\n"
            f"发送 +金额#备注 记账；"
            f"/list 查看当前群账单；"
            f"/apply 申请权限。"
        )

    async def cmd_apply(self, update, context):
        await update.effective_message.reply_text(
            f"你的用户 ID：{update.effective_user.id}\n"
            "请联系管理员授权。"
        )

    async def cmd_help(self, update, context):
        await update.effective_message.reply_text(
            "记账格式：+100#收入、-20#支出、"
            "*2#乘以、/2#除以\n"
            "也支持组合计算，例如："
            "+100*6、+1000/6+2、+(100+200)*3。\n"
            "指令：/start /apply /list /clear /help\n"
            "专属提醒管理：/wispbyte_status 查看状态；"
            "登录 Wispbyte 后发送 /wispbyte_done 重置12天提醒。"
        )

    # =====================================================
    # 当前群聊全部账单
    # =====================================================

    async def cmd_list(self, update, context):
        uid = update.effective_user.id
        chat = update.effective_chat
        cid = chat.id
        msg = update.effective_message

        if not is_allowed(uid):
            await msg.reply_text(
                f"尚未获得授权，你的用户 ID：{uid}"
            )
            return

        # 只查询触发 /list 的这个聊天 ID。
        # 不会查询其他群的记录。
        try:
            ledger = get_cached_ledger(cid)

            rows = ledger["rows"]
            total = ledger["total"]

            if not rows:
                await msg.reply_text(
                    "当前群聊还没有记账记录。"
                )
                return

            title = chat.title or "当前群聊"

            lines = build_ledger_lines(
                title,
                rows,
                total
            )

            message = "\n".join(lines)

            # Telegram 消息长度按 UTF-16 单位计算。
            message_length = (
                len(message.encode("utf-16-le")) // 2
            )

            # 留出安全余量，避免消息长度超出 Telegram 限制。
            if message_length <= 3500:
                await msg.reply_text(message)
                return

            # 内容较长时导出 TXT。
            paths = write_ledger_exports(
                cid,
                lines
            )

            caption = (
                f"当前群聊完整账单已导出。\n"
                f"记录数量：{len(rows)} 笔\n"
                f"总计：{total:.2f}\n"
                f"文件数量：{len(paths)}"
            )

            for index, path in enumerate(paths, 1):
                filename = os.path.basename(path)

                if len(paths) > 1:
                    file_caption = (
                        f"{caption}\n"
                        f"第 {index}/{len(paths)} 卷"
                    )
                else:
                    file_caption = caption

                with open(path, "rb") as file:
                    await msg.reply_document(
                        document=InputFile(
                            file,
                            filename=filename
                        ),
                        caption=file_caption
                    )

            log(
                f"群账单 TXT 已发送 "
                f"chat={cid} "
                f"records={len(rows)} "
                f"total={total:.2f} "
                f"files={len(paths)}"
            )

        except Exception as e:
            logger.exception(
                "查询/导出账单失败"
            )

            await msg.reply_text(
                f"查询账单失败：{e}"
            )

    # =====================================================
    # 清空当前群账单
    # =====================================================

    async def cmd_clear(self, update, context):
        uid = update.effective_user.id
        cid = update.effective_chat.id

        if not is_allowed(uid):
            return

        if not is_admin(uid):
            await update.effective_message.reply_text(
                "只有管理员可以清空账单。"
            )
            return

        # 只删除当前群的记录。
        # 同时清除当前群缓存。
        with ledger_cache_lock:

            with db() as c:
                deleted = c.execute(
                    """
                    DELETE FROM records
                    WHERE chat_id=?
                    """,
                    (cid,)
                ).rowcount

            ledger_cache.pop(int(cid), None)

        log(
            f"群账单清空：user={uid}, "
            f"chat={cid}, deleted={deleted}"
        )

        await update.effective_message.reply_text(
            f"当前群聊账单已清空，共删除 {deleted} 笔记录。"
        )

    # =====================================================
    # 处理普通记账消息
    # =====================================================

    async def handle_message(self, update, context):
        msg = update.effective_message

        if not msg or not msg.text:
            return

        parsed = parse_account_message(
            msg.text.strip()
        )

        if not parsed:
            return

        uid = update.effective_user.id
        cid = update.effective_chat.id

        if not is_allowed(uid):
            if update.effective_chat.type == "private":
                await msg.reply_text(
                    f"你尚未获得授权，用户 ID：{uid}"
                )
            return

        try:
            amount, expression, remark, op = parsed

            if op in ("*", "/"):

                with db() as c:
                    current = float(
                        c.execute(
                            """
                            SELECT COALESCE(SUM(amount),0)
                            FROM records
                            WHERE chat_id=?
                            """,
                            (cid,)
                        ).fetchone()[0]
                    )

                if op == "/" and amount == 0:
                    await msg.reply_text(
                        "除数不能为零。"
                    )
                    return

                if op == "*":
                    new_total = current * amount
                else:
                    new_total = current / amount

                delta = new_total - current

                shown_expr = f"{op}{amount:g}"

            else:
                # 普通表达式直接将计算结果作为本次变动金额。
                delta = amount
                shown_expr = expression

            _, total = record_message(
                uid,
                cid,
                delta,
                shown_expr,
                remark,
                update.effective_user.full_name,
                update.effective_chat.title or "私聊",
                msg.message_id
            )

            if total is None:
                return

            log(
                f"记账成功 chat={cid} "
                f"expression={shown_expr} "
                f"total={total:.2f}"
            )

            await msg.reply_text(
                f"记账成功：{shown_expr}"
                + (f"（{remark}）" if remark else "")
                + f"\n本次变动：{delta:+.2f}"
                + f"\n当前总计：{total:.2f}"
            )

        except Exception as e:
            logger.exception(
                "处理记账消息失败"
            )

            await msg.reply_text(
                f"记账失败：{e}"
            )

    # =====================================================
    # 自定义指令
    # =====================================================

    async def handle_custom(self, update, context):
        msg = update.effective_message

        if not msg or not msg.text:
            return

        name = (
            msg.text.split()[0]
            .split("@")[0]
            .lstrip("/")
            .lower()
        )

        if name in {
            "start",
            "apply",
            "help",
            "list",
            "clear",
            "wispbyte_done",
            "wispbyte_status"
        }:
            return

        reply = command_reply(name)

        if reply:
            await msg.reply_text(reply)


service = BotService()


# =========================================================
# Flask 网页后台
# =========================================================

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))

        return fn(*args, **kwargs)

    return wrapper


STYLE = """
<style>
body{
    font-family:Arial,'Microsoft Yahei',sans-serif;
    background:#f3f5f8;
    margin:0;
    color:#222
}
header{
    background:#172b4d;
    color:white;
    padding:16px 24px;
    font-size:20px
}
nav{
    background:white;
    padding:12px 24px;
    display:flex;
    gap:14px;
    flex-wrap:wrap
}
nav a{
    color:#2457a7;
    text-decoration:none
}
main{
    max-width:1100px;
    margin:22px auto;
    padding:0 14px
}
.card{
    background:white;
    border-radius:10px;
    padding:18px;
    margin:14px 0;
    box-shadow:0 2px 8px #0000000c
}
input,select,textarea{
    padding:9px;
    border:1px solid #ccd2da;
    border-radius:6px;
    max-width:100%;
    box-sizing:border-box
}
button,.btn{
    background:#2463b4;
    color:white;
    border:0;
    border-radius:6px;
    padding:9px 14px;
    cursor:pointer;
    text-decoration:none;
    display:inline-block
}
.danger{background:#c33}
.muted{color:#667085}
.ok{color:#087443}
.bad{color:#b42318}
table{
    width:100%;
    border-collapse:collapse
}
td,th{
    padding:9px;
    border-bottom:1px solid #eee;
    text-align:left;
    word-break:break-word
}
form.inline{display:inline}
label{
    display:inline-block;
    margin:6px 8px 6px 0
}
.flash{
    padding:10px;
    background:#fff4ce;
    border-radius:6px;
    margin:8px 0
}
</style>
"""


def page(title, body):
    return render_template_string(
        """
        <!doctype html>
        <html>
        <head>
            <meta charset="utf-8">
            <meta name="viewport"
                  content="width=device-width,initial-scale=1">
            <title>{{title}}</title>
        """
        + STYLE
        + """
        </head>
        <body>
            <header>Telegram 智能记账机器人 · 网页管理</header>
            <nav>
                <a href="/">运行控制</a>
                <a href="/ledger">群账单</a>
                <a href="/users">权限管理</a>
                <a href="/commands">指令管理</a>
                <a href="/logs">日志</a>
                <a href="/logout">退出</a>
            </nav>
            <main>
                {% with messages=get_flashed_messages() %}
                    {% for m in messages %}
                        <div class="flash">{{m}}</div>
                    {% endfor %}
                {% endwith %}
        """
        + body
        + """
            </main>
        </body>
        </html>
        """,
        title=title
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":

        if (
            request.form.get("password", "")
            == DASHBOARD_PASSWORD
        ):
            session["logged_in"] = True
            return redirect(url_for("index"))

        flash("密码错误")

    return render_template_string(
        """
        <!doctype html>
        <meta charset="utf-8">
        """
        + STYLE
        + """
        <main>
            <div class="card">
                <h2>管理后台登录</h2>
                <form method="post">
                    <input type="password"
                           name="password"
                           placeholder="网页登录密码"
                           required>
                    <button>登录</button>
                </form>
            </div>
        </main>
        """
    )


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# =========================================================
# 首页：运行控制和配置
# =========================================================

@app.route("/", methods=["GET", "POST"])
@login_required
def index():

    if request.method == "POST":
        action = request.form.get("action")

        try:

            if action == "save":
                new_token = request.form.get(
                    "token",
                    ""
                ).strip()

                if new_token:
                    set_setting(
                        "bot_token",
                        new_token
                    )

                set_setting(
                    "restart_hours",
                    request.form.get(
                        "restart_hours",
                        "5"
                    )
                )

                owner_id = request.form.get(
                    "reminder_chat_id",
                    ""
                ).strip()

                if owner_id and not owner_id.isdigit():
                    raise ValueError(
                        "提醒接收账户 ID 必须是纯数字"
                    )

                old_owner_id = setting(
                    "reminder_chat_id"
                ).strip()

                if owner_id != old_owner_id:
                    set_setting(
                        "reminder_chat_id",
                        owner_id
                    )

                    if owner_id:
                        set_setting(
                            "reminder_last_sent_date",
                            china_today().isoformat()
                        )
                    else:
                        set_setting(
                            "reminder_last_sent_date",
                            ""
                        )

                flash(
                    "配置已保存；Token 留空会保留原 Token"
                )

            elif action == "start":
                service.start()
                flash("已提交启动请求")

            elif action == "stop":
                service.stop()
                flash("已提交停止请求")

            elif action == "restart":
                service.restart()
                flash("已提交重启请求")

        except Exception as e:
            flash(str(e))

        return redirect(url_for("index"))

    s = service.snapshot()

    reminder_chat_id = setting(
        "reminder_chat_id"
    )

    body = """
    <div class="card">
        <h2>运行控制</h2>

        <p>
            状态：
            <b class="{{'ok' if s['running'] else 'bad'}}">
                {{s['status']}}
            </b>
        </p>

        <p>
            启动时间：{{s['started_at'] or '—'}}
            重启次数：{{s['restart_count']}}
        </p>

        <p>最近异常：{{s['last_error'] or '无'}}</p>

        <form method="post">
            <input type="hidden" name="action" value="start">
            <button>启动 Bot</button>
        </form>

        <form method="post" class="inline">
            <input type="hidden" name="action" value="stop">
            <button class="danger">停止 Bot</button>
        </form>

        <form method="post" class="inline">
            <input type="hidden" name="action" value="restart">
            <button>立即重启</button>
        </form>
    </div>

    <div class="card">
        <h2>Bot 配置</h2>

        <form method="post">
            <input type="hidden" name="action" value="save">

            <p>
                <label>
                    Bot Token<br>
                    <input style="width:min(650px,90vw)"
                           type="password"
                           name="token"
                           placeholder="粘贴 BotFather 提供的 Token"
                           value="">
                </label>
            </p>

            <p class="muted">
                出于安全考虑，已保存的 Token 不会回显；
                留空保存会保留原 Token。
            </p>

            <p>
                <label>
                    唯一提醒接收账户 Telegram 用户 ID<br>
                    <input name="reminder_chat_id"
                           value="{{reminder_chat_id}}"
                           placeholder="只填你自己的数字 ID">
                </label>
            </p>

            <p class="muted">
                仅向这个 ID 发送 Wispbyte 登录提醒；每12天一次。
                配置新 ID 后从当天开始计时。
            </p>

            <label>
                自动重启间隔
                <select name="restart_hours">
                    <option value="5"
                        {{'selected' if s['restart_hours']=='5' else ''}}>
                        每 5 小时
                    </option>
                    <option value="10"
                        {{'selected' if s['restart_hours']=='10' else ''}}>
                        每 10 小时
                    </option>
                </select>
            </label>

            <button>保存配置</button>
        </form>
    </div>

    <div class="card">
        <h3>使用说明</h3>

        <p>
            用户需先加入白名单。
            记账格式：<code>+100#收入</code>、
            <code>-20#支出</code>、
            <code>*2</code>、
            <code>/2</code>。
        </p>

        <p>
            也支持组合计算，例如：
            <code>+100*6</code>、
            <code>+1000/6+2</code>、
            <code>+(100+200)*3</code>。
        </p>

        <p>
            定时维护会关闭旧轮询连接，再重新启动 Bot；
            异常时会尝试自动恢复。
        </p>
    </div>
    """

    return page(
        "运行控制",
        render_template_string(
            body,
            s=s,
            reminder_chat_id=reminder_chat_id
        )
    )


# =========================================================
# 权限管理
# =========================================================

@app.route("/users", methods=["GET", "POST"])
@login_required
def users():

    if request.method == "POST":
        uid = request.form.get(
            "uid",
            ""
        ).strip()

        action = request.form.get("action")

        if not uid.isdigit():
            flash("用户 ID 必须是数字")

        else:
            with db() as c:

                if action == "add":
                    c.execute(
                        """
                        INSERT OR IGNORE INTO whitelist(user_id)
                        VALUES(?)
                        """,
                        (int(uid),)
                    )

                elif action == "remove":
                    c.execute(
                        "DELETE FROM whitelist WHERE user_id=?",
                        (int(uid),)
                    )

                    c.execute(
                        "DELETE FROM admins WHERE user_id=?",
                        (int(uid),)
                    )

                elif action == "admin":
                    c.execute(
                        """
                        INSERT OR IGNORE INTO whitelist(user_id)
                        VALUES(?)
                        """,
                        (int(uid),)
                    )

                    c.execute(
                        """
                        INSERT OR IGNORE INTO admins(user_id)
                        VALUES(?)
                        """,
                        (int(uid),)
                    )

                elif action == "unadmin":
                    c.execute(
                        "DELETE FROM admins WHERE user_id=?",
                        (int(uid),)
                    )

            flash("权限已更新")

        return redirect(url_for("users"))

    with db() as c:
        rows = c.execute(
            """
            SELECT
                w.user_id,
                CASE
                    WHEN a.user_id IS NULL
                    THEN '白名单用户'
                    ELSE '管理员'
                END role
            FROM whitelist w
            LEFT JOIN admins a
            ON a.user_id=w.user_id
            ORDER BY w.user_id
            """
        ).fetchall()

    body = """
    <div class="card">
        <h2>权限管理</h2>

        <form method="post">
            <input name="uid"
                   placeholder="Telegram 用户 ID"
                   required>

            <button name="action" value="add">
                添加白名单
            </button>

            <button name="action" value="admin">
                设为管理员
            </button>

            <button class="danger"
                    name="action"
                    value="remove">
                移除授权
            </button>

            <button name="action"
                    value="unadmin">
                取消管理员
            </button>
        </form>
    </div>

    <div class="card">
        <table>
            <tr>
                <th>用户 ID</th>
                <th>身份</th>
            </tr>

            {% for r in rows %}
            <tr>
                <td>{{r.user_id}}</td>
                <td>{{r.role}}</td>
            </tr>
            {% endfor %}
        </table>
    </div>
    """

    return page(
        "权限管理",
        render_template_string(
            body,
            rows=rows
        )
    )


# =========================================================
# 网页群账单总览
# =========================================================

@app.route("/ledger")
@login_required
def ledger():

    with db() as c:
        rows = c.execute(
            """
            SELECT
                chat_id,
                COALESCE(MAX(chat_title),'未知群聊') title,
                COUNT(*) n,
                COALESCE(SUM(amount),0) total,
                MAX(created_at) latest
            FROM records
            GROUP BY chat_id
            ORDER BY latest DESC
            """
        ).fetchall()

    body = """
    <div class="card">
        <h2>群总账单</h2>

        <p>
            <a class="btn" href="/export">
                导出数据库备份
            </a>
        </p>

        <form method="post"
              action="/import"
              enctype="multipart/form-data">

            <input type="file"
                   name="database"
                   accept=".db"
                   required>

            <button>导入数据库</button>
        </form>

        <table>
            <tr>
                <th>群名称</th>
                <th>群 ID</th>
                <th>总金额</th>
                <th>记录数量</th>
                <th>最后更新时间</th>
            </tr>

            {% for r in rows %}
            <tr>
                <td>{{r.title}}</td>
                <td>{{r.chat_id}}</td>
                <td>{{'%.2f'|format(r.total)}}</td>
                <td>{{r.n}}</td>
                <td>{{r.latest}}</td>
            </tr>
            {% endfor %}
        </table>
    </div>
    """

    return page(
        "群账单",
        render_template_string(
            body,
            rows=rows
        )
    )


# =========================================================
# 自定义指令管理
# =========================================================

@app.route("/commands", methods=["GET", "POST"])
@login_required
def commands():

    if request.method == "POST":
        name = (
            request.form.get("name", "")
            .strip()
            .lower()
            .lstrip("/")
        )

        desc = request.form.get(
            "description",
            ""
        )

        reply = request.form.get(
            "reply",
            ""
        )

        enabled = (
            1
            if request.form.get("enabled")
            else 0
        )

        reserved = {
            "start",
            "apply",
            "help",
            "list",
            "clear",
            "wispbyte_done",
            "wispbyte_status"
        }

        if (
            not re.fullmatch(
                r"[a-z0-9_]{1,32}",
                name
            )
            or name in reserved
        ):
            flash(
                "指令名称无效或属于系统保留指令"
            )

        elif not reply.strip():
            flash("回复内容不能为空")

        else:
            with db() as c:
                c.execute(
                    """
                    INSERT INTO custom_commands(
                        name,
                        description,
                        reply,
                        enabled
                    )
                    VALUES(?,?,?,?)

                    ON CONFLICT(name)
                    DO UPDATE SET
                        description=excluded.description,
                        reply=excluded.reply,
                        enabled=excluded.enabled
                    """,
                    (
                        name,
                        desc,
                        reply,
                        enabled
                    )
                )

            flash("指令已保存")

        return redirect(url_for("commands"))

    with db() as c:
        rows = c.execute(
            """
            SELECT *
            FROM custom_commands
            ORDER BY name
            """
        ).fetchall()

    body = """
    <div class="card">
        <h2>新增 / 修改自定义指令</h2>

        <form method="post">
            <p>
                <input name="name"
                       placeholder="指令名称，不带斜杠"
                       required>

                <input name="description"
                       placeholder="说明">
            </p>

            <p>
                <textarea name="reply"
                          rows="4"
                          style="width:100%"
                          placeholder="机器人回复内容"
                          required></textarea>
            </p>

            <label>
                <input type="checkbox"
                       name="enabled"
                       checked>
                启用
            </label>

            <button>保存指令</button>
        </form>
    </div>

    <div class="card">
        <h2>已有指令</h2>

        <table>
            <tr>
                <th>指令</th>
                <th>说明</th>
                <th>回复</th>
                <th>启用</th>
            </tr>

            {% for r in rows %}
            <tr>
                <td>/{{r.name}}</td>
                <td>{{r.description}}</td>
                <td>{{r.reply}}</td>
                <td>{{'是' if r.enabled else '否'}}</td>
            </tr>
            {% endfor %}
        </table>
    </div>
    """

    return page(
        "指令管理",
        render_template_string(
            body,
            rows=rows
        )
    )


# =========================================================
# 日志页面
# =========================================================

@app.route("/logs")
@login_required
def logs():

    def tail(path):
        try:
            with open(
                path,
                encoding="utf-8"
            ) as f:
                return "".join(
                    f.readlines()[-200:]
                )

        except OSError:
            return "暂无日志"

    body = """
    <div class="card">
        <h2>操作日志</h2>

        <pre style="white-space:pre-wrap;
                    max-height:420px;
                    overflow:auto">{{op}}</pre>
    </div>

    <div class="card">
        <h2>错误日志</h2>

        <pre style="white-space:pre-wrap;
                    max-height:420px;
                    overflow:auto">{{err}}</pre>
    </div>
    """

    return page(
        "日志",
        render_template_string(
            body,
            op=tail(LOG_PATH),
            err=tail(ERROR_PATH)
        )
    )


# =========================================================
# 数据库导出
# =========================================================

@app.route("/export")
@login_required
def export_db():

    target = os.path.join(
        ROOT,
        "accounting_backup_"
        + china_now().strftime("%Y%m%d_%H%M%S")
        + ".db"
    )

    with db() as source:
        dest = sqlite3.connect(target)

        source.backup(dest)

        dest.close()

    return send_file(
        target,
        as_attachment=True,
        download_name=os.path.basename(target)
    )


# =========================================================
# 数据库导入
# =========================================================

@app.route("/import", methods=["POST"])
@login_required
def import_db():

    uploaded = request.files.get("database")

    if (
        not uploaded
        or not uploaded.filename.lower().endswith(".db")
    ):
        flash("请选择 .db 数据库文件")
        return redirect(url_for("ledger"))

    temp = os.path.join(
        ROOT,
        "upload_temp.db"
    )

    uploaded.save(temp)

    try:
        check = sqlite3.connect(temp)

        result = check.execute(
            "PRAGMA integrity_check"
        ).fetchone()

        tables = {
            row[0]
            for row in check.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type='table'
                """
            )
        }

        check.close()

        if (
            not result
            or result[0] != "ok"
            or "records" not in tables
        ):
            raise ValueError(
                "数据库完整性检查失败或缺少 records 表"
            )

        # 先备份当前数据库。
        with ledger_cache_lock:

            if os.path.exists(DB_PATH):
                shutil.copy2(
                    DB_PATH,
                    DB_PATH + ".before_import"
                )

            # 删除旧 WAL 和 SHM 文件，避免旧数据库日志
            # 在数据库替换后产生干扰。
            for suffix in ("-wal", "-shm"):

                sidecar = DB_PATH + suffix

                if os.path.exists(sidecar):
                    os.remove(sidecar)

            os.replace(
                temp,
                DB_PATH
            )

            # 导入后清空所有群的缓存。
            ledger_cache.clear()

        flash(
            "数据库导入成功，原数据库备份为 "
            "accounting.db.before_import；账单缓存已清空"
        )

    except Exception as e:
        flash(
            "导入失败：" + str(e)
        )

    finally:
        if os.path.exists(temp):
            os.remove(temp)

    return redirect(url_for("ledger"))


# =========================================================
# 健康检查
# =========================================================

@app.route("/health")
def health():
    return {
        "ok": True,
        "bot": service.snapshot()
    }


# =========================================================
# 启动
# =========================================================

if __name__ == "__main__":
    init_db()

    app.run(
        host="0.0.0.0",
        port=PORT
    )
